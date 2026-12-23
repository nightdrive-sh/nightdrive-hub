# Nightdrive Hub protocol, version 1

The Hub carries an app's files between devices. It is a go-between, not the only copy: every device keeps a full copy
of its own and reads that, and the Hub only tells each device what changed and keeps every version. Conflicts are
settled by the clients, by each app's own rule; the Hub only refuses a write that was made without seeing the latest
version.

This file and the shared cases in `tests/cases/` are the contract: the Python server, the Nightdrive client and the iOS
app follow them, and each runs the cases.

## Terms

- **Collection**: one app's files, e.g. `tasks`. Its name is 1–32 characters of `a-z`, `0-9` and `-`, starting with a
  letter or digit. A collection exists once a file is written to it.
- **Path**: a file's place in its collection, `/`-separated, e.g. `personal/2f1c….ics`. Rules (`tests/cases/names.json`):
  - UTF-8 in Unicode NFC. A path in another form is refused, not converted: iOS and macOS may hand a client
    decomposed names (NFD), and two forms of one name would be two files.
  - Segments are not empty and don't start with `.`, which also rules out `.` and `..` and leaves out hidden files
    (`.DS_Store`).
  - No control characters (U+0000–U+001F, U+007F) and no `\`.
  - At most 255 bytes a segment and 1024 bytes in all.
  - A path can't be a file and a folder at once: writing `a` while `a/b` is a live file, or `a/b` while `a` is, is
    refused (`path_clash`).
  - Known limit: two paths that differ only by case are two files here but one on iOS. The Hub takes both; the apps
    keep from making such names (Notes: Apps' rules).
- **Version**: a number the Hub gives each write and each deletion, one counter for the whole Hub, so it only grows.
  Clients never compare their own clocks. `0` means "no such file".
- **Hash**: the content's SHA-256, lowercase hex.
- **Tombstone**: what a deletion leaves: the path, a version of its own and `deleted: true`. A file missing from the Hub
  never means a client should delete its own copy; only a tombstone does.

## Requests

Everything is under `/v1`. Answers in JSON have `Content-Type: application/json`. Every answer carries
`Hub-Server: <uuid>` (see Info).

A path in a URL is percent-encoded segment by segment, as URLs are (`My%20note.md`).

### Info: `GET /v1/info`

```json
{"name": "Nightdrive Hub", "protocol": 1, "server": "6f0c…-…", "uploads": {"chunk": 8388608}}
```

`uploads` says the Hub takes big files in pieces (Big files), `chunk` being the most it takes in one piece. A Hub
without it takes only whole writes of at most 64 MiB: a client keeps a bigger file until the Hub is updated.

A Hub whose nightly copy goes off its machine (`install-server.sh --offsite`) also has `offsite`: `{"since": …,
"last_ok": …, "last_try": …, "failed": false}`: when it was set up, when the newest copy that went was taken and when
the last try was (`2026-12-23T04:02:11+0200`, or null before the first), and whether that try failed. A client may warn when it is late. The reason stays on the Hub.

`server` is this Hub's id, made when its data folder is first used, and made anew when the Hub is restored from a
backup. A client that finds a different one is talking to a new Hub (the old one was lost, replaced or restored): it
starts over, sending all it has and deleting nothing. So does a client whose Hub has the same id but a newest version
(Collections) older than one the client has seen: the data folder was put back by hand. Starting over, a client tells
which side of a difference is newer from what it agreed on with the Hub before (contents it has seen are older); when
it can't tell, it keeps both.

### Collections: `GET /v1/collections`

```json
{"collections": [{"name": "tasks", "version": 42, "files": 17}]}
```

`version` is the newest version in the collection, `files` the count of live (not deleted) files.

### Changes: `GET /v1/c/<collection>/changes?since=N&limit=M&wait=S`

What changed after version `N` (default 0: everything), oldest first, one entry per path with its state now:

```json
{"changes": [{"path": "a.ics", "version": 7, "hash": "…", "size": 120, "deleted": false},
             {"path": "b.ics", "version": 9, "hash": null, "size": 0, "deleted": true}],
 "cursor": 9, "more": false}
