"""The Hub's command:

    python3 -m hub serve --data DIR (--port N | --socket PATH) [--owner LOGIN] [--podcasts-socket PATH]
    python3 -m hub podcasts [--socket PATH]                 fetch the subscribed podcasts' feeds (podcasts/fetcher.py)
    python3 -m hub backup --data DIR DEST [--link] [--json]     a copy to keep (backup.py)
    python3 -m hub restore COPY --data NEWDIR [--json]      the Hub again from a copy, with a new id
    python3 -m hub doctor --data DIR [--fix] [--json]       is the data whole? (doctor.py)
    python3 -m hub prune --data DIR [--days 90] [--dry-run] [--json]    let go of old versions (prune.py)
    python3 -m hub offsite setup|run ...                    the copy taken elsewhere with restic (offsite.py)

--port serves 127.0.0.1 only, for development and tests; the real Hub serves a Unix socket behind tailscale serve
(access.py). Port 0 takes a free port, and the line printed on start says which, for tests and scripts to read.
"""
import argparse
import json
import os
import signal
import sys
import threading

from . import access, backup, doctor, http, offsite, prune, store
from .podcasts import client as podcasts_client, fetcher


def parse(argv):
    p = argparse.ArgumentParser(prog="hub", description="Nightdrive Hub: carries apps' files between devices.")
    sub = p.add_subparsers(dest="command")
    s = sub.add_parser("serve", help="serve a data folder")
    s.add_argument("--data", required=True, help="the Hub's data folder (made if missing)")
    where = s.add_mutually_exclusive_group()
    where.add_argument("--port", type=int, help="serve 127.0.0.1:PORT (development and tests; 0 = a free port)")
    where.add_argument("--socket", help="serve this Unix socket, for tailscale serve (default: %s)"
                       % access.default_socket())
    s.add_argument("--owner", help="the Tailscale login let in on the socket (default: this machine's user)")
    s.add_argument("--podcasts-socket", help="serve the podcasts' collection to `hub podcasts` on this Unix socket")
    f = sub.add_parser("podcasts", help="fetch the feeds of the podcasts the devices subscribed to (a service)")
    f.add_argument("--socket", default=access.default_socket("podcasts.sock"),
                   help="the Hub's --podcasts-socket (default: %(default)s)")
    f.add_argument("--hub", help="a Hub on http://127.0.0.1:PORT instead, whose feeds may be local too (tests)")
    b = sub.add_parser("backup", help="bring a copy of the data up to date (safe while the Hub serves)")
    b.add_argument("--data", required=True)
    b.add_argument("dest", help="the copy's folder (made if missing)")
    b.add_argument("--link", action="store_true", help="hard links in place of copies (the same disk)")
    r = sub.add_parser("restore", help="make a new, empty data folder the Hub a copy holds, with a new id")
    r.add_argument("copy", help="a folder `hub backup` made")
    r.add_argument("--data", required=True, help="the new data folder (missing or empty)")
    d = sub.add_parser("doctor", help="check that the data is whole")
    d.add_argument("--data", required=True)
    d.add_argument("--fix", action="store_true", help="put right what can be (the Hub stopped)")
    pr = sub.add_parser("prune", help="let go of versions replaced more than --days ago")
    pr.add_argument("--data", required=True)
    pr.add_argument("--days", type=int, default=prune.DAYS)
    pr.add_argument("--dry-run", action="store_true", help="only say how much would go")
    o = sub.add_parser("offsite", help="take a copy elsewhere with restic (install-server.sh --offsite)")
    osub = o.add_subparsers(dest="action", required=True)
    oset = osub.add_parser("setup", help="open the repository, or make it")
    orun = osub.add_parser("run", help="a snapshot of the copy")
    orun.add_argument("copy", help="the folder `hub backup` keeps")
    for x in (oset, orun):
        x.add_argument("--repo", required=True, help="restic's repository (sftp:HOST:/folder, s3:..., a folder)")
        x.add_argument("--password-file", required=True, help="made by setup when missing")
        x.add_argument("--cache", help="restic's cache folder")
    for x in (b, r, d, pr, oset, orun):
        x.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    if args.command is None:
        p.print_help()
        sys.exit(2)
    if getattr(args, "owner", None) and args.port is not None:
        p.error("--owner is for the socket; --port lets in only this computer")
    return args


def _stop(signum, frame):
    raise KeyboardInterrupt


def serve(args):
    st = store.Store(args.data)
    if args.port is not None:
        guard = access.Local(args.port)
        server = http.make_server(st, guard, port=args.port)
        guard.port = server.server_address[1]       # port 0 took a free one
        where = "http://127.0.0.1:%d" % guard.port
    else:
        sock = args.socket or access.default_socket()
        access.make_socket_dir(sock)
        guard = access.Tailnet(access.Owner(args.owner), access.tailscaled_uid(sock))
        server = http.make_server(st, guard, sock=sock)
        where = sock + " (for tailscale serve)"
    beside = None
    if args.podcasts_socket:
        access.make_socket_dir(args.podcasts_socket)
        beside = http.make_server(st, access.OwnUser(podcasts_client.NAME), sock=args.podcasts_socket)
        threading.Thread(target=beside.serve_forever, daemon=True).start()
    # systemd stops a service with SIGTERM, a terminal with Ctrl-C: both end serve_forever between two connections
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda signum, frame: server.request_stop())
    print("hub: serving %s on %s, server %s" % (os.path.abspath(args.data), where, st.server_id), flush=True)
    try:
        server.serve_forever()
    finally:
        if beside:
            beside.shutdown()
            beside.server_close()
        server.server_close()
    return 0


