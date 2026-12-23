#!/usr/bin/env bash
# Install Nightdrive Hub on this machine for its own user, and put it on the user's tailnet.
#
#   ./install-server.sh [--port 8470] [--data ~/nightdrive-hub] [--backup ~/nightdrive-hub-backup]
#                       [--offsite REPO | --no-offsite] [--owner LOGIN | --no-owner]
#                       [--switch-data] [--switch-port] [--dry-run]
#   ./install-server.sh --uninstall [--dry-run]
#
# Runs from a checkout of this repo, as the user whose Hub it is (never root), and may be run again: it only does
# what isn't done yet. Run again, it keeps what the installed Hub has (its data folder, copy, owner and port) for
# each option not given and says what a given one changes. It moves the Hub to another data folder only with
# --switch-data (a different Hub to the devices) and to another port only with --switch-port (a different address).
# Its checks come before it changes anything. It says what it does, step by step. What needs sudo it prints for the
# user to run: linger, and
# tailscale serve (Tailscale lets only root serve a Unix socket, even to its operator). It never touches another
# service: an HTTPS port that tailscale serve or a program already uses stops it.
#
# What it makes:
#   DATA (default ~/nightdrive-hub, mode 700)            the files and their history (protocol.md › On the Hub's disk)
#   ~/.local/share/nightdrive-hub/hub/                    a copy of the server's code
#   ~/.config/systemd/user/nightdrive-hub.service         the server, on a Unix socket in $XDG_RUNTIME_DIR
#   tailscale serve --https=PORT                          the tailnet's HTTPS to that socket
#   ~/.config/systemd/user/nightdrive-hub-nightly.{service,timer}   each night: prune (90 days), a copy to BACKUP,
#                                                         doctor (a failed run shows in systemctl --user --failed)
#   ~/.config/systemd/user/nightdrive-hub-podcasts.service          fetches the subscribed podcasts' feeds
#                                                         (install/podcasts.sh, docs/podcasts.md)
#   with --offsite REPO (needs restic): ~/.config/systemd/user/nightdrive-hub-offsite.service, started after each
#                                                         nightly run: BACKUP to restic's REPO (hub/offsite.py), its
#                                                         password in ~/.config/nightdrive-hub/offsite-password;
#                                                         a rest server's login in offsite-env there, if you make it
# --uninstall removes all but DATA, BACKUP, REPO, its password and offsite-env, which it leaves for the user to keep or delete.
set -euo pipefail

PORT=8470                                   # the Hub's usual port; 443 is often a web server's already
DATA="$HOME/nightdrive-hub"
BACKUP="$HOME/nightdrive-hub-backup"       # the nightly copy: the same disk, so a guard against mistakes, not a fault
APP="${XDG_DATA_HOME:-$HOME/.local/share}/nightdrive-hub"
UNIT_NAME=nightdrive-hub.service
UNITS="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT="$UNITS/$UNIT_NAME"
NIGHTLY=nightdrive-hub-nightly
OFFSITE_UNIT=nightdrive-hub-offsite
OFFSITE=""                                  # restic's repository for the copy off this machine; none by default
OFFSITE_PASSWORD="${XDG_CONFIG_HOME:-$HOME/.config}/nightdrive-hub/offsite-password"
OFFSITE_ENV="${OFFSITE_PASSWORD%/*}/offsite-env"        # the user's own, if any: what restic needs to log in (600)
OFFSITE_STATE="$HOME/.local/state/nightdrive-hub"      # offsite.py's state_file() is in it
OFFSITE_CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/nightdrive-hub"
RUNTIME="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
SOCK="$RUNTIME/nightdrive-hub/hub.sock"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OWNER=""
DRY=0
UNINSTALL=0
SWITCH_DATA=0
SWITCH_PORT=0
GIVEN=" "                                   # the options given, as " port data backup offsite owner "

