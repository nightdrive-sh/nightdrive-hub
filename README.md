# Nightdrive Hub

A small server that carries apps' files (Tasks first, then Notes, Recorder and Inbox) between one person's devices,
without a paid cloud. Every device keeps a full copy; the Hub tells each what changed and keeps every version, so
losing the Hub loses nothing. Conflicts are settled on the devices, by each app's rule. It runs on any Linux machine
with Python 3.9 or newer and nothing else, Nightdrive or not.

- [docs/protocol.md](docs/protocol.md): the requests, the rules for names and conflicts, who gets in. With
  `tests/cases/`, it is the contract every client follows.
- The client (`nightdrive hub join | sync | status`) is in Nightdrive's dotfiles.

## Install it

On the machine that will be the Hub, as its own user (not root), from a checkout:

```sh
./install-server.sh            # --dry-run shows what it would do; run it again any time, it does only what's missing
./install-server.sh --uninstall   # all but the data folder
```

It makes `~/nightdrive-hub` (700), a systemd user service on a Unix socket and `tailscale serve` on HTTPS port 8470
(`--port`; 443 is often a web server's already), then prints the address for `nightdrive hub join`. Two things need
sudo once, and it prints them when they're missing: `loginctl enable-linger` (the Hub runs while you're logged out) and
`tailscale serve` (Tailscale lets only root serve a Unix socket). It stops rather than take a port something else uses.

## Run it by hand

```sh
python3 -m hub serve --data ~/nightdrive-hub --port 8470     # 127.0.0.1 only: development and tests
python3 -m hub serve --data ~/nightdrive-hub                 # a Unix socket for `tailscale serve`
```

The second is the real one: only the machine's own Tailscale user gets in (`--owner LOGIN` on a tagged machine).
Any user of the computer can reach the first.

## Try it with curl

```sh
curl -X PUT --data-binary 'one' 'http://127.0.0.1:8470/v1/c/tasks/files/a.ics?base=0'   # version 1
curl -X PUT --data-binary 'two' 'http://127.0.0.1:8470/v1/c/tasks/files/a.ics?base=1'   # version 2
curl -i -X PUT --data-binary 'three' 'http://127.0.0.1:8470/v1/c/tasks/files/a.ics?base=1'   # 409, with "two"
curl 'http://127.0.0.1:8470/v1/c/tasks/changes?since=0'
```

## Tests

```sh
python3 -m unittest discover -s tests -p '*_test.py'
```

One test file per module. `tests/cases/*.json` are the protocol's shared cases, which the iOS client runs too; they
are written by `tools/make_cases.py`, so change that and run it rather than editing the JSON.
