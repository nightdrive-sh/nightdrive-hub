#!/usr/bin/env bash
# Install Nightdrive Hub on this machine for its own user, and put it on the user's tailnet.
#
#   ./install-server.sh [--port 8470] [--data ~/nightdrive-hub] [--backup ~/nightdrive-hub-backup] [--owner LOGIN]
#                       [--dry-run]
#   ./install-server.sh --uninstall [--dry-run]
#
# Runs from a checkout of this repo, as the user whose Hub it is (never root), and may be run again: it only does
# what isn't done yet. It says what it does, step by step. What needs sudo it prints for the user to run: linger, and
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
# --uninstall removes all but DATA and BACKUP, which it leaves for the user to keep or delete.
set -euo pipefail

PORT=8470                                   # the Hub's usual port; 443 is often a web server's already
DATA="$HOME/nightdrive-hub"
BACKUP="$HOME/nightdrive-hub-backup"       # the nightly copy: the same disk, so a guard against mistakes, not a fault
APP="${XDG_DATA_HOME:-$HOME/.local/share}/nightdrive-hub"
UNIT_NAME=nightdrive-hub.service
UNITS="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT="$UNITS/$UNIT_NAME"
NIGHTLY=nightdrive-hub-nightly
RUNTIME="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
SOCK="$RUNTIME/nightdrive-hub/hub.sock"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OWNER=""
DRY=0
UNINSTALL=0

usage() { sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [ $# -gt 0 ]; do
    case "$1" in
        --port) PORT="$2"; shift ;;
        --data) DATA="$2"; shift ;;
        --backup) BACKUP="$2"; shift ;;
        --owner) OWNER="$2"; shift ;;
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

[ "$(id -u)" != 0 ] || die "run this as the Hub's own user, not root: the Hub is a user's service."
[[ "$PORT" =~ ^[0-9]+$ ]] && [ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || die "--port is a number 1-65535."
case "$DATA" in /*) ;; *) DATA="$PWD/$DATA" ;; esac
case "$BACKUP" in /*) ;; *) BACKUP="$PWD/$BACKUP" ;; esac
# They go in systemd units, which expand % and $ and split at quotes, backslashes and lines
case "$DATA$BACKUP$OWNER" in
    *[[:cntrl:]%\"\\\$]*)
        die "--data, --backup and --owner can't hold %, \$, \", \\ or a control character: they go in systemd units." ;;
esac
[ "$DRY" = 0 ] || note "(dry run: nothing is changed)"

have_tailscale() { command -v tailscale >/dev/null 2>&1; }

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
    if [ -f "$UNITS/$NIGHTLY.timer" ]; then
        run systemctl --user disable --now "$NIGHTLY.timer" || true
        run rm -f "$UNITS/$NIGHTLY.timer" "$UNITS/$NIGHTLY.service"
    fi
    run systemctl --user daemon-reload
    say "Removing the server's code"
    if [ -d "$APP" ]; then run rm -rf "$APP"; else note "no code in $APP"; fi
    say "Taking the Hub off the tailnet"
    if have_tailscale && [ "$(serve_state)" = ours ]; then
        if ! run tailscale serve --https="$PORT" off; then
            note "Tailscale lets only root change a Unix socket's serve. Run it yourself:"
            note "    sudo tailscale serve --https=$PORT off"
        fi
    else
        note "tailscale serve has nothing of the Hub's on port $PORT"
    fi
    say "Left as it is: the data"
    note "$DATA holds the synced files and their history. Every device has its own copy, so"
    note "deleting this loses nothing the devices don't have: rm -rf '$DATA'"
    [ ! -d "$BACKUP" ] || note "$BACKUP is the nightly copy of it: rm -rf '$BACKUP'"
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

say "The data folder, $DATA, for this user alone (700)"
if [ -d "$DATA" ]; then
    note "it is there"
    [ "$(stat -c %a "$DATA")" = 700 ] || run chmod 700 "$DATA"
else
    run mkdir -p -m 700 "$DATA"
fi

say "The server's code, in $APP/hub"
[ -f "$SRC/hub/main.py" ] || die "run this from a checkout of nightdrive-hub ($SRC has no hub/)."
CHANGED=0
if [ -d "$APP/hub" ] && diff -rq -x __pycache__ "$SRC/hub" "$APP/hub" >/dev/null 2>&1; then
    note "up to date"
else
    CHANGED=1
    # Copied beside and swapped in, so a running Hub never sees half of the new code
    run mkdir -p "$APP"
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
ExecStart=$PY -m hub serve --data \"$DATA\" --socket %t/nightdrive-hub/hub.sock$owner_arg
UMask=0077
Restart=on-failure
RestartSec=5
RuntimeDirectory=nightdrive-hub
RuntimeDirectoryMode=0700
ReadWritePaths=\"$DATA\"
$SANDBOX
RestrictAddressFamilies=AF_UNIX

[Install]
WantedBy=default.target"
if [ -f "$UNIT" ] && [ "$(cat "$UNIT")" = "$want_unit" ]; then
    note "up to date"
else
    CHANGED=1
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

say "Each night: prune versions replaced over 90 days ago, copy to $BACKUP, check (doctor)"
# Made here, empty: the sandbox can only let the copy write into a folder that is there
[ -d "$BACKUP" ] || run mkdir -p -m 700 "$BACKUP"
# Prune first, so the copy matches the Hub; doctor last, so a problem fails the run where systemctl shows it
want_nightly_service="[Unit]
Description=Nightdrive Hub: prune, copy and check the data

[Service]
Type=oneshot
WorkingDirectory=$APP
ExecStart=$PY -m hub prune --data \"$DATA\"
ExecStart=$PY -m hub backup --data \"$DATA\" \"$BACKUP\"
ExecStart=$PY -m hub doctor --data \"$DATA\"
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
    printf '%s\n' "$want_nightly_service" >"$UNITS/$NIGHTLY.service"
    printf '%s\n' "$want_nightly_timer" >"$UNITS/$NIGHTLY.timer"
    note "wrote $UNITS/$NIGHTLY.service and .timer"
    run systemctl --user daemon-reload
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
    ours) note "already serving $URL" ;;
    none)
        # serve answers on the tailnet address in place of anything listening there: don't hide a program's port
        if ss -ltnH "sport = :$PORT" 2>/dev/null | grep -q .; then
            die "a program here already listens on port $PORT; tailscale serve would hide it on the tailnet.
   Pick another: --port N"
        fi
        if ! run tailscale serve --bg --https="$PORT" "unix:$SOCK"; then
            note "Tailscale lets only root serve a Unix socket. Run it yourself, once:"
            note "    sudo tailscale serve --bg --https=$PORT unix:$SOCK"
            note "(It passes HTTPS on port $PORT, from your tailnet only, to the Hub. The setting stays over reboots.)"
            note "Then run this again to check."
            exit 0
        fi ;;
    *) die "tailscale serve already uses port $PORT for something else ($state). Pick another: --port N" ;;
esac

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