usage() { sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [ $# -gt 0 ]; do
    case "$1" in
        --port) PORT="$2"; GIVEN="$GIVEN port "; shift ;;
        --data) DATA="$2"; GIVEN="$GIVEN data "; shift ;;
        --backup) BACKUP="$2"; GIVEN="$GIVEN backup "; shift ;;
        --offsite) OFFSITE="$2"; GIVEN="$GIVEN offsite "; shift ;;
        --no-offsite) OFFSITE=""; GIVEN="$GIVEN offsite " ;;
        --owner) OWNER="$2"; GIVEN="$GIVEN owner "; shift ;;
        --no-owner) OWNER=""; GIVEN="$GIVEN owner " ;;
        --switch-data) SWITCH_DATA=1 ;;
        --switch-port) SWITCH_PORT=1 ;;
        --dry-run) DRY=1 ;;
        --uninstall) UNINSTALL=1 ;;
        -h|--help) usage ;;
        *) echo "Unknown option: $1" >&2; usage 2 ;;
    esac
    shift
done

say() { printf '\n== %s\n' "$*"; }
note() { printf '   %s\n' "$*"; }
die() { printf '\nStopped: %s\n' "$*" >&2; exit 1; }
# Runs a change, or with --dry-run only shows it
run() {
    if [ "$DRY" = 1 ]; then note "would run: $*"; else note "\$ $*"; "$@"; fi
}

# shellcheck source=install/podcasts.sh
. "$SRC/install/podcasts.sh"

given() { case "$GIVEN" in *" $1 "*) return 0 ;; esac; return 1; }

