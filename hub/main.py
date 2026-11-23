"""The Hub's command: `python3 -m hub serve --data DIR (--port N | --socket PATH) [--owner LOGIN]`.

--port serves 127.0.0.1 only, for development and tests; the real Hub serves a Unix socket behind tailscale serve
(access.py). Port 0 takes a free port, and the line printed on start says which, for tests and scripts to read.
"""
import argparse
import os
import signal
import sys

from . import access, http, store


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
    args = p.parse_args(argv)
    if args.command is None:
        p.print_help()
        sys.exit(2)
    if args.owner and args.port is not None:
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
        server = http.make_server(st, access.Tailnet(access.Owner(args.owner)), sock=sock)
        where = sock + " (for tailscale serve)"
    # systemd stops a service with SIGTERM: leave serve_forever the same way as Ctrl-C does
    signal.signal(signal.SIGTERM, _stop)
    print("hub: serving %s on %s, server %s" % (os.path.abspath(args.data), where, st.server_id), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def main(argv=None):
    args = parse(sys.argv[1:] if argv is None else argv)
    return serve(args)
