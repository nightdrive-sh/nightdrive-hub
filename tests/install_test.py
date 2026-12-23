"""install-server.sh run in a throwaway home, with systemctl, systemd-run, tailscale and the rest as stubs: a second
run keeps what the first chose, and a check that stops it changes nothing (#4683)."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "install-server.sh")

# Each stub notes its arguments in $STUBS/log. systemctl restart makes the socket the script waits for; tailscale
# keeps its serve config in $STUBS/serve.json and reads `status --json` from $STUBS/status.json.
STUBS = {
    "systemctl": r'''#!/bin/sh
echo "systemctl $*" >>"$STUBS/log"
# $STUBS/fail holds the arguments that fail, for a run that ends there
if [ -f "$STUBS/fail" ] && [ "$*" = "$(cat "$STUBS/fail")" ]; then exit 1; fi
case " $* " in
    *" restart "*)
        mkdir -p "$XDG_RUNTIME_DIR/nightdrive-hub"
        rm -f "$XDG_RUNTIME_DIR/nightdrive-hub/hub.sock"
        python3 -c 'import socket, sys; socket.socket(socket.AF_UNIX).bind(sys.argv[1])' \
            "$XDG_RUNTIME_DIR/nightdrive-hub/hub.sock"
        touch "$STUBS/active" ;;
    *" is-active "*) [ -f "$STUBS/active" ] ;;
esac
''',
    "systemd-run": "#!/bin/sh\nexit 0\n",
    # A repository is $STUBS/repo: "cat config" finds none until init. $STUBS/unreachable: the server turns us away
    "restic": r'''#!/bin/sh
echo "restic $*" >>"$STUBS/log"
if [ -f "$STUBS/unreachable" ]; then
    echo "subprocess ssh: box@backup-box: Permission denied (publickey)." >&2
    echo "Fatal: unable to open repository: unable to start the sftp session" >&2
    exit 1
fi
case " $* " in
    *" cat config "*) [ -f "$STUBS/repo" ] || exit 10 ;;
    *" init "*) touch "$STUBS/repo" ;;
esac
''',
    "loginctl": "#!/bin/sh\necho yes\n",
    "ss": "#!/bin/sh\nexit 0\n",
    "curl": "#!/bin/sh\necho '{\"hub\": true}'\n",
    "tailscale": r'''#!/bin/sh
echo "tailscale $*" >>"$STUBS/log"
case "$*" in
    "status --json") cat "$STUBS/status.json" ;;
    "serve status --json") cat "$STUBS/serve.json" 2>/dev/null || echo '{}' ;;
    "serve --bg --https="*|"serve --https="*" off")
        # Added to or taken from what is served, as tailscale does
        python3 - "$STUBS/serve.json" "$@" <<'PY'
import json, os, sys
path, args = sys.argv[1], [a for a in sys.argv[3:] if a != "--bg"]
port, what = args[0][len("--https="):], args[1]
cfg = json.load(open(path)) if os.path.exists(path) else {"TCP": {}, "Web": {}}
if what == "off":
    cfg["TCP"].pop(port, None)
    cfg["Web"].pop("hub.example.ts.net:" + port, None)
else:
    cfg["TCP"][port] = {"HTTPS": True}
    cfg["Web"]["hub.example.ts.net:" + port] = {"Handlers": {"/": {"Proxy": what}}}
json.dump(cfg, open(path, "w"), sort_keys=True)
PY
        ;;
    *) exit 1 ;;
esac
''',
}


class Install(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="hub-install-")
        self.addCleanup(shutil.rmtree, self.dir)
        self.home = os.path.join(self.dir, "home")
        self.stubs = os.path.join(self.dir, "stubs")
        runtime = os.path.join(self.dir, "run")
        for d in (self.home, self.stubs, runtime):
            os.makedirs(d)
        for name, body in STUBS.items():
            path = os.path.join(self.stubs, name)
            with open(path, "w") as f:
                f.write(body)
            os.chmod(path, 0o755)
        self.tagged(False)
        self.env = {"HOME": self.home, "USER": "hubuser", "XDG_RUNTIME_DIR": runtime, "STUBS": self.stubs,
                    "PATH": self.stubs + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
                    "LANG": "C.UTF-8"}
        self.units = os.path.join(self.home, ".config/systemd/user")

    def tagged(self, yes):
        status = {"BackendState": "Running", "CertDomains": ["hub.example.ts.net"],
                  "Self": {"DNSName": "hub.example.ts.net.", "Tags": ["tag:server"] if yes else None}}
        with open(os.path.join(self.stubs, "status.json"), "w") as f:
            json.dump(status, f)

    def run_script(self, *args):
        r = subprocess.run(["bash", SCRIPT, *args], env=self.env, cwd=self.home, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=60)
        return r.returncode, r.stdout + r.stderr

    def install(self, *args):
        code, out = self.run_script(*args)
        self.assertEqual(code, 0, out)
        return out

    def snapshot(self):
        """Every unit file's text, the serve config and the home's top level: what a run may change."""
        units = {}
        if os.path.isdir(self.units):
            for name in sorted(os.listdir(self.units)):
                with open(os.path.join(self.units, name)) as f:
                    units[name] = f.read()
        serve = os.path.join(self.stubs, "serve.json")
        with open(serve) if os.path.exists(serve) else open(os.devnull) as f:
            serve_text = f.read()
        return units, serve_text, sorted(os.listdir(self.home))

    def log(self):
        path = os.path.join(self.stubs, "log")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return f.read().splitlines()

    def path(self, *parts):
        return os.path.join(self.home, *parts)

    def chosen(self):
        return ("--data", self.path("disk/hub"), "--backup", self.path("disk/copy"), "--owner", "me@x",
                "--port", "8443")

    def test_second_run_without_options_keeps_the_hub(self):
        self.tagged(True)
        self.install(*self.chosen())
        before = self.snapshot()
        with open(os.path.join(self.units, "nightdrive-hub.service")) as f:
            unit = f.read()
        self.assertIn('--data "%s"' % self.path("disk/hub"), unit)
        self.assertIn('--owner "me@x"', unit)
        log = len(self.log())
        out = self.install()
        self.assertEqual(self.snapshot(), before, out)
        self.assertFalse(os.path.exists(self.path("nightdrive-hub")))
        self.assertFalse(os.path.exists(self.path("nightdrive-hub-backup")))
        self.assertIn("https://hub.example.ts.net:8443", out)
        self.assertNotIn("restart", " ".join(self.log()[log:]))
        # The same folders given again, one with a trailing slash, are no change; nor is a dry run
        self.install("--data", self.path("disk/hub") + "/", "--port", "8443")
        self.install("--dry-run")
        self.assertEqual(self.snapshot(), before)

    def test_the_podcasts_service(self):
        """Beside the Hub, on a socket of its own, the data hidden from it; started again only with new code."""
        self.install()
        with open(os.path.join(self.units, "nightdrive-hub-podcasts.service")) as f:
            unit = f.read()
        self.assertIn("-m hub podcasts --socket %t/nightdrive-hub/podcasts.sock\n", unit)
        self.assertIn('InaccessiblePaths="-%s" "-%s"\n' % (self.path("nightdrive-hub"),
                                                          self.path("nightdrive-hub-backup")), unit)
        with open(os.path.join(self.units, "nightdrive-hub.service")) as f:
            self.assertIn(" --podcasts-socket %t/nightdrive-hub/podcasts.sock\n", f.read())
        self.assertIn("ProtectHome=tmpfs\n", unit)
        # Of the runtime folder only the Hub's own: not the user's D-Bus
        self.assertRegex(unit, r'BindReadOnlyPaths="-[^"]*/nightdrive-hub" "%t/nightdrive-hub"\n')
        restart = "systemctl --user restart nightdrive-hub-podcasts.service"
        self.assertEqual(self.log().count(restart), 1)
        self.install()
        self.assertEqual(self.log().count(restart), 1)
        with open(self.path(".local/share/nightdrive-hub/hub/podcasts/net.py"), "a") as f:
            f.write("# older\n")
        self.install()
        self.assertEqual(self.log().count(restart), 2)
        code, out = self.run_script("--uninstall")
        self.assertEqual(code, 0, out)
        self.assertIn("systemctl --user disable --now nightdrive-hub-podcasts.service", self.log())
        self.assertEqual(os.listdir(self.units), [])

    def test_without_diff_only_changed_code_restarts_the_hub(self):
        """A minimal server has no diffutils: the PATH here has every program but those."""
        tools = os.path.join(self.dir, "tools")
        os.mkdir(tools)
        for folder in os.environ.get("PATH", "/usr/bin:/bin").split(os.pathsep):
            for name in os.listdir(folder) if os.path.isdir(folder) else ():
                link = os.path.join(tools, name)
                if name not in ("diff", "cmp", "diff3", "sdiff") and not os.path.lexists(link):
                    os.symlink(os.path.join(os.path.abspath(folder), name), link)
        self.env["PATH"] = self.stubs + os.pathsep + tools
        self.assertIsNone(shutil.which("diff", path=self.env["PATH"]))

        def restarts():
            log = len(self.log())
            self.install()
            return any(" restart " in line + " " for line in self.log()[log:])

        code = self.path(".local/share/nightdrive-hub/hub")
        self.assertTrue(restarts())
        self.assertFalse(restarts())
        # Python's own cache, which the running Hub makes, is no change
        os.makedirs(os.path.join(code, "__pycache__"), exist_ok=True)
        with open(os.path.join(code, "__pycache__", "main.pyc"), "w") as f:
            f.write("x")
        self.assertFalse(restarts())
        # A file that differs, one too many and one missing each are
        with open(os.path.join(code, "main.py"), "a") as f:
            f.write("# older\n")
        self.assertTrue(restarts())
        with open(os.path.join(code, "gone.py"), "w") as f:
            f.write("")
        self.assertTrue(restarts())
        self.assertFalse(os.path.exists(os.path.join(code, "gone.py")))
        os.remove(os.path.join(code, "names.py"))
        self.assertTrue(restarts())
        self.assertFalse(restarts())

    def test_a_run_that_ended_before_the_restart_is_finished_by_the_next(self):
        """The files are up to date then and the old Hub still runs: only what the first run left tells (#5821)."""
        self.install()
        code = self.path(".local/share/nightdrive-hub/hub/main.py")
        unit = os.path.join(self.units, "nightdrive-hub.service")
        nightly = os.path.join(self.units, "nightdrive-hub-nightly.service")
        reload, restart = "systemctl --user daemon-reload", "systemctl --user restart nightdrive-hub.service"
        fail = os.path.join(self.stubs, "fail")
        for older, stops_at, restarted in (
                (code, "--user enable nightdrive-hub.service", False),
                (code, "--user restart nightdrive-hub.service", True),
                (unit, "--user daemon-reload", False),
                (nightly, "--user daemon-reload", False)):
            with self.subTest(older=os.path.basename(older), stops_at=stops_at):
                with open(older, "a") as f:
                    f.write("# older\n")
                with open(fail, "w") as f:
                    f.write(stops_at)
                log = len(self.log())
                status, out = self.run_script()
                self.assertNotEqual(status, 0, out)
                self.assertEqual(restart in self.log()[log:], restarted)
                with open(older) as f:
                    self.assertNotIn("# older", f.read())
                os.remove(fail)
                # A dry run in between doesn't take it as done
                self.install("--dry-run")
                log = len(self.log())
                self.install()
                ran = self.log()[log:]
                self.assertIn(reload, ran)
                self.assertIn(restart, ran)
                self.assertLess(ran.index(reload), ran.index(restart))
                log = len(self.log())
                self.install()
                self.assertNotIn(restart, self.log()[log:])

    def test_folder_with_a_space(self):
        data = self.path("my disk/hub")
        self.install("--data", data, "--backup", self.path("my disk/copy"), "--owner", "me@x")
        before = self.snapshot()
        out = self.install()
        self.assertEqual(self.snapshot(), before, out)
        self.assertIn("data: " + data, out)

    def test_other_port_stops_and_switches(self):
        self.install(*self.chosen())
        before = self.snapshot()
        code, out = self.run_script("--port", "8470")
        self.assertEqual(code, 1, out)
        self.assertIn("--switch-port", out)
        self.assertEqual(self.snapshot(), before)
        out = self.install("--port", "8470", "--switch-port")
        self.assertIn("port: 8443 -> 8470", out)
        self.assertIn("https://hub.example.ts.net:8470", out)
        # Served on several ports now (each old one stays until turned off), a run without --port takes the lowest,
        # by number: 8443, before 9000 and 10443
        self.install("--port", "10443", "--switch-port")
        out = self.install("--port", "9000", "--switch-port")
        out = self.install()
        self.assertIn("https://hub.example.ts.net:8443", out)
        code, out = self.run_script("--uninstall")
        self.assertEqual(code, 0, out)
        for port in ("8443", "8470", "9000", "10443"):
            self.assertIn("tailscale serve --https=%s off" % port, out)
        self.assertEqual(self.snapshot()[:2], ({}, '{"TCP": {}, "Web": {}}'))

    def test_other_data_folder_stops_before_any_change(self):
        self.install(*self.chosen())
        before, log = self.snapshot(), self.log()
        code, out = self.run_script("--data", self.path("other"))
        self.assertEqual(code, 1, out)
        self.assertIn("--switch-data", out)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(os.path.exists(self.path("other")))
        self.assertFalse([line for line in self.log()[len(log):] if line.startswith("systemctl")])
        # Confirmed, it switches, and keeps the rest
        out = self.install("--data", self.path("other"), "--switch-data")
        self.assertIn("data: %s -> %s" % (self.path("disk/hub"), self.path("other")), out)
        with open(os.path.join(self.units, "nightdrive-hub.service")) as f:
            unit = f.read()
        self.assertIn('--data "%s"' % self.path("other"), unit)
        self.assertIn('--owner "me@x"', unit)

    def test_tagged_machine_without_owner_changes_nothing(self):
        self.tagged(True)
        code, out = self.run_script()
        self.assertEqual(code, 1, out)
        self.assertIn("--owner", out)
        self.assertEqual(self.snapshot(), ({}, "", []))
        self.assertEqual([line for line in self.log() if not line.startswith("tailscale s")], [])
        # Installed with an owner, dropping it is stopped the same way
        self.install("--owner", "me@x")
        before = self.snapshot()
        code, out = self.run_script("--no-owner")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.snapshot(), before)

    def test_given_values_are_said_and_taken(self):
        self.install(*self.chosen())
        out = self.install("--owner", "you@x", "--backup", self.path("copy2"))
        self.assertIn("owner: me@x -> you@x", out)
        self.assertIn("nightly copy: %s -> %s" % (self.path("disk/copy"), self.path("copy2")), out)
        with open(os.path.join(self.units, "nightdrive-hub.service")) as f:
            self.assertIn('--owner "you@x"', f.read())
        with open(os.path.join(self.units, "nightdrive-hub-nightly.service")) as f:
            self.assertIn('"%s"' % self.path("copy2"), f.read())
        out = self.install("--no-owner")
        self.assertIn("owner: you@x -> the machine's Tailscale user", out)
        with open(os.path.join(self.units, "nightdrive-hub.service")) as f:
            self.assertNotIn("--owner", f.read())

    def unit(self, name):
        with open(os.path.join(self.units, name)) as f:
            return f.read()

    def test_offsite_is_set_up_kept_and_ended(self):
        repo, password = "sftp:backup-box:/home/hub", self.path(".config/nightdrive-hub/offsite-password")
        out = self.install("--offsite", repo)
        self.assertIn("Made the repository " + repo, out)
        with open(password) as f:
            secret = f.read().strip()
        self.assertGreater(len(secret), 30)
        self.assertNotIn(secret, out)
        self.assertEqual(os.stat(password).st_mode & 0o777, 0o600)
        unit = self.unit("nightdrive-hub-offsite.service")
        self.assertIn('offsite run "%s" --repo "%s"' % (self.path("nightdrive-hub-backup"), repo), unit)
        self.assertIn("AF_INET", unit)
        # What needs a user namespace has ssh refuse root's /etc/ssh/ssh_config.d, so the copy would never go
        self.assertIn("PrivateUsers=yes", self.unit("nightdrive-hub-nightly.service"))
        for line in ("PrivateUsers", "ProtectSystem", "PrivateTmp", "ReadWritePaths"):
            self.assertNotIn(line, unit)
        self.assertNotIn(self.path("nightdrive-hub") + '"', unit)      # the live data isn't its business
        self.assertIn("start nightdrive-hub-offsite.service", self.unit("nightdrive-hub-nightly.service"))
        # An update keeps it, without asking the repository, which may be out of reach then
        before, log = self.snapshot(), len(self.log())
        open(os.path.join(self.stubs, "unreachable"), "w").close()
        out = self.install()
        self.assertEqual(self.snapshot(), before, out)
        self.assertFalse([line for line in self.log()[log:] if line.startswith("restic")])
        self.assertIn("After=nightdrive-hub-offsite", self.unit("nightdrive-hub-nightly.service"))
        state = self.path(".local/state/nightdrive-hub/offsite.json")
        self.assertTrue(os.path.exists(state))
        out = self.install("--no-offsite")
        self.assertIn("%s -> none" % repo, out)
        self.assertIn("systemctl --user stop nightdrive-hub-offsite.service", self.log())
        self.assertFalse(os.path.exists(state))
        self.assertNotIn("nightdrive-hub-offsite.service", self.snapshot()[0])
        self.assertNotIn("offsite", self.unit("nightdrive-hub-nightly.service"))
        self.assertTrue(os.path.exists(password))

    def test_offsite_password_is_said_after_a_failed_init(self):
        """init failed once and left its password file: the run that makes the repository still says to save it."""
        password = self.path(".config/nightdrive-hub/offsite-password")
        os.makedirs(os.path.dirname(password))
        with open(password, "w") as f:
            f.write("left by the first try\n")
        self.assertIn("SAVE IT", self.install("--offsite", "sftp:backup-box:/home/hub"))

    def test_offsite_takes_no_password_in_the_address(self):
        """The service's process, its unit and the installer's words would all show it"""
        self.install()
        before = self.snapshot()
        for repo in ("rest:https://me:hunter2@box:8000/hub", "rest:http://:hunter2@box/", "rest:https://me:hun/ter2@box:8000/hub",
                     "rest:https://me@example.com:hunter2@box:8000/hub", "rest:https://me@example.com:hun/ter2@box:8000/hub",
                     "rest:https://me:hun@ter2@box/", "rest:https://me:hunter2@[::1]:8000/",
                     "rclone::sftp,host=box,user=me,pass=hunter2:hub", "rclone::sftp,key_file_pass=hunter2,host=box:hub",
                     "rclone::s3,access_key_id=me,secret_access_key=hunter2:hub",
                     "rclone::webdav,bearer_token=hunter2,url='https://box/':hub"):
            code, out = self.run_script("--offsite", repo)
            self.assertEqual(code, 1, out)
            self.assertIn("has a password in it", out)
            self.assertNotRegex(out, "hun[/@]?ter2")
            self.assertEqual(self.snapshot(), before)
        for repo in ("sftp://me@box:2222//srv/hub", "rest:https://box/me@home/", "s3:https://s3.example.com/hub",
                     "rest:https://box:8000/me@home/", "rest:https://me@example.com@box:8000/me@home/",
                     "rest:https://[::1]:8000/me@home/", "sftp:me@box:/srv/me@home",
                     "rclone::sftp,host=box,key_file=/home/me/.ssh/hub,ask_password=false:hub"):
            self.install("--offsite", repo)

    def test_a_rest_servers_password_goes_in_a_file_of_its_own(self):
        """The advice followed as it is said: a file for this user alone, read the same by the shell and by systemd"""
        code, out = self.run_script("--offsite", "rest:https://me:hunter2@box:8000/hub")
        self.assertEqual(code, 1, out)
        env = self.path(".config/nightdrive-hub/offsite-env")
        make = next(line for line in out.splitlines() if "install -D" in line)
        subprocess.run(["sh", "-c", make], env=self.env, check=True)
        self.assertEqual(os.stat(env).st_mode & 0o777, 0o600)
        secret = "50%h a  b$HOME\\n#\"x"
        with open(env, "w") as f:
            f.write("RESTIC_REST_USERNAME='me@example.com'\nRESTIC_REST_PASSWORD='%s'\n" % secret)
        load = out[out.index("set -a;"):].splitlines()[0]
        r = subprocess.run(["sh", "-c", load + '; exec printenv RESTIC_REST_PASSWORD'], env=self.env,
                           capture_output=True, text=True, check=True)
        self.assertEqual(r.stdout, secret + "\n")
        out = self.install("--offsite", "rest:https://box:8000/hub")
        unit = self.unit("nightdrive-hub-offsite.service")
        self.assertIn("\nEnvironmentFile=-%s\n" % env, unit)
        self.assertNotIn(secret, unit + out)

    def test_a_password_an_older_one_took_isnt_said(self):
        """An --offsite set up before the address was checked: it goes on, and says how to be rid of the password"""
        self.install("--offsite", "rest:https://box:8000/hub")
        unit = self.path(".config/systemd/user/nightdrive-hub-offsite.service")
        with open(unit) as f:
            old = f.read().replace("//box:", "//me:hunter2@box:")
        for args in ((), ("--no-offsite",), ("--offsite", "sftp:box:hub"), ("--uninstall",)):
            with open(unit, "w") as f:
                f.write(old)
            out = self.install(*args)
            self.assertIn("(an address with a password in it)", out)
            self.assertNotIn("hunter2", out)
            self.assertEqual("run this again with --offsite" in out, not args)

    def test_offsite_out_of_reach_changes_nothing(self):
        self.install()
        before = self.snapshot()
        open(os.path.join(self.stubs, "unreachable"), "w").close()
        code, out = self.run_script("--offsite", "sftp:backup-box:/home/hub")
        self.assertEqual(code, 1, out)
        self.assertIn("Permission denied (publickey)", out)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(os.path.exists(self.path(".config/nightdrive-hub/offsite-password")))

    def test_uninstall_removes_the_offsite_service(self):
        self.install("--offsite", "/mnt/disk/hub")
        code, out = self.run_script("--uninstall")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.snapshot()[0], {})
        self.assertIn("/mnt/disk/hub", out)

    def test_uninstall_finds_the_port_and_data(self):
        self.install(*self.chosen())
        code, out = self.run_script("--uninstall")
        self.assertEqual(code, 0, out)
        self.assertIn("tailscale serve --https=8443 off", out)
        self.assertIn(self.path("disk/hub"), out)
        self.assertEqual(self.snapshot()[:2], ({}, '{"TCP": {}, "Web": {}}'))


if __name__ == "__main__":
    unittest.main()