[ "$(id -u)" != 0 ] || die "run this as the Hub's own user, not root: the Hub is a user's service."
[[ "$PORT" =~ ^[0-9]+$ ]] && [ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || die "--port is a number 1-65535."
case "$DATA" in /*) ;; *) DATA="$PWD/$DATA" ;; esac
case "$BACKUP" in /*) ;; *) BACKUP="$PWD/$BACKUP" ;; esac
# As the units have them, so a folder given again with a trailing slash isn't another folder
while [ "${DATA%/}" != "$DATA" ] && [ "$DATA" != / ]; do DATA="${DATA%/}"; done
while [ "${BACKUP%/}" != "$BACKUP" ] && [ "$BACKUP" != / ]; do BACKUP="${BACKUP%/}"; done
# restic's own forms (sftp:HOST:/folder, s3:...) as they are; a folder on another disk from its root, as the service
# starts elsewhere
case "$OFFSITE" in ""|/*|*:*) ;; *) OFFSITE="$PWD/$OFFSITE" ;; esac
# They go in systemd units, which expand % and $ and split at quotes, backslashes and lines
case "$DATA$BACKUP$OWNER$OFFSITE" in
    *[[:cntrl:]%\"\\\$]*)
        die "--data, --backup, --offsite and --owner can't hold %, \$, \", \\ or a control character: they go in systemd units." ;;
esac
# In the address the password would be read by every user of this machine: in the service's process while the copy goes, in
# its unit and in what this prints
# - NAME:PASSWORD@ in the authority: what is before the first / ? or #, up to its last @, as the name may be an e-mail
# - a password with one of those three in it: what stands for the port isn't a number, and an @ comes later. An @ in the
#   path alone (https://box:8000/me@home/) is no password.
# - the options rclone takes in the address (rclone::sftp,host=box,pass=...:folder) that hold a secret
has_password() {
    printf '%s' "$1" | grep -Eq \
        -e '://[^/?#]*:[^/?#]*@' \
        -e '://([^/?#]*@)?(\[[^]]*\]|[^]/?#@:[]*):([^/?#]*[^0-9/?#][^/?#]*)?[/?#].*@' && return 0
    printf '%s' "$1" | grep -Eo '[,:][a-z0-9_]+=' | grep -Ev '^.(ask_password|public_key)=' |
        grep -Eq '(pass|password2?|passphrase|secret|token|key|key_pem|key_base64|service_account_credentials|config_credentials|sas_url|connection_string|access_grant|mnemonic|cookies|headers)=$'
}
masked() { if has_password "$1"; then printf '(an address with a password in it)'; else printf '%s' "$1"; fi; }
WITHOUT="Give it without the password. For restic's rest server (rest:https://HOST/...), the service reads its user and
   password from a file only you can read:
     install -D -m 600 /dev/null \"$OFFSITE_ENV\"
   and in it, with an editor, these two lines, the quotes as here:
     RESTIC_REST_USERNAME='...'
     RESTIC_REST_PASSWORD='...'
   Then for this run too, in the shell you start it from: set -a; . \"$OFFSITE_ENV\"; set +a
   For rclone: a remote of its own (rclone config), and --offsite rclone:REMOTE:FOLDER."
if has_password "$OFFSITE"; then
    die "the address given with --offsite has a password in it, which every user of this machine could read.
   $WITHOUT"
fi
[ "$DRY" = 0 ] || note "(dry run: nothing is changed)"

have_tailscale() { command -v tailscale >/dev/null 2>&1; }

# The HTTPS ports tailscale serve passes to this Hub's socket, lowest first, empty when none
served_ports() {
    have_tailscale || return 0
    tailscale serve status --json 2>/dev/null | SOCK="$SOCK" python3 -c '
import json, os, sys
want = "unix:" + os.environ["SOCK"]
try:
    cfg = json.loads(sys.stdin.read() or "{}")
except ValueError:
    cfg = {}
ports = sorted({int(host.rsplit(":", 1)[-1]) for host, web in (cfg.get("Web") or {}).items()
                if any(h.get("Proxy") == want for h in (web.get("Handlers") or {}).values())})
print(" ".join(map(str, ports)))' || true
}

# What the installed Hub has, read back from its units and tailscale serve: a run that doesn't name them keeps them.
# Before, a run without them (an update) moved the Hub to an empty ~/nightdrive-hub, a different Hub to every device,
# pointed the nightly copy at it and dropped the owner a tagged machine needs (#4683). The values were written in
# "…" by this script, which lets none of them hold a quote.
unit_arg() {  # FILE SED-EXPRESSION: the first ExecStart value it picks out
    [ -f "$1" ] || return 0
    sed -n "/^ExecStart=/s/$2/\\1/p" "$1" | head -n 1
}
HAD_DATA="$(unit_arg "$UNIT" '.* serve --data "\([^"]*\)".*')"
HAD_OWNER="$(unit_arg "$UNIT" '.* serve .* --owner "\([^"]*\)".*')"
[ -n "$HAD_DATA" ] || HAD_DATA="$(unit_arg "$UNITS/$NIGHTLY.service" '.* prune --data "\([^"]*\)".*')"
HAD_BACKUP="$(unit_arg "$UNITS/$NIGHTLY.service" '.* backup --data "[^"]*" "\([^"]*\)".*')"
HAD_OFFSITE="$(unit_arg "$UNITS/$OFFSITE_UNIT.service" '.* --repo "\([^"]*\)".*')"
HAD_PORTS="$(served_ports)"
# A Hub served on more than one port (an old one never turned off) keeps the one --port names, or the lowest
case " $HAD_PORTS " in
    "  ") HAD_PORT="" ;;
    *" $PORT "*) if given port; then HAD_PORT="$PORT"; else HAD_PORT="${HAD_PORTS%% *}"; fi ;;
    *) HAD_PORT="${HAD_PORTS%% *}" ;;
esac
given port || PORT="${HAD_PORT:-$PORT}"
given data || DATA="${HAD_DATA:-$DATA}"
given backup || BACKUP="${HAD_BACKUP:-$BACKUP}"
given offsite || OFFSITE="$HAD_OFFSITE"
given owner || OWNER="${HAD_OWNER:-$OWNER}"

# The serve config on PORT: "none", "ours" or what it serves now
serve_state() {
    tailscale serve status --json 2>/dev/null | SOCK="$SOCK" PORT="$PORT" python3 -c '
import json, os, sys
port, want = os.environ["PORT"], "unix:" + os.environ["SOCK"]
try:
    cfg = json.loads(sys.stdin.read() or "{}")
except ValueError:
    cfg = {}
if port not in (cfg.get("TCP") or {}):
    print("none")
    sys.exit()
proxies = [h.get("Proxy") or h.get("Path") or h.get("Text") or "?"
           for host, web in (cfg.get("Web") or {}).items() if host.endswith(":" + port)
           for h in (web.get("Handlers") or {}).values()]
print("ours" if proxies == [want] else ", ".join(proxies) or "TCP forwarding")'
}

# --- Uninstall ---------------------------------------------------------------------------------------------------

if [ "$UNINSTALL" = 1 ]; then
    say "Stopping the Hub and removing its service"
    if [ -f "$UNIT" ]; then
        run systemctl --user disable --now "$UNIT_NAME" || true
        run rm -f "$UNIT"
    else
        note "no service: nothing to stop"
    fi
    podcasts_uninstall
    if [ -f "$UNITS/$NIGHTLY.timer" ]; then
        run systemctl --user disable --now "$NIGHTLY.timer" || true
        run rm -f "$UNITS/$NIGHTLY.timer" "$UNITS/$NIGHTLY.service"
    fi
    if [ -f "$UNITS/$OFFSITE_UNIT.service" ]; then
        run systemctl --user stop "$OFFSITE_UNIT.service" || true       # one that runs would write its state again
        run rm -f "$UNITS/$OFFSITE_UNIT.service"
    fi
    run rm -rf "$OFFSITE_CACHE" "$OFFSITE_STATE/offsite.json"
    run systemctl --user daemon-reload
    say "Removing the server's code"
    if [ -d "$APP" ]; then run rm -rf "$APP"; else note "no code in $APP"; fi
    say "Taking the Hub off the tailnet"
    # Every port serving the Hub's socket, an old one left after --switch-port too
    for p in $HAD_PORTS; do
        if ! run tailscale serve --https="$p" off; then
            note "Tailscale lets only root change a Unix socket's serve. Run it yourself:"
            note "    sudo tailscale serve --https=$p off"
        fi
    done
    [ -n "$HAD_PORTS" ] || note "tailscale serve has nothing of the Hub's"
    say "Left as it is: the data"
    note "$DATA holds the synced files and their history. Every device has its own copy, so"
    note "deleting this loses nothing the devices don't have: rm -rf '$DATA'"
    [ ! -d "$BACKUP" ] || note "$BACKUP is the nightly copy of it: rm -rf '$BACKUP'"
    [ -z "$HAD_OFFSITE" ] || note "$(masked "$HAD_OFFSITE") has its copies off this machine; their password: $OFFSITE_PASSWORD"
    exit 0
fi

# --- Install -----------------------------------------------------------------------------------------------------

say "Python 3.9 or newer"
PY=""
for cand in python3 python3.14 python3.13 python3.12 python3.11 python3.10 python3.9; do
    p="$(command -v "$cand" 2>/dev/null)" || continue
    if "$p" -c 'import sqlite3, sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then PY="$p"; break; fi
done
[ -n "$PY" ] || die "no Python 3.9 or newer with sqlite3 found."
note "$PY ($("$PY" -c 'import sys, sqlite3; print(sys.version.split()[0], "with SQLite", sqlite3.sqlite_version)'))"

# Everything that can stop the run comes here, before anything is written or restarted: stopped later, it left a Hub
# already moved or without its owner (#4683).
say "What the installed Hub has, and what changes"
if [ -f "$UNIT" ] && [ -z "$HAD_DATA" ]; then
    die "$UNIT doesn't say where the Hub's data is (--data \"…\" in ExecStart). Say it: --data DIR"
fi
if [ -z "$HAD_DATA" ]; then
    note "no Hub installed yet"
elif [ "$DATA" != "$HAD_DATA" ] && [ "$SWITCH_DATA" = 0 ]; then
    die "the installed Hub's data is in $HAD_DATA, not $DATA.
   A Hub on another data folder is a different Hub to the devices: they stop syncing until each joins it again.
   To keep the Hub, run this without --data. To switch it to $DATA all the same, add --switch-data."
elif [ "$DATA" != "$HAD_DATA" ]; then
    note "data: $HAD_DATA -> $DATA (--switch-data; $HAD_DATA is left as it is, and every device joins again)"
else
    note "data: $DATA"
fi
if [ -n "$HAD_BACKUP" ] && [ "$BACKUP" != "$HAD_BACKUP" ]; then
    note "nightly copy: $HAD_BACKUP -> $BACKUP ($HAD_BACKUP is left as it is)"
elif [ -n "$HAD_DATA" ]; then
    note "nightly copy: $BACKUP"
fi
if [ "$OFFSITE" != "$HAD_OFFSITE" ]; then
    note "copy off this machine: $(masked "${HAD_OFFSITE:-none}") -> ${OFFSITE:-none}"
elif [ -n "$OFFSITE" ]; then
    note "copy off this machine: $(masked "$OFFSITE")"
    if has_password "$OFFSITE"; then
        note "  every user of this machine can read that password: run this again with --offsite ADDRESS. $WITHOUT"
    fi
fi
if [ -n "$HAD_DATA" ] && [ "$OWNER" != "$HAD_OWNER" ]; then
    nobody="the machine's Tailscale user"
    note "owner: ${HAD_OWNER:-$nobody} -> ${OWNER:-$nobody}"
elif [ -n "$OWNER" ]; then
    note "owner: $OWNER"
fi
if [ -n "$HAD_PORT" ] && [ "$PORT" != "$HAD_PORT" ] && [ "$SWITCH_PORT" = 0 ]; then
    die "the installed Hub is served on port $HAD_PORT, not $PORT.
   On another port it has another address: every device joins it again.
   To keep it, run this without --port (or --port $HAD_PORT). To move it to $PORT all the same, add --switch-port."
elif [ -n "$HAD_PORT" ] && [ "$PORT" != "$HAD_PORT" ]; then
    note "port: $HAD_PORT -> $PORT (--switch-port; every device joins the new address, and port $HAD_PORT's serve"
    note "stays until: sudo tailscale serve --https=$HAD_PORT off)"
elif [ -n "$HAD_PORT" ]; then
    note "port: $PORT"
fi

say "Tailscale"
have_tailscale || die "Tailscale isn't installed. Install it (tailscale.com/download), log in, and run this again."
read -r TS_NAME TS_TAGGED TS_CERT < <(tailscale status --json 2>/dev/null | python3 -c '
import json, sys
try:
    s = json.load(sys.stdin)
    me = s["Self"]
    ok = s.get("BackendState") == "Running"
    print(me["DNSName"].rstrip(".") if ok else "-", "yes" if me.get("Tags") else "no",
          "yes" if s.get("CertDomains") else "no")
except Exception:
    print("- no no")') || true
[ "${TS_NAME:--}" != - ] || die "Tailscale isn't connected here (tailscale status). Log in, and run this again."
[ "$TS_CERT" = yes ] || die "the tailnet has no HTTPS certificates. Turn them on in Tailscale's admin console
   (DNS > HTTPS Certificates), and run this again."
if [ "$TS_TAGGED" = yes ] && [ -z "$OWNER" ]; then
    die "this machine is tagged, so it has no Tailscale user to let in. Say whose Hub it is: --owner you@example.com"
fi
URL="https://$TS_NAME:$PORT"
state="$(serve_state)"
case "$state" in
    ours|none) ;;
    *) die "tailscale serve already uses port $PORT for something else ($state). Pick another: --port N" ;;
esac
# serve answers on the tailnet address in place of anything listening there: don't hide a program's port
if [ "$state" = none ] && ss -ltnH "sport = :$PORT" 2>/dev/null | grep -q .; then
    die "a program here already listens on port $PORT; tailscale serve would hide it on the tailnet.
   Pick another: --port N"
fi
note "$TS_NAME, HTTPS port $PORT: $([ "$state" = ours ] && echo "the Hub's already" || echo "free")"

# Last of the checks, as it makes the repository. Only when asked for: an update goes on while the repository is out of
# reach, and one that fails to open here changes nothing of the Hub.
if [ -n "$OFFSITE" ] && given offsite; then
    say "The repository for the copy off this machine, $OFFSITE"
    command -v restic >/dev/null 2>&1 || die "restic isn't installed: sudo dnf install restic (on RHEL, Rocky or Alma
   from EPEL: sudo dnf install epel-release first; on Debian or Ubuntu: sudo apt install restic). Then run this again."
    if [ "$DRY" = 1 ]; then
        note "would open it, or make it with a new password in $OFFSITE_PASSWORD"
    else
        out="$(cd "$SRC" && "$PY" -m hub offsite setup --repo "$OFFSITE" --password-file "$OFFSITE_PASSWORD" 2>&1)" ||
            die "$out
   For a server over SSH: its host in ~/.ssh/config with a key that has no passphrase, and log in once by hand
   (sftp HOST), which asks whether to trust it. A repository made before needs its password in
   $OFFSITE_PASSWORD (chmod 600)."
        while IFS= read -r line; do note "$line"; done <<<"$out"
    fi
fi

say "The data folder, $DATA, for this user alone (700)"
if [ -d "$DATA" ]; then
    note "it is there"
    [ "$(stat -c %a "$DATA")" = 700 ] || run chmod 700 "$DATA"
else
    run mkdir -p -m 700 "$DATA"
fi

say "The server's code, in $APP/hub"
[ -f "$SRC/hub/main.py" ] || die "run this from a checkout of nightdrive-hub ($SRC has no hub/)."
# Whether two folders have the same files with the same contents, __pycache__ aside. By Python, which the Hub needs
# anyway: a minimal server has no diff, and every run would then look like an update and restart the Hub.
same_code() {
    "$PY" -I - "$1" "$2" 2>/dev/null <<'PY'
import os, sys
def files(top):
    found = {}
    for folder, dirs, names in os.walk(top):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in names:
            path = os.path.join(folder, name)
            with open(path, "rb") as f:
                found[os.path.relpath(path, top)] = f.read()
    return found
sys.exit(files(sys.argv[1]) != files(sys.argv[2]))
PY
}
# There from before the first change the running Hub or systemd must be told of until they have been: a run that ends in
# between (ssh drops, Ctrl-C, a systemctl that fails) leaves it, and the next one, which finds the files up to date,
# still reloads and restarts instead of leaving the old code running (#5821).
UNFINISHED="$APP/update-unfinished"
unfinished() { run mkdir -p "$APP"; run touch "$UNFINISHED"; }
finished() { if [ -e "$UNFINISHED" ]; then run rm -f "$UNFINISHED"; fi; }
CHANGED=0
RESUMED=0
if [ -e "$UNFINISHED" ]; then
    CHANGED=1
    RESUMED=1
    note "an earlier run ended before it was done: this one restarts the Hub"
fi
if [ -d "$APP/hub" ] && same_code "$SRC/hub" "$APP/hub"; then
    note "up to date"
else
    CHANGED=1
    # Copied beside and swapped in, so a running Hub never sees half of the new code
    unfinished
    run rm -rf "$APP/hub.new"
    run cp -r "$SRC/hub" "$APP/hub.new"
    run rm -rf "$APP/hub.new/__pycache__" "$APP/hub.old"
    if [ -d "$APP/hub" ]; then run mv "$APP/hub" "$APP/hub.old"; fi
    run mv "$APP/hub.new" "$APP/hub"
    run rm -rf "$APP/hub.old"
fi

say "The service, $UNIT_NAME (systemd, this user's)"
# Both units run sandboxed: they write only their data (and the socket's folder, and the copy), see only what a user
# service needs and can't load or start anything odd. IPAddressDeny isn't here: a user service can't load the BPF it
# needs, so it would only look like a guard, nor PrivateNetwork, which a user service can't have either; AF_UNIX alone
# keeps both off the network (the Hub's tailscale status reaches tailscaled by its socket).
SANDBOX="NoNewPrivileges=yes
LockPersonality=yes
MemoryDenyWriteExecute=yes
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
SystemCallArchitectures=native
SystemCallFilter=@system-service
SystemCallErrorNumber=EPERM"
# All the off-site service gets: any of the below puts it in a user namespace, where root's files show as nobody's, and
# ssh then refuses its own /etc/ssh/ssh_config.d ("Bad owner or permissions")
OFFSITE_SANDBOX="$SANDBOX"
# These need a mount namespace, which a user service gets inside a user namespace mapping only this user: root
# (tailscaled) then shows as nobody on the socket, which the Hub allows for (access.py › tailscaled_uid). PrivateUsers
# is said, not left implied: systemd 252 (EL9) starts a user service with ProtectSystem alone and quietly leaves it
# out, and without PrivateUsers fails some of the rest (218/CAPABILITIES). Each is tried first and left out where it
# can't start, all of them on a kernel without unprivileged user namespaces.
MOUNTS="ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes"
try_props() {
    systemd-run --user --quiet --wait --collect -p NoNewPrivileges=yes -p PrivateUsers=yes "$@" true >/dev/null 2>&1
}
if try_props; then
    SANDBOX="$SANDBOX
PrivateUsers=yes"
    left_out=""
    while IFS= read -r line; do
        if try_props -p "$line"; then SANDBOX="$SANDBOX
$line"; else left_out="$left_out ${line%%=*}"; fi
    done <<<"$MOUNTS"
    [ -z "$left_out" ] || note "left out, as a user's service can't have them here:$left_out"
else
    note "this kernel doesn't let a user's service have a user namespace: the services run without ProtectSystem,"
    note "ProtectHome and the like, with system call filters only"
fi
owner_arg=""
[ -z "$OWNER" ] || owner_arg=" --owner \"$OWNER\""
want_unit="[Unit]
Description=Nightdrive Hub: carries apps' files between one person's devices

[Service]
WorkingDirectory=$APP
ExecStart=$PY -m hub serve --data \"$DATA\" --socket %t/nightdrive-hub/hub.sock --podcasts-socket %t/$PODCASTS_SOCK$owner_arg
UMask=0077
Restart=on-failure
RestartSec=5
RuntimeDirectory=nightdrive-hub
RuntimeDirectoryMode=0700
RuntimeDirectoryPreserve=yes
ReadWritePaths=\"$DATA\"
$SANDBOX
RestrictAddressFamilies=AF_UNIX

[Install]
WantedBy=default.target"
if [ -f "$UNIT" ] && [ "$(cat "$UNIT")" = "$want_unit" ]; then
    note "up to date"
    [ "$RESUMED" = 0 ] || run systemctl --user daemon-reload       # it may have been written but never read
else
    CHANGED=1
    unfinished
    run mkdir -p "$(dirname "$UNIT")"
    if [ "$DRY" = 1 ]; then note "would write $UNIT"; else printf '%s\n' "$want_unit" >"$UNIT"; note "wrote $UNIT"; fi
    run systemctl --user daemon-reload
fi
run systemctl --user enable "$UNIT_NAME"
if [ "$CHANGED" = 1 ] || ! systemctl --user is-active --quiet "$UNIT_NAME"; then
    run systemctl --user restart "$UNIT_NAME"
fi
if [ "$DRY" = 0 ]; then
    for _ in $(seq 50); do [ -S "$SOCK" ] && break; sleep 0.1; done
    systemctl --user is-active --quiet "$UNIT_NAME" && [ -S "$SOCK" ] ||
        die "the service didn't start. See: journalctl --user -u $UNIT_NAME -n 20"
    note "running, on $SOCK"
fi

say "The podcasts' service, $PODCASTS_UNIT: fetches the feeds you subscribe to on your devices"
# Before it starts: a folder that isn't there yet can't be hidden from it
[ -d "$BACKUP" ] || run mkdir -p -m 700 "$BACKUP"
[ -z "$OFFSITE" ] || [ -d "$OFFSITE_CACHE" ] || run mkdir -p -m 700 "$OFFSITE_CACHE"
podcasts_install "$CHANGED"

say "Each night: prune versions replaced over 90 days ago, copy to $BACKUP, check (doctor)"
# Made here, empty: the sandbox can only let the copy write into a folder that is there
[ -d "$BACKUP" ] || run mkdir -p -m 700 "$BACKUP"
# What takes the copy off this machine is a service of its own, as this one has no network. ExecStopPost, so that it goes
# after a run whose doctor found a problem too (its copy was made), and on a systemd before 249, without OnSuccess=.
# After=: a nightly run started while a long copy still goes waits for it, rather than change what restic reads.
start_offsite=""
after_offsite=""
[ -z "$OFFSITE" ] || after_offsite="
After=$OFFSITE_UNIT.service"
[ -z "$OFFSITE" ] || start_offsite="
ExecStopPost=$(command -v systemctl) --user --no-block start $OFFSITE_UNIT.service"
# EnvironmentFile takes its path as it is, without quotes; - as most have no such file
want_offsite="[Unit]
Description=Nightdrive Hub: the nightly copy to a place off this machine

[Service]
Type=oneshot
WorkingDirectory=$APP
ExecStart=$PY -m hub offsite run \"$BACKUP\" --repo \"$OFFSITE\" --password-file \"$OFFSITE_PASSWORD\" --cache \"$OFFSITE_CACHE\"
EnvironmentFile=-$OFFSITE_ENV
UMask=0077
Nice=10
TimeoutStartSec=12h
$OFFSITE_SANDBOX
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK"
# Prune first, so the copy matches the Hub; doctor last, so a problem fails the run where systemctl shows it
want_nightly_service="[Unit]
Description=Nightdrive Hub: prune, copy and check the data$after_offsite

[Service]
Type=oneshot
WorkingDirectory=$APP
ExecStart=$PY -m hub prune --data \"$DATA\"
ExecStart=$PY -m hub backup --data \"$DATA\" \"$BACKUP\"
ExecStart=$PY -m hub doctor --data \"$DATA\"$start_offsite
UMask=0077
Nice=10
ReadWritePaths=\"$DATA\" \"$BACKUP\"
$SANDBOX
RestrictAddressFamilies=AF_UNIX"
want_nightly_timer="[Unit]
Description=Nightdrive Hub: each night

[Timer]
OnCalendar=*-*-* 03:30
RandomizedDelaySec=30min
Persistent=true

[Install]
WantedBy=timers.target"
if [ -f "$UNITS/$NIGHTLY.service" ] && [ "$(cat "$UNITS/$NIGHTLY.service")" = "$want_nightly_service" ] &&
    [ -f "$UNITS/$NIGHTLY.timer" ] && [ "$(cat "$UNITS/$NIGHTLY.timer")" = "$want_nightly_timer" ]; then
    note "up to date"
elif [ "$DRY" = 1 ]; then
    note "would write $UNITS/$NIGHTLY.service and .timer"
else
    unfinished
    printf '%s\n' "$want_nightly_service" >"$UNITS/$NIGHTLY.service"
    printf '%s\n' "$want_nightly_timer" >"$UNITS/$NIGHTLY.timer"
    note "wrote $UNITS/$NIGHTLY.service and .timer"
    run systemctl --user daemon-reload
    finished
fi
if [ -z "$OFFSITE" ]; then
    if [ -f "$UNITS/$OFFSITE_UNIT.service" ]; then
        run systemctl --user stop "$OFFSITE_UNIT.service" || true       # one that runs would write its state again
        run rm -f "$UNITS/$OFFSITE_UNIT.service"
        run systemctl --user daemon-reload
        note "no copy off this machine any more; $(masked "$HAD_OFFSITE") and its password ($OFFSITE_PASSWORD) are left as they are"
    fi
    # Without its state the Hub no longer tells the devices of it
    if [ -e "$OFFSITE_STATE/offsite.json" ] || [ -d "$OFFSITE_CACHE" ]; then
        run rm -rf "$OFFSITE_CACHE" "$OFFSITE_STATE/offsite.json"
    fi
else
    [ -d "$OFFSITE_STATE" ] || run mkdir -p -m 700 "$OFFSITE_STATE"
    [ -d "$OFFSITE_CACHE" ] || run mkdir -p -m 700 "$OFFSITE_CACHE"
    if [ -f "$UNITS/$OFFSITE_UNIT.service" ] && [ "$(cat "$UNITS/$OFFSITE_UNIT.service")" = "$want_offsite" ]; then
        note "then to $(masked "$OFFSITE"): up to date"
    elif [ "$DRY" = 1 ]; then
        note "would write $UNITS/$OFFSITE_UNIT.service"
    else
        unfinished
        printf '%s\n' "$want_offsite" >"$UNITS/$OFFSITE_UNIT.service"
        note "wrote $UNITS/$OFFSITE_UNIT.service: after each nightly run, the copy to $(masked "$OFFSITE")"
        run systemctl --user daemon-reload
        finished
    fi
fi
run systemctl --user enable --now "$NIGHTLY.timer"
note "the last run: systemctl --user status $NIGHTLY; now: systemctl --user start $NIGHTLY"

say "Keeping it running when you're logged out (linger)"
if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" = yes ]; then
    note "on"
else
    note "Off: the Hub stops when you log out and doesn't start after a reboot. Turning it on needs sudo, once:"
    note "    sudo loginctl enable-linger $USER"
    note "(It lets this user's own services run without a login. Nothing else changes.)"
fi

say "On the tailnet: tailscale serve, HTTPS port $PORT"
if [ "$state" = ours ]; then
    note "already serving $URL"
elif ! run tailscale serve --bg --https="$PORT" "unix:$SOCK"; then
    note "Tailscale lets only root serve a Unix socket. Run it yourself, once:"
    note "    sudo tailscale serve --bg --https=$PORT unix:$SOCK"
    note "(It passes HTTPS on port $PORT, from your tailnet only, to the Hub. The setting stays over reboots.)"
    note "Then run this again to check."
    exit 0
fi

say "Checking it answers"
if [ "$DRY" = 1 ]; then
    note "would ask $URL/v1/info"
elif info="$(curl -fsS --max-time 15 "$URL/v1/info" 2>&1)"; then
    note "$info"
else
    note "no answer yet ($info)."
    note "From another device: curl $URL/v1/info  (403 means a login other than the Hub's owner)"
fi

say "Done"
note "The Hub: $URL"
note "On each Nightdrive computer:  nightdrive hub join $URL"
note "To remove it:                 $SRC/install-server.sh --uninstall"
