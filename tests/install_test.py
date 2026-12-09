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

    def test_uninstall_finds_the_port_and_data(self):
        self.install(*self.chosen())
        code, out = self.run_script("--uninstall")
        self.assertEqual(code, 0, out)
        self.assertIn("tailscale serve --https=8443 off", out)
        self.assertIn(self.path("disk/hub"), out)
        self.assertEqual(self.snapshot()[:2], ({}, '{"TCP": {}, "Web": {}}'))


if __name__ == "__main__":
    unittest.main()
