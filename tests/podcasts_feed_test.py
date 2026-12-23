"""A podcast's feed as the devices show it (hub/podcasts/feed.py): made-up feeds, good, sloppy and hostile.

    python3 tests/podcasts_feed_test.py
"""
import json
import unittest

import helpers
from hub.podcasts import feed

URL = "https://feeds.example.com/engines.xml"
HEAD = ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" '
        'xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>')


def rss(items="", channel="<title>Small Engines</title>", head=HEAD):
    return ("%s%s%s</channel></rss>" % (head, channel, items)).encode()


def item(n, more="", date="Wed, 23 Dec 2026 06:00:00 +0200"):
    return ('<item><title>Episode %d</title><guid>e%d</guid><pubDate>%s</pubDate><enclosure url="https://cdn.example.com/'
            '%d.mp3" type="audio/mpeg" length="1000"/>%s</item>' % (n, n, date, n, more))


class FeedTest(unittest.TestCase):
    def one(self, xml):
        eps = feed.parse(rss(xml), URL)["episodes"]
        self.assertEqual(len(eps), 1)
        return eps[0]

    def test_a_feed(self):
        d = feed.parse(rss(
            '<item><title>Why zips bite</title><guid isPermaLink="false">z1</guid><link>https://example.com/zips</link>'
            '<description><![CDATA[<p>A row of <b>tiny</b> hooks &amp; a wedge.</p><p>Second.</p><script>no()</script>]]>'
            '</description><pubDate>Wed, 23 Dec 2026 06:00:00 +0200</pubDate><itunes:duration>1:02:03</itunes:duration>'
            '<itunes:image href="/zips.jpg"/><enclosure url="https://cdn.example.com/z.mp3?t=1" type="audio/mpeg" '
            'length="123"/></item>',
            '<title>Small Engines</title><itunes:author>Ulla &amp; Otso</itunes:author><link>https://example.com/</link>'
            '<description>How things work.</description><image><url>https://example.com/old.png</url><title>Not this'
            '</title></image><itunes:image href="https://example.com/cover.jpg"/>'), URL)
        self.assertEqual((d["title"], d["author"], d["about"], d["image"], d["link"], d["feed"], d["id"]),
                         ("Small Engines", "Ulla & Otso", "How things work.", "https://example.com/cover.jpg",
                          "https://example.com/", URL, feed.feed_id(URL)))
        self.assertEqual(d["episodes"], [{
            "id": feed.short_hash("z1"), "title": "Why zips bite", "about": "A row of tiny hooks & a wedge.\nSecond.",
            "published": 1797998400, "secs": 3723, "url": "https://cdn.example.com/z.mp3?t=1", "type": "audio/mpeg",
            "size": 123, "image": "https://feeds.example.com/zips.jpg", "link": "https://example.com/zips"}])
        self.assertEqual(json.loads(feed.dump(d)), d)

    def test_the_old_image_when_there_is_no_other(self):
        d = feed.parse(rss("", "<title>T</title><image><title>x</title><url>https://example.com/old.png</url></image>"), URL)
        self.assertEqual(d["image"], "https://example.com/old.png")

    def test_only_what_can_be_played(self):
        eps = feed.parse(rss(
            "<item><title>A text post</title><guid>t</guid></item>"
            '<item><title>A PDF</title><enclosure url="https://x.example/a.pdf" type="application/pdf"/></item>'
            '<item><title>No type</title><enclosure url="https://x.example/a.MP3?x=1" type=""/></item>'
            '<item><title>Not the web</title><enclosure url="file:///etc/passwd" type="audio/mpeg"/></item>'
            '<item><title>Script</title><enclosure url="javascript:alert(1)" type="audio/mpeg"/></item>'), URL)["episodes"]
        self.assertEqual([e["title"] for e in eps], ["No type"])

    def test_the_newest_first_once_each_and_no_more_than_kept(self):
        many = "".join(item(n, date="%02d Dec 20%02d 06:00:00 GMT" % (n % 28 + 1, n // 28)) for n in range(1500))
        eps = feed.parse(rss(many + item(1499, date="28 Dec 2090 06:00:00 GMT")), URL)["episodes"]
        self.assertEqual(len(eps), feed.EPISODES)
        self.assertEqual([e["title"] for e in eps[:3]], ["Episode 1499", "Episode 1498", "Episode 1497"])
        self.assertEqual(len({e["id"] for e in eps}), len(eps))

    def test_an_episode_without_a_guid_keeps_its_id_when_its_address_gets_a_new_token(self):
        a, b = (self.one('<item><title>x</title><enclosure url="https://c.example/a.mp3?t=%d" type="audio/mpeg"/></item>'
                         % t) for t in (1, 2))
        self.assertEqual(a["id"], b["id"])

    def test_without_guids_addresses_that_differ_only_after_the_question_mark(self):
        eps = feed.parse(rss("".join('<item><title>%d</title><enclosure url="https://h.example/dl.php?id=%d" '
                                     'type="audio/mpeg"/></item>' % (n, n) for n in range(5))), URL)["episodes"]
        self.assertEqual(len({e["id"] for e in eps}), 5)
        self.assertNotIn("bare", eps[0])

    def test_an_address_that_is_none_costs_only_its_own_item(self):
        bad = '<item><guid>b</guid><enclosure url="http://[bad/x.mp3" type="audio/mpeg"/><itunes:image href="http://[bad"/></item>'
        d = feed.parse(rss(bad + item(1), '<title>T</title><itunes:image href="http://[bad/"/><link>http://[x</link>'), URL)
        self.assertEqual(([e["title"] for e in d["episodes"]], d["image"], d["link"]), (["Episode 1"], "", ""))

    def test_a_hostile_feed_is_refused_before_it_takes_the_memory(self):
        for data in (rss("", "<title>" + "&" * 100000 + "</title>"), b"<rss>" + b"<a>" * 100000,
                     rss("", "<title>&" + "x" * feed.MENDED + "</title>")):
            with self.assertRaises(feed.NotAFeed):
                feed.parse(data, URL)

    def test_sloppy_xml(self):
        for title, want in (("AT&T &nbsp;radio", "AT&T radio"), ("Caf&eacute; &mdash; one", "Café — one"),
                            ("&lt;b&gt;Bold&lt;/b&gt;", "Bold")):
            self.assertEqual(feed.parse(rss(item(1), "<title>%s</title>" % title), URL)["title"], want)
        latin = rss(item(1), "<title>Kärpät &nbsp;ä</title>").decode().replace("UTF-8", "ISO-8859-1").encode("latin-1")
        self.assertEqual(feed.parse(latin, URL)["title"], "Kärpät ä")

    def test_not_a_feed(self):
        for data in (b"", b"hello", b"<html><body>Sign in</body></html>", b"<!DOCTYPE html><html><br></html>",
                     b"<feed xmlns='http://www.w3.org/2005/Atom'/>", rss()[:80], rss("", ""), b"\x00\x01\x02",
                     b'<?xml version="1.0" encoding="no-such"?><rss/>'):
            with self.assertRaises(feed.NotAFeed, msg=data[:40]):
                feed.parse(data, URL)

    def test_entities_of_its_own_are_refused(self):
        bomb = ('<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY a "ha"><!ENTITY b "&a;&a;">]><rss><channel><title>&b;'
                '</title></channel></rss>')
        out = '<!DOCTYPE rss [<!ENTITY f SYSTEM "file:///etc/passwd">]><rss><channel><title>&f;</title></channel></rss>'
        for data in (bomb.encode(), out.encode(), bomb.encode("utf-16")):
            with self.assertRaisesRegex(feed.NotAFeed, "entities"):
                feed.parse(data, URL)

    def test_long_texts_are_cut(self):
        e = self.one(item(1, "<description>%s</description>" % ("word " * 200000)))
        self.assertLessEqual(len(e["about"]), feed.ABOUT)
        self.assertTrue(e["about"].endswith("word…"))

    def test_dates_and_lengths(self):
        self.assertEqual([feed.when(s) for s in ("2026-12-23T04:00:00Z", "Wed, 23 Dec 2026 04:00:00", "soon", "", None,
                                                 "Wed, 23 Dec 99999999999 04:00:00 GMT")],
                         [1797998400, 1797998400, 0, 0, 0, 0])
        self.assertEqual([feed.seconds(s) for s in ("3723", "62:03", "1:02:03", "90.5", "an hour", "", "1:2:3:4")],
                         [3723, 3723, 3723, 90, 0, 0, 0])

    def test_the_shared_ids(self):
        for c in helpers.load_case("podcasts_merge.json")["ids"]:
            self.assertEqual(feed.feed_url(c["given"]), c["address"], c)
            self.assertEqual(feed.feed_id(c["address"]) if c["address"] else "", c["id"], c)

    def test_tokens_alone_are_no_news(self):
        a, b, c = (feed.parse(rss('<item><guid>1</guid><title>%s</title><enclosure url="https://c.example/a.mp3?t=%s" '
                                  'type="audio/mpeg"/></item>' % x), URL) for x in (("A", 1), ("A", 2), ("B", 2)))
        self.assertNotEqual(a, b)
        self.assertEqual(feed.without_queries(a), feed.without_queries(b))
        self.assertNotEqual(feed.without_queries(b), feed.without_queries(c))


if __name__ == "__main__":
    unittest.main()
