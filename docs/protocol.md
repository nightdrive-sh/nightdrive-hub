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
{"name": "Nightdrive Hub", "protocol": 1, "server": "6f0c…-…"}
```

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

### Read a file: `GET /v1/c/<collection>/files/<path>`

- `200`: the content, `Content-Type: application/octet-stream`, with `Hub-Version` and `Hub-Hash`.
- `410`: the file was deleted. `Hub-Version` is the tombstone's, `Hub-Deleted: 1`, and the body is empty.
- `404`: never existed.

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
  asking again, and then writes the result with `base` set to that version.

### Delete a file: `DELETE /v1/c/<collection>/files/<path>?base=N`

Leaves a tombstone. `base` works as for a write, so a deletion never wins over an edit it hadn't seen.

- `200` `{"version": 13, "changed": true}`: deleted. `changed: false`: it was already deleted.
- `409`: as for a write.
- `404`: there is no such file.

The Hub forgets nothing: the old content stays in its history.

### Errors

Other failures answer `{"error": "<code>", "message": "…"}`:

| Status | `error` | When |
| --- | --- | --- |
| 400 | `bad_name` | the collection or path breaks the rules above |
| 400 | `bad_request` | `base`, `since`, `limit` or `wait` missing or not a number, or a hash that doesn't match |
| 400 | `path_clash` | the path would be a file and a folder at once |
| 403 | `forbidden` | not the Hub's own user (Access) |
| 404 | `not_found` | no such file, or no such request |
| 405 | `method` | a method the path doesn't take |
| 411 | `length_required` | a write without `Content-Length` |
| 413 | `too_large` | a body over 64 MiB |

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
    marked it meanwhile. Not a JSON object on either side: both kept, as for any file. `history/` stays on its device.
  - `tests/cases/inbox_merge.json` holds the rule as cases every client runs (`tools/make_inbox_cases.py`).

## Access

The Hub is for one person's devices.

- **Tailnet** (the real one): the Hub listens on a Unix socket, which only `tailscaled` (root) may use, and
  `tailscale serve` passes HTTPS from the person's Tailscale network to it. `tailscale serve` sets
  `Tailscale-User-Login` itself, so it can be trusted, and only the Hub machine's own Tailscale user gets in (or the
  login given with `--owner`, for a machine that is tagged and has no user). A request without a login is refused.
- **Local** (development and tests): the Hub listens on `127.0.0.1:PORT` and lets in requests whose `Host` is its own,
  so a web page can't reach it through a rebound name. Any user of that computer can, so it is not for a shared
  machine.

## On the Hub's disk

```
DATA/hub.db                      versions and history (SQLite)
DATA/hub.lock                    held by the running Hub: one Hub per folder (restore, doctor --fix wait for it)
DATA/<collection>/files/<path>   each live file as it is, to read or back up without the Hub
DATA/<collection>/history/<version>-<name>   every version ever written
```

A live file and its newest history entry are the same file on disk (a hard link), so the copy costs no space. The
Hub reads from `history/`, which never changes, so a read never gets content from a write that is half done. `files/`
is a view: don't edit it by hand (`hub doctor` finds such edits). Pruning (`hub prune`) removes the history file of a
version replaced long ago and marks its row `pruned`; live versions and tombstones are never pruned.
