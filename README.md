# Nightdrive Hub

A small server that carries apps' files (Tasks first, then Notes, Recorder and Inbox) between one person's devices,
without a paid cloud. Every device keeps a full copy; the Hub tells each what changed and keeps every version, so
losing the Hub loses nothing. Conflicts are settled on the devices, by each app's rule. It runs on any Linux machine
with Python 3.9 or newer and nothing else, Nightdrive or not.

- [docs/protocol.md](docs/protocol.md): the requests, the rules for names and conflicts, who gets in. With
  `tests/cases/`, it is the contract every client follows.
- [docs/podcasts.md](docs/podcasts.md): the podcasts' collection, whose feeds a service beside the Hub fetches.
- The client (`nightdrive hub join | sync | status`) is in Nightdrive's dotfiles.

## Install it

On the machine that will be the Hub, as its own user (not root), from a checkout:

```sh
./install-server.sh            # --dry-run shows what it would do; run it again any time, it does only what's missing
./install-server.sh --uninstall   # all but the data folder
```

It makes `~/nightdrive-hub` (700), a systemd user service on a Unix socket, a nightly timer (below) and
`tailscale serve` on HTTPS port 8470 (`--port`; 443 is often a web server's already), then prints the address for
`nightdrive hub join`. Two things need
sudo once, and it prints them when they're missing: `loginctl enable-linger` (the Hub runs while you're logged out) and
`tailscale serve` (Tailscale lets only root serve a Unix socket). It stops rather than take a port something else uses.
Run again (to update the code), it keeps the installed Hub's data folder, nightly copy, owner and port for each option
not given and says what a given one changes (`--no-offsite` ends the copy off the machine); moving the Hub to another data folder needs `--switch-data`, as the
devices see a different Hub there, and another port `--switch-port`. Its checks come before it changes anything.

The podcasts' service (`nightdrive-hub-podcasts`) comes with it: it fetches the feeds of the podcasts subscribed to on
the devices, about once an hour, and does nothing until there is one ([docs/podcasts.md](docs/podcasts.md)).

The Hub and its nightly run are sandboxed (`systemd-analyze --user security nightdrive-hub`): they may write only the data folder,
the socket's folder and the nightly copy, have no network but Unix sockets, and a system call filter (the one for `--offsite` has the
network, and only the call filter: ssh doesn't work in a user namespace). The file system
part needs unprivileged user namespaces, and an older systemd (252, EL9) can't give a user service all of it: the
installer tries each option and says which it leaves out.

## Run it by hand

```sh
python3 -m hub serve --data ~/nightdrive-hub --port 8470     # 127.0.0.1 only: development and tests
python3 -m hub serve --data ~/nightdrive-hub                 # a Unix socket for `tailscale serve`
```

The second is the real one: only the machine's own Tailscale user gets in (`--owner LOGIN` on a tagged machine).
Any user of the computer can reach the first.

A connection quiet for 90 seconds is closed, at most 64 are served at once (one more gets `503`), and the Hub leaves
1 GiB of its disk free (5 % of a smaller one): a write that would take it lower gets `507` and waits on the device.
A failure it doesn't expect answers `500` and leaves one line in the journal, its type only, never a file's name
(protocol.md › Limits).

## Backup, restore, check, prune