def _size(n):
    for unit in ("bytes", "kB", "MB", "GB"):
        if n < 1000 or unit == "GB":
            return ("%d %s" if unit == "bytes" else "%.1f %s") % (n, unit)
        n /= 1000.0


def run_backup(a):
    r = backup.backup(a.data, a.dest, a.link)
    if not a.json:
        if r["set_aside"]:
            print("%s held another Hub's copy, or another past of this one (%s): it is kept whole in %s, and a new "
                  "copy was started." % (a.dest, r["why"], os.path.join(a.dest, r["set_aside"])))
        print("Copy of %s in %s: %d files, %d versions (%d new, %d pruned since)."
              % (r["server"], a.dest, r["files"], r["versions"], r["added"], r["removed"]))
        for m in r["missing"]:
            print("  missing on the Hub: %s (hub doctor)" % m)
    return r, 1 if r["missing"] else 0


def run_restore(a):
    r = backup.restore(a.copy, a.data)
    if not a.json:
        print("The Hub is back in %s: %d files, as of version %d of %s. Its id is new (%s), so each device starts "
              "fresh: it adds and merges, and deletes nothing." % (a.data, r["files"], r["newest"],
                                                                   r["restored_from"], r["server"]))
        for m in r["missing"]:
            print("  missing in the copy: %s (hub doctor)" % m)
    return r, 1 if r["missing"] else 0


def run_doctor(a):
    found = doctor.check(a.data)
    aside = doctor.fix(a.data, found) if a.fix and found else None
    after = doctor.check(a.data) if a.fix and found else found
    r = {"problems": after, "fixed": len(found) - len(after) if a.fix else 0, "moved_to": aside}
    if not a.json:
        for p in found:
            print("%-8s %s/%s: %s" % (p["kind"], p["collection"] or "-", p["path"], p["detail"]))
        if a.fix and found:
            print("Fixed %d; %d left.%s" % (r["fixed"], len(after),
                                           " Files moved aside: %s" % aside if aside else ""))
        if not after:
            print("All is well." if not found else "All is well now.")
        elif any(p["kind"] == "damaged" for p in after):
            print("Damaged content can't be put right here: the devices have it. Restore a backup or start a new "
                  "Hub, and they send it again.")
    return r, 1 if after else 0


def run_prune(a):
    r = prune.prune(a.data, a.days, a.dry_run)
    if not a.json:
        print("%s %d versions replaced more than %d days ago (%s)."
              % ("Would let go of" if a.dry_run else "Let go of", r["versions"], a.days, _size(r["bytes"])))
    return r, 0


def run_offsite(a):
    if a.action == "run":
        signal.signal(signal.SIGTERM, _stop)        # so that a run systemd ends says so in its state
        try:
            r = offsite.run(a.copy, a.repo, a.password_file, a.cache)
        except KeyboardInterrupt:
            raise RuntimeError("stopped before it had finished")
        if not a.json:
            print("Snapshot %s of %s in %s: %s files, %s new." % ((r["snapshot"] or "?")[:8], a.copy, a.repo,
                                                                 r["files"], _size(r["added"] or 0)))
        return r, 0
    r = offsite.setup(a.repo, a.password_file, a.cache)
    if not a.json:
        print("%s %s." % ("Made the repository" if r["created"] else "Opened the repository", a.repo))
        # Its place, not the password itself: an install's output ends up in logs
        if r["created"]:
            print("Its password is in %s. SAVE IT in your password manager now:\n"
                  "without it nothing in the backup can be read, and this machine may be the one you lose." %
                  a.password_file)
    return r, 0


def main(argv=None):
    args = parse(sys.argv[1:] if argv is None else argv)
    if args.command == "serve":
        try:
            return serve(args)
        except (store.Busy, ValueError, OSError) as e:      # rows.BadRow and store.Outside are ValueErrors
            print("hub serve: %s" % e, file=sys.stderr)
            return 1
    if args.command == "podcasts":
        return fetcher.run(args.hub or args.socket, local=bool(args.hub))
    os.umask(0o077)     # copies and restored Hubs hold every version of every file: the user's alone
    fn = {"backup": run_backup, "restore": run_restore, "doctor": run_doctor, "prune": run_prune,
          "offsite": run_offsite}[args.command]
    try:
        result, code = fn(args)
    except (OSError, ValueError, RuntimeError, store.Busy) as e:
        if args.json:
            print(json.dumps({"error": str(e)}))
        else:
            print("hub %s: %s" % (args.command, e), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=1))
    return code