```

The client keeps `cursor` and passes it as `since` next time. When `more` is true there are more, so it asks again
right away. `limit` is 1–5000, default 1000. A collection that doesn't exist answers an empty list with `cursor` equal
to `since`.

With `wait` (0–55 seconds, default 0: answer at once), a request that finds nothing after `since` waits up to `S`
seconds and answers as soon as a write or deletion in the collection commits, or with the empty list when the time is
up. A client keeps one such request open to hear of another device's change within a second, and only asks again when
it answers: a quiet Hub costs it one request a wait, not one every few seconds. Under a minute, so no proxy or phone
network on the way takes the quiet connection for a dead one; the client's own timeout should be a little longer than
`S`.

Because every write is made one at a time, a version is never seen before a smaller one in the same collection: a
client that saw version 9 has seen everything up to 9.

Every answer also has `damaged`: the live files whose content the Hub has found lost (on its start, or by a read or
write of them since; `hub doctor` names them all), whatever `since`, oldest first, at most 5000:

```json
"damaged": [{"path": "c.md", "version": 5, "hash": "…", "size": 80}]
```

A client that has that file with the same hash sends it again (a write with `base` set to that version, or an
upload), which gives the Hub its content back and drops it from the list. One that has another content writes it as
usual; a read of a damaged file answers `500 damaged`. A Hub from before this has no `damaged`.

A version written or deleted on a damaged one has `"replaced_lost": "<its hash>"` in its row. A client whose file is
still that content (the last copy of it, perhaps) keeps it as a conflict, not as an older version the new one replaces:
both kept, or its file brought back over the deletion.

### Read a file: `GET /v1/c/<collection>/files/<path>`

- `200`: the content, `Content-Type: application/octet-stream`, with `Hub-Version` and `Hub-Hash`.
- `410`: the file was deleted. `Hub-Version` is the tombstone's, `Hub-Deleted: 1`, and the body is empty.
- `404`: never existed.

A read may ask for the rest of a file from byte `K` on with `Range: bytes=K-`, to go on with a download that broke
off: `206` with the bytes from `K`, `Content-Range: bytes K-LAST/SIZE`, and `Hub-Version` and `Hub-Hash` of the whole
file, so the client knows the part it has is of the same content; `416` when `K` is past the end. A Hub may answer
`200` with the whole file instead (one from before Big files does): the client starts over.

### Write a file: `PUT /v1/c/<collection>/files/<path>?base=N`

The body is the whole new content (`Content-Length` required, at most 64 MiB). `base` is the version the client last
saw of this path: `0` for a new file, a tombstone's version to bring a deleted file back. It is required: there is no
blind overwrite. A client may send `Hub-Hash` (the body's hash) and the Hub refuses a body that doesn't match it.

- `200` `{"version": 12, "hash": "…", "size": 120, "changed": true}`: written.
- `200` with `"changed": false` and the current version: the content is already the Hub's live content, whatever
  `base` was. So sending the same thing twice is harmless (a retry after an answer that got lost), and two devices that
  hold the same file don't conflict.
- `409`: `base` isn't the current version: someone else wrote or deleted it first. The answer is the current state
  exactly as a read gives it (content, `Hub-Version`, `Hub-Hash`, or `Hub-Deleted: 1` and an empty body;
  `Hub-Version: 0` and an empty body when the Hub has no such file, e.g. a new Hub), so the client can merge without
  asking again, and then writes the result with `base` set to that version. When the current version is a damaged
  one (its content lost), the answer is its headers alone with `Hub-Damaged: 1` and an empty body: there is nothing
  to merge with, so the client writes its own content with `base` set to that version.

### Delete a file: `DELETE /v1/c/<collection>/files/<path>?base=N`

Leaves a tombstone. `base` works as for a write, so a deletion never wins over an edit it hadn't seen.

- `200` `{"version": 13, "changed": true}`: deleted. `changed: false`: it was already deleted.
- `409`: as for a write (`Hub-Damaged: 1` and no content when the current version is damaged: the client deletes
  again on that version).
- `404`: there is no such file.

The Hub forgets nothing: the old content stays in its history.

### Big files: uploads

A recording is hundreds of megabytes: one request for it may take minutes, and a laptop closing its lid or a phone
losing its network would start it over each time. A file is sent in pieces instead, and an upload that broke off goes
on from the last piece the Hub has. A client uses this for any file bigger than it likes to send at once (Nightdrive:
16 MiB) when the Hub's Info has `uploads`, and always for one over 64 MiB.

1. **Start**: `POST /v1/c/<collection>/uploads/<path>` with `Hub-Hash` (the whole file's) and `Hub-Size` (its bytes),
   no body. `200` `{"upload": "<id>", "received": R, "size": S, "chunk": C}`. An unfinished upload of the same
   collection, path, hash and size is the one answered, with the bytes it already has (`received`), so a client
   goes on from there without having kept the id. What arrived of a piece that broke off counts too. When the Hub already holds content with that hash (a recording renamed:
   a write of a new path and a deletion of the old), the upload starts complete: `received` is the size. Content
   it holds damaged (its hash no longer matches) doesn't count: then the bytes are sent.
2. **Pieces**: `PUT /v1/uploads/<id>?offset=K` with the bytes from `K` (`Content-Length` required, at most `chunk`).
   `200` `{"received": R}`. `K` must be what the Hub has received: otherwise `409` `{"error": "offset", "received":
   R}` and nothing is written, and the client goes on from `R`. Past `Hub-Size`: `400` `bad_request`. Over `chunk`:
   `413` `too_large`, refused before it is read.
3. **State**: `GET /v1/uploads/<id>`: `{"upload", "collection", "path", "hash", "size", "received"}`.
4. **Commit**: `POST /v1/uploads/<id>/commit?base=N` makes the upload a write of its path, with `base` as for a
   write, and answers as a write does (`200` with `version`, `hash`, `size`, `changed`). Its `409` has the current
   state in its headers (`Hub-Version`, `Hub-Hash` or `Hub-Deleted: 1`) and an empty body, as the content may be big
   too: the client reads it when it needs it. The upload stays after a `409`, so the client commits it again with
   another base without sending it again. Not all received, or content whose hash isn't `Hub-Hash`: `400`
   `bad_request`, and an upload whose hash is wrong is dropped.

An upload not committed is gone 7 days after its last piece (or its last start); it is not part of the history and
isn't backed up. `404` `not_found` answers an upload that is unknown, committed or gone: the client starts it again.
`tests/cases/big_files.json` holds these rules and Range reads as shared cases (`tools/make_big_cases.py`); their
steps carry the upload's id from one answer to the next (`"save"`, `{upload}`).

### Errors

Other failures answer `{"error": "<code>", "message": "…"}`:

| Status | `error` | When |
| --- | --- | --- |
| 400 | `bad_name` | the collection or path breaks the rules above |
| 400 | `bad_request` | `Content-Length` not digits, or `Transfer-Encoding`; `base`, `since`, `limit`, `wait`, `offset`, `Hub-Size` or `Hub-Hash` missing or not right, a hash that doesn't match, an upload's piece past its size or a commit before all is received |
| 400 | `path_clash` | the path would be a file and a folder at once |
| 403 | `forbidden` | not the Hub's own user (Access) |
| 404 | `not_found` | no such file, upload or request |
| 405 | `method` | a method the path doesn't take |
| 411 | `length_required` | a write without `Content-Length` |
| 409 | `offset` | an upload's piece that doesn't start where the Hub's received bytes end |
| 413 | `too_large` | a write's body over 64 MiB, an upload's piece over its `chunk`, or its `Hub-Size` over 64 GiB |
| 416 | `range` | a read's `Range` past the end of the file |
| 500 | `damaged` | a read of a file whose content the Hub has lost (a disk fault; `hub doctor` names it): that file's trouble alone, which the client skips while it syncs the rest |
| 500 | `internal` | a failure the Hub didn't expect; its message names nothing, and the client tries again later |
| 503 | `busy` | the Hub serves too many connections (Limits); `Retry-After` says when to try again |
| 507 | `full` | the Hub's disk would be left under its floor, or 32 uploads are unfinished (Limits) |

A `503` `busy` comes before the request is read, so it has no `Hub-Server`; nor has a `403`, which tells nothing
about the Hub to whoever isn't let in.

### Limits

What keeps one stuck client or a full disk from taking the Hub down:

- A body has one `Content-Length` of digits; `Transfer-Encoding` (chunked) is refused (`400`) and the connection
  closed, as is any answer given before a body was read.
- A connection that sends nothing for 90 seconds is closed (a changes request waits at most 55), and a body must come
  at 8 KiB a second on average after its first 90 seconds: a phone that died mid-piece frees its upload, and keeps
  what came, for the next start.
- The Hub serves 64 connections at once; one more is answered `503` `busy` and closed.
- A write or an upload's start or piece that would leave the disk under 1 GiB free (or 5 % of a smaller disk) is
  refused `507` `full`, counting what the unfinished uploads still wait for; so is one more start with 32 uploads
  unfinished, and a write the disk runs out under. The client keeps the file and tries again later.

## Apps' rules

What a client does when the Hub can't settle something is the app's, the same on every client (Nightdrive's
`config/hub/lib/*_rule.py`):

- **tasks**: `<list>/<uid>.ics` (VTODO), `<list>/displayname`, `<list>/<uid>.files/<name>`. A task edited on two
  devices is merged field by field from the version both last agreed on: a field changed on one side takes that
  side's value; changed on both, the newer side's (by LAST-MODIFIED, the Hub's on a tie), and the value that lost goes
  at the end of the task's notes; a deletion never wins over an edit; done is STATUS, COMPLETED and PERCENT-COMPLETE
  together; the place in the list (X-APPLE-SORT-ORDER) and the number (X-NIGHTDRIVE-NUMBER, the Hub's kept) lose
  quietly. Fields a client doesn't know are carried as they are. No agreed version, or not the same task: both are
  kept. `tests/cases/tasks_merge.json` holds the rule as cases every client runs (`tools/make_tasks_cases.py`).
- **notes**: `.md` notes and their pictures (`.png`, `.jpg`, …), in folders of any depth; a note's file is named after
  its title (its first `# heading`; a note without one is titled by its file name).
  - Edited on two devices: both are kept. The losing side becomes a note of its own beside it, `Title (device).md`,
    its heading saying the same (`Plan (laptop).md`, `Plan (iPhone).md`); a number after it when that is taken
    (`Plan (laptop) 2.md`).
  - A rename (or a move to another folder) is a write of the new path and a deletion of the old. A device that edited
    the old path meanwhile looks for the new one among the paths new on the other side: the same bytes as the old
    path's agreed content, or, for a note, the same text after its heading line. When that one is unchanged since the
    move, the edit goes into it (under its new heading) and the old path is deleted, instead of the edit bringing the
    old path back.
  - A new note's name is free only when no name in its folder differs from it just by case (`plan.md` takes `Plan.md`:
    the next is `Plan 2.md`).
- **inbox**: `<id>/message.json` and the message's files beside it (`<id>/<name>`), every device's messages on every
  device; `host` in message.json names the computer it was left on. A message's files never change once it is left
  (an update adds new names), so only message.json is merged, field by field from the version both last agreed on:
  - Its sender's fields (title, body, attachments, actions, task, `updated` and any field a client doesn't know) come
    whole from one side: the one that changed `updated`, or with both, the newer `updated`; so a message's text and its
    files never come from two different updates. With neither updated, a field changed on one side is that side's.
  - `read` and `archived_at` (a time, or null): changed on one side, that side's; on both, the earlier time (read
    anywhere is read, archived anywhere is archived). An update makes a message news again: when the side whose update
    won has `read` null, the merged message is unread.
  - `made` (the number of a task made from it): a number wins over none; two numbers, this side's.
  - Marking read, unread, archived or back in the inbox changes that field alone, never `updated`, and keeps the first
    time (`read` set again keeps the time it has).
  - A message deleted on one device (its sender's undo) goes with its folder everywhere, even when the other side
    marked it meanwhile, or its sender updated it there: in either order the deletion wins over the edit (an update
    elsewhere doesn't bring it back), and files that update added go too, never fetched into the folder deleted here.
    Not a JSON object on either side: both kept, as for any file. `history/` stays on its device.
  - `tests/cases/inbox_merge.json` holds the rule as cases every client runs (`tools/make_inbox_cases.py`).
- **recorder**: `NAME.wav` and its transcript `NAME.txt`, in one folder, no deeper. A recording never changes once
  saved and is big, so it goes in pieces (Big files); a transcript may be made again. A recording being made isn't in
  the folder until it is saved, so it never syncs; nor do its exports (`.mp3`, …), which can be made again.
  - A rename is a write of the new names and a deletion of the old ones.
  - Two different files of one name (a recording made on two devices at the same minute under the same name): the
    Hub's takes the name, this device's recording and its transcript become `NAME (device).wav` and `.txt`. A
    transcript made on both: the Hub's in place, this one's kept aside.
  - Deleted on one device: to the trash on the others, never deleted outright.
- **podcasts**: subscriptions, feeds, places and Up Next, and the feeds fetched on the Hub's machine: a page of its own,
  [podcasts.md](podcasts.md).

## Access

The Hub is for one person's devices.

- **Tailnet** (the real one): the Hub listens on a Unix socket, which only `tailscaled` (root) may use, and
  `tailscale serve` passes HTTPS from the person's Tailscale network to it. `tailscale serve` sets
  `Tailscale-User-Login` itself, so it can be trusted, and only the Hub machine's own Tailscale user gets in (or the
  login given with `--owner`, for a machine that is tagged and has no user). A request without a login is refused.
  In a sandbox with a user namespace of its own (systemd's, for a user service) root shows on the socket as the
  overflow uid (65534) like every other user, so there the Hub takes that uid only when the socket's folder is its
  user's alone (700), and doesn't start otherwise.
- **A service beside the Hub** (podcasts.md): a second Unix socket that lets in only processes of the Hub's own user, by the
  socket's own word, and serves one collection's changes and files. Anything else there is `403`.
- **Local** (development and tests): the Hub listens on `127.0.0.1:PORT` and lets in requests whose `Host` is its own,
  so a web page can't reach it through a rebound name. Any user of that computer can, so it is not for a shared
  machine.

## On the Hub's disk

```
DATA/hub.db                      versions and history (SQLite)
DATA/hub.lock                    held by the running Hub: one Hub per folder (restore, doctor --fix wait for it)
DATA/<collection>/files/<path>   each live file as it is, to read or back up without the Hub
DATA/<collection>/history/<version>-<name>   every version ever written
DATA/.uploads/<id>, <id>.json    unfinished uploads: the bytes received and what they are for; gone after 7 days
```

`.uploads` starts with a dot so that no collection can have its name. An upload of content the Hub already keeps is
a hard link to that version's history file; a committed upload becomes a version the way a whole write does.

A live file and its newest history entry are the same file on disk (a hard link), so the copy costs no space. The
Hub reads from `history/`, which never changes, so a read never gets content from a write that is half done. `files/`
is a view: don't edit it by hand (`hub doctor` finds such edits). Pruning (`hub prune`) removes the history file of a
version replaced long ago and marks its row `pruned`; live versions and tombstones are never pruned.