Every device has the live files, so a lost Hub is replaced by a new, empty one: the devices fill it again and delete
nothing (the client's `fresh.py`). What only the Hub has is the history, and a backup covers that and the day the
devices are lost too.

```sh
python3 -m hub backup --data DATA DEST [--link]    # DEST brought up to date; safe while the Hub serves
python3 -m hub restore DEST --data NEWDIR          # NEWDIR (new or empty) made the Hub DEST holds, with a new id
python3 -m hub doctor --data DATA [--fix]          # hub.db sound, every version's file there with its hash, files/ right
python3 -m hub prune --data DATA [--days 90] [--dry-run]   # let go of versions replaced more than 90 days ago
```

Each takes `--json` and exits 1 when something is wrong. A backup is `hub.db` (SQLite's own online copy) and the
history files, copied (`--link`: hard links, for the same disk); `files/` is made again on restore. The restored Hub
gets a new id, so devices start fresh with it and an edit made after the backup isn't rolled back to its older copy.
`doctor --fix` and `restore` take the data folder's lock (`hub.lock`), so the Hub must be stopped for `--fix`, and two
Hubs can't serve one folder. Prune keeps live versions and tombstones; it marks the rows pruned and removes the files.

`DEST` is a new or empty folder, or an earlier copy (it has `backup.json`): a copy removes the history files the Hub
has pruned, so it refuses a folder that is someone else's, or one inside the data folder (or holding it). It is made
700 and its files 600. A copy goes on in `DEST` only while `DEST` is an earlier state of the same Hub (every version
in it the Hub's same version, by hash). A new Hub put in place of a lost one, or one restored from an older copy,
numbers its versions differently: the copy that was there is then moved whole into `DEST/_earlier/<date>-<id>`, where
`hub restore` takes it like any other copy, and a new copy is started beside it. Nothing of it is pruned or replaced. A copy's `hub.db` is checked before a restore takes anything from it (SQLite's integrity
check, every row's collection, path, version and hash by the protocol's rules, no triggers or views), and the Hub
checks its own the same way on start: a database from elsewhere can't lead it to write outside its data folder.

A version whose history file is lost (a disk fault, space freed by hand) stops nothing else. On start the Hub takes it
back from `files/` when that still has its content, and otherwise serves the rest: a read of that file answers
`damaged`, which the device skips, and `doctor` names it. Every changes answer lists it, so a device that has the same
content sends it again and mends it; a device with an edit or deletion on an older version makes it over the lost one.
A copy without it restores the rest and lists what is missing.

`install-server.sh` sets up `nightdrive-hub-nightly.timer` (03:30): prune, backup to `~/nightdrive-hub-backup`
(`--backup DIR`), doctor. A run that finds a problem fails, so `systemctl --user --failed` shows it. 

### Off the machine

That copy is on the same machine. `--offsite REPO` has [restic](https://restic.net) take it elsewhere after each
nightly run, encrypted: to a server over SSH, an S3 bucket or another disk. On a machine with Nightdrive,
`nightdrive backup` does the same for the whole computer.

```sh
sudo dnf install restic                                  # EL: from EPEL (sudo dnf install epel-release first)
ssh-keygen -t ed25519 -N "" -f ~/.ssh/hub-backup         # a key without a passphrase: nobody is there at night
nano ~/.ssh/config                                       # Host backup-box: HostName, User, Port, IdentityFile, IdentitiesOnly yes
ssh-copy-id -i ~/.ssh/hub-backup.pub backup-box          # with -s for a Hetzner Storage Box
./install-server.sh --offsite sftp:backup-box:/home/hub
systemctl --user start nightdrive-hub-nightly            # the first one now
systemctl --user status nightdrive-hub-offsite
```

It makes the repository and its password, in `~/.config/nightdrive-hub/offsite-password` (600): **save that in your
password manager**, as nothing in the backup can be read without it. For a repository made before, write its password
there first. It keeps 7 daily, 8 weekly, 24 monthly and 10 yearly snapshots, prunes weekly and reads 5 % of the data
back monthly. A run that fails shows in `systemctl --user --failed`, and `GET /v1/info` says when the last one went, so
the computers can warn. S3 keys go in `~/.aws/credentials`. A rest server's user and
password aren't taken in the address, where every user of the machine could read them: they go in
`~/.config/nightdrive-hub/offsite-env` (600), and the installer says how.

Back from it, on any machine with restic and the password (and this repo, for the last line):

```sh
restic -r sftp:backup-box:/home/hub restore latest --tag nightdrive-hub --target ~/restored
python3 -m hub restore ~/restored/home/YOU/nightdrive-hub-backup --data ~/nightdrive-hub-new
```

## Try it with curl

```sh
curl -X PUT --data-binary 'one' 'http://127.0.0.1:8470/v1/c/tasks/files/a.ics?base=0'   # version 1
curl -X PUT --data-binary 'two' 'http://127.0.0.1:8470/v1/c/tasks/files/a.ics?base=1'   # version 2
curl -i -X PUT --data-binary 'three' 'http://127.0.0.1:8470/v1/c/tasks/files/a.ics?base=1'   # 409, with "two"
curl 'http://127.0.0.1:8470/v1/c/tasks/changes?since=0'
curl 'http://127.0.0.1:8470/v1/c/tasks/changes?since=2&wait=30'   # answers when the next change comes, or in 30 s
curl -H 'Range: bytes=1-' 'http://127.0.0.1:8470/v1/c/tasks/files/a.ics'   # 206, "wo": the rest from byte 1
```

A big file goes in pieces (protocol.md › Big files): `POST /v1/c/<c>/uploads/<path>` with `Hub-Hash` and `Hub-Size`,
`PUT /v1/uploads/<id>?offset=K` for each piece of at most 8 MiB, then `POST /v1/uploads/<id>/commit?base=N`.

## Tests

```sh
python3 -m unittest discover -s tests -p '*_test.py'
.github/ci/check.py --secrets     # what CI runs: each test file with python3 -I and a throwaway home, shellcheck, gitleaks
```

One test file per module. `tests/cases/*.json` are the protocol's shared cases, which the iOS client runs too; they
are written by `tools/make_cases.py` (and `make_big_cases.py`, `make_tasks_cases.py`, `make_inbox_cases.py`), so
change those and run them rather than editing the JSON.

## License

[MIT](LICENSE).
