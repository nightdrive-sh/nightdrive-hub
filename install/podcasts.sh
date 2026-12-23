# shellcheck shell=bash
# install-server.sh's part for the podcasts' service (docs/podcasts.md), sourced by it: its settings (APP, PY, DATA,
# BACKUP, OFFSITE…, UNITS, SANDBOX), run() and note() are used here.
#
# A service of its own beside the Hub, as it needs the internet and reads feeds anyone wrote: it reaches the Hub by a
# socket that serves the collection `podcasts` alone, and its sandbox hides the Hub's data and the copy from it. It
# waits, at next to no cost, until a device subscribes to a podcast.

PODCASTS_UNIT=nightdrive-hub-podcasts.service
PODCASTS_SOCK=nightdrive-hub/podcasts.sock      # under the user's runtime folder (%t in a unit)

# Whether a service can start with these properties, running the Hub's own Python: it may be in the home folder
podcasts_try() {
    systemd-run --user --quiet --wait --collect -p NoNewPrivileges=yes -p PrivateUsers=yes "$@" "$PY" -c 'import ssl' \
        >/dev/null 2>&1
}

podcasts_unit() {
    local hidden="" paths="InaccessiblePaths=\"-$DATA\" \"-$BACKUP\"" binds="BindReadOnlyPaths=\"-$APP\""
    # The copy off this machine: its password and login are in files, and it may be a folder here
    if [ -n "$OFFSITE" ]; then
        paths="$paths \"-${OFFSITE_PASSWORD%/*}\" \"-$OFFSITE_CACHE\""
        case "$OFFSITE" in /*) paths="$paths \"-$OFFSITE\"" ;; esac
    fi
    # Where a user's service can have a mount namespace: the data isn't there for it at all, nor the home folder (ssh
    # keys and the like) but for the Hub's code, nor the user's runtime folder but for the Hub's sockets: through the D-Bus
    # there it could have the user's systemd start anything outside this sandbox. The Hub's unit keeps that folder over
    # its restarts (RuntimeDirectoryPreserve), or this one would be left with the old one
    if podcasts_try -p "$paths"; then hidden="
$paths"; fi
    if podcasts_try -p ProtectHome=tmpfs -p "$binds"; then hidden="$hidden
ProtectHome=tmpfs
$binds \"%t/${PODCASTS_SOCK%/*}\""; fi
    printf '%s\n' "[Unit]
Description=Nightdrive Hub: fetches the feeds of the podcasts you subscribe to
After=$UNIT_NAME

[Service]
WorkingDirectory=$APP
ExecStart=$PY -m hub podcasts --socket %t/$PODCASTS_SOCK
UMask=0077
Nice=10
Restart=on-failure
RestartSec=30
MemoryMax=1G
$SANDBOX$hidden
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK

[Install]
WantedBy=default.target"
}

# $1: 1 when the server's code changed, so that a running one starts again with it
podcasts_install() {
    local want file="$UNITS/$PODCASTS_UNIT" changed="$1"
    want="$(podcasts_unit)"
    if [ -f "$file" ] && [ "$(cat "$file")" = "$want" ]; then
        note "up to date"
    elif [ "$DRY" = 1 ]; then
        note "would write $file"
        changed=1
    else
        changed=1
        unfinished
        printf '%s\n' "$want" >"$file"
        note "wrote $file"
        run systemctl --user daemon-reload
    fi
    run systemctl --user enable "$PODCASTS_UNIT"
    if [ "$changed" = 1 ] || ! systemctl --user is-active --quiet "$PODCASTS_UNIT"; then
        run systemctl --user restart "$PODCASTS_UNIT"
    fi
    finished
    note "what it does: journalctl --user -u $PODCASTS_UNIT"
}

podcasts_uninstall() {
    if [ -f "$UNITS/$PODCASTS_UNIT" ]; then
        run systemctl --user disable --now "$PODCASTS_UNIT" || true
        run rm -f "$UNITS/$PODCASTS_UNIT"
    fi
}
