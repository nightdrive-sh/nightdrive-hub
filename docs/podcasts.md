# Podcasts

The collection `podcasts` (protocol.md): a person's subscriptions, their episodes, Up Next and how far each episode is,
the same on every device. The Hub does one thing for it that it does for no other app: a service beside it fetches the
feeds, so new episodes come with every device off. The rest is as for any app: every device keeps a full copy, and the
devices settle conflicts, by the rule below.

## The files

JSON objects in UTF-8. A podcast's id is 16 hex digits: the start of the SHA-256 of its feed's address without the
scheme, the address cleaned first (`feed_url` in `hub/podcasts/feed.py`; the cases have examples). An episode's own id is
made the same way from its `guid`; without one, from its file's address without the `?` part, or whole where the feed has
several that differ only there. Everywhere else an episode is
`<podcast>/<episode>`. `v` is 1. A client keeps the fields it doesn't know.

| Path | Fields | Written by |
| --- | --- | --- |
| `subs/<podcast>.json` | `id`, `feed`, `title`, `author`, `image`, `added` (s): a subscription. Deleted: unsubscribed | devices |
| `feeds/<podcast>.json` | `id`, `feed`, `title`, `author`, `about`, `image`, `link`, `episodes`: the 300 newest, the newest first, each `id` (its own part), `title`, `about` (plain text, at most 1000 characters), `published` (s, 0 unknown), `secs` (0 unknown), `url`, `type`, `size`, `image`, `link` | the service |
| `places/<podcast>/<episode>.json` | `id`, `place` (s), `played`, `secs` (its real length, once a player knew it), `at`, `by` | devices |
| `queue.json` | `items` (Up Next, the next one first), `at`, `by` | devices |
| `now.json` | `episode` (what plays, or played last; null: nothing), `at`, `by` | devices |
| `fetcher.json` | `by` (`hub`), `at` (s, once a day), `errors`: `{<podcast>: {"why", "since"}}` | the service |

- `at` is the change's time in milliseconds (in `fetcher.json`, seconds) and `by` the device's name. A device makes its `at` later than the one in the
  file it changes, so that one with its clock behind still counts as later.
- An episode in `queue.json` and `now.json` carries what is needed to show and play it: `id`, `podcast` (its name),
  `title`, `url`, `type`, `secs`, `published`, `image`. It may be of a podcast not subscribed to.
- A device that subscribes may write `feeds/<podcast>.json` itself, before the subscription, to show the episodes at once:
  the same feed gives the same bytes. Unsubscribing deletes both. `places/` stays.
- A device writes a place when it pauses, and about every half minute while it plays: each write is a version kept
  90 days.
- Without `fetcher.json` by `hub` at most 3 days old, no Hub fetches (one from before this, or one that can't), and a
  device may do it.

## Changed on two devices

- `places/`, `now.json`, `fetcher.json`: the one with the later `at`, whole. The same `at`: heard before not heard, then
  the further place, then the Hub's.
- `queue.json`: the order of the later `at`. An episode the other side added since the agreed version goes in after the
  one it came after there (first, if none); one that either side took away since then goes. Without an agreed version
  nothing counts as taken away.
- `subs/`: the Hub's, with the earlier `added`. `feeds/`: the Hub's.
- A side that isn't such a file loses. This device's is then kept aside.

`tests/cases/podcasts_merge.json` holds the ids and this rule as cases every client runs (`tools/make_podcasts_cases.py`).

## The service

`python3 -m hub podcasts`, `nightdrive-hub-podcasts.service` (`install-server.sh` sets it up with the Hub). It follows the
collection with one waiting changes request, fetches a new subscription's feed at once and each about every hour, and
writes a feed's file only when it says something new. A feed that fails is tried again less and less often, once a day at
least. It downloads no episodes or pictures.

It reads files anyone on the internet wrote, so it is kept apart from the Hub:

- a process of its own, with the internet but without the data folder, its copies, your home folder and your session's
  D-Bus, which its unit hides (where a user's service can have a file system of its own);
- it reaches the Hub by a socket of its own (`hub serve --podcasts-socket`), which lets in only the Hub user's processes and
  serves only this collection's changes and files;
- only public addresses are fetched, checked on the connection itself, redirects too: nothing on that machine (by its own public
  address either), its local network or the tailnet. A feed is at most 32 MB, comes within 45 s, and may declare no XML entities.
