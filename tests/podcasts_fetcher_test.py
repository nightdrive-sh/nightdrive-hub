"""The podcasts' service (hub/podcasts/fetcher.py) against a throwaway Hub and made-up feeds on 127.0.0.1: a subscription
fetched, a new episode found on the schedule, what fails told, nothing written without news.

    python3 tests/podcasts_fetcher_test.py
"""
import http.server
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import helpers
from hub import access, http as hub_http
from hub.podcasts import client, feed, fetcher, net
from podcasts_feed_test import item, rss


class Feeds:
    """A web server with feeds: pages {path: bytes, or a number to answer with}; asked: every request's path."""

    def __init__(self):
        self.pages, self.asked, feeds = {}, [], self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                feeds.asked.append(self.path)
                page = feeds.pages.get(self.path.partition("?")[0], 404)
                if isinstance(page, str):
                    self.send_response(302)
                    self.send_header("Location", page)
                    self.end_headers()
                    return
                tag = '"%d"' % (hash(page) & 0xffffff)
                status = page if isinstance(page, int) else 304 if self.headers.get("If-None-Match") == tag else 200
                self.send_response(status)
                self.send_header("ETag", tag)
                body = page if status == 200 else b""
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Case(unittest.TestCase):
    def setUp(self):
        self.hub, self.feeds = helpers.TempHub(), Feeds()
        self.addCleanup(self.hub.close)
        self.addCleanup(self.feeds.close)
        self.now = 1.8e9
        self.service = self.new_service()

    def new_service(self):
        c = client.Client("http://127.0.0.1:%d" % self.hub.port)
        self.addCleanup(c.close)
        return fetcher.Fetcher(c, lambda *a: net.get(*a, local=True), clock=lambda: self.now, wait=0)

    # A device, with plain requests

    def read(self, path):
        status, _, data = self.hub.request("GET", "/v1/c/podcasts/files/" + path)
        return json.loads(data) if status == 200 else None

    def version(self):
        return max([c["version"] for c in self.hub.json("GET", "/v1/collections")[1]["collections"]] or [0])

    def subscribe(self, name, page=None):
        url = "%s/%s.xml" % (self.feeds.url, name)
        if page is not None:
            self.feeds.pages["/%s.xml" % name] = page
        pid = feed.feed_id(url)
        body = json.dumps({"v": 1, "id": pid, "feed": url, "title": name, "added": 1})
        status, _, data = self.hub.request("PUT", "/v1/c/podcasts/files/subs/%s.json?base=0" % pid, body)
        self.assertEqual(status, 200, data)
        return pid

    def delete(self, path):
        base = self.hub.request("GET", "/v1/c/podcasts/files/" + path)[1]["Hub-Version"]
        self.assertEqual(self.hub.request("DELETE", "/v1/c/podcasts/files/%s?base=%s" % (path, base))[0], 200)

    def titles(self, pid):
        return [e["title"] for e in (self.read("feeds/%s.json" % pid) or {"episodes": []})["episodes"]]


class FetcherTest(Case):
    def test_a_subscription_is_fetched_and_a_new_episode_comes_on_the_schedule(self):
        self.service.round()
        pid = self.subscribe("a", rss(item(1)))
        self.service.round()
        self.service.round()
        self.assertEqual(self.titles(pid), ["Episode 1"])
        self.assertEqual(self.read("fetcher.json"), {"v": 1, "by": "hub", "at": int(self.now), "errors": {}})
        self.feeds.pages["/a.xml"] = rss(item(1) + item(2, date="Thu, 24 Dec 2026 06:00:00 GMT"))
        n = len(self.feeds.asked)
        self.now += 1800
        self.service.round()
        self.assertEqual(len(self.feeds.asked), n)      # not yet
        self.now += 3600
        self.service.round()
        self.assertEqual(self.titles(pid), ["Episode 2", "Episode 1"])

    def test_nothing_new_writes_nothing(self):
        pid = self.subscribe("a", rss(item(1)))
        self.service.round()
        v = self.version()
        for _ in range(4):
            self.now += 2 * 3600
            self.service.round()
        self.assertEqual(self.version(), v)
        self.assertGreaterEqual(len(self.feeds.asked), 5)
        # Nor does a service that starts anew, whose first fetch has no ETag
        again = self.new_service()
        again.round()
        self.assertEqual(self.version(), v)
        self.assertEqual(self.titles(pid), ["Episode 1"])

    def test_new_tokens_alone_are_written_once_a_day(self):
        def page(t):
            return rss(item(1).replace("1.mp3", "1.mp3?t=%d" % t))
        pid = self.subscribe("a", page(0))
        self.service.round()
        v = self.read("feeds/%s.json" % pid)["episodes"][0]["url"]
        for t in range(1, 4):
            self.feeds.pages["/a.xml"] = page(t)
            self.now += 2 * 3600
            self.service.round()
        self.assertEqual(self.read("feeds/%s.json" % pid)["episodes"][0]["url"], v)
        self.now += 24 * 3600
        self.service.round()
        self.assertTrue(self.read("feeds/%s.json" % pid)["episodes"][0]["url"].endswith("?t=3"))

    def test_a_feed_that_never_came_says_why_and_is_tried_again_soon(self):
        good, bad = self.subscribe("good", rss(item(1))), self.subscribe("bad", 500)
        self.service.round()
        self.assertEqual(self.titles(good), ["Episode 1"])
        errors = self.read("fetcher.json")["errors"]
        self.assertEqual(errors, {bad: {"why": "its server answers 500", "since": int(self.now)}})
        self.feeds.pages["/bad.xml"] = rss(item(5))
        self.now += 301
        self.service.round()
        self.assertEqual(self.titles(bad), ["Episode 5"])
        self.assertEqual(self.read("fetcher.json")["errors"], {})

    def test_one_that_worked_keeps_its_episodes_and_is_told_after_a_few_failures(self):
        pid = self.subscribe("a", rss(item(1)))
        self.service.round()
        self.feeds.pages["/a.xml"] = b"<html>Down for maintenance</html>"
        for n in range(3):
            self.assertEqual(self.read("fetcher.json")["errors"], {})
            self.now += 9 * 3600
            self.service.round()
        self.assertIn("web page", self.read("fetcher.json")["errors"][pid]["why"])
        self.assertEqual(self.titles(pid), ["Episode 1"])

    def test_unsubscribed_takes_the_feed_away_after_a_while(self):
        pid = self.subscribe("a", rss(item(1)))
        self.service.round()
        self.delete("subs/%s.json" % pid)
        self.service.round()
        self.assertEqual(self.titles(pid), ["Episode 1"])
        self.now += fetcher.GRACE + 1
        self.service.round()
        self.assertIsNone(self.read("feeds/%s.json" % pid))
        n = len(self.feeds.asked)
        self.now += 5 * 3600
        self.service.round()
        self.assertEqual(len(self.feeds.asked), n)

    def test_a_device_that_sends_the_feed_before_its_subscription_loses_nothing(self):
        url = self.feeds.url + "/a.xml"
        doc = feed.parse(rss(item(1)), url)
        path = "feeds/%s.json" % doc["id"]
        self.hub.request("PUT", "/v1/c/podcasts/files/%s?base=0" % path, feed.dump(doc))
        self.service.round()
        v = self.version()
        self.subscribe("a", rss(item(1)))
        self.service.round()
        self.assertEqual(self.read(path), doc)
        self.assertEqual(self.version(), v + 1)     # the subscription alone: the same feed gives the same bytes

    def test_what_is_no_subscription_is_not_fetched(self):
        url = self.feeds.url + "/a.xml"
        self.feeds.pages["/a.xml"] = rss(item(1))
        for pid, body in ((feed.feed_id(url), "not json"), ("0" * 16, json.dumps({"feed": url})),
                          (feed.feed_id("file:///etc/passwd"), json.dumps({"feed": "file:///etc/passwd"})),
                          ("1" * 16, json.dumps({"feed": 5})), ("2" * 16, "[" * 20000)):
            self.hub.request("PUT", "/v1/c/podcasts/files/subs/%s.json?base=0" % pid, body)
        self.hub.request("PUT", "/v1/c/podcasts/files/queue.json?base=0", "{}")
        self.service.round()
        self.assertEqual(self.feeds.asked, [])

    def test_a_service_goes_on_after_the_hub_restarts(self):
        pid = self.subscribe("a", rss(item(1)))
        self.service.round()
        folder = self.hub.dir
        self.hub.stop()
        with self.assertRaises((client.Offline, client.Refused)):      # its connection's thread may still answer 500
            self.service.round()
        self.hub = helpers.TempHub(folder)
        self.addCleanup(self.hub.close)
        self.service.hub = client.Client("http://127.0.0.1:%d" % self.hub.port)
        self.addCleanup(self.service.hub.close)
        self.service.forget()
        self.feeds.pages["/a.xml"] = rss(item(2))
        self.now += 2 * 3600
        self.service.round()
        self.assertEqual(self.titles(pid), ["Episode 2"])


    def test_a_file_the_hub_cant_read_isnt_an_unsubscription(self):
        pid = self.subscribe("a", rss(item(1)))
        self.service.round()
        c = {"path": "subs/%s.json" % pid, "version": 99, "size": 10, "deleted": False}
        get, self.service.hub.get = self.service.hub.get, self.refuse
        self.service.take(c)
        self.now += fetcher.GRACE + 61
        self.service.round()
        self.now += fetcher.GRACE + 61
        self.service.round()
        self.assertEqual(self.titles(pid), ["Episode 1"])
        self.service.hub.get = get
        self.now += 61
        self.service.follow(0)
        self.assertEqual((self.service.unread, list(self.service.subs)), ({}, [pid]))

    def test_offline_for_hours_is_made_up_soon_after(self):
        pids = [self.subscribe(n, rss(item(1))) for n in "ab"]
        self.service.round()
        get = self.service.get

        def offline(*a):
            raise net.Unreachable("no network")
        self.service.get = offline
        for _ in range(16 * 6):
            self.now += 600
            self.service.round()
        self.service.get = get
        n = len(self.feeds.asked)
        self.now += 3600
        self.service.round()
        self.assertEqual(len(self.feeds.asked) - n, 2)
        self.assertEqual((self.read("fetcher.json")["errors"], len(pids)), ({}, 2))

    def test_one_dead_server_among_others_is_told(self):
        self.subscribe("a", rss(item(1)))
        dead = self.subscribe("dead", rss(item(1)))
        self.service.round()
        get = self.service.get

        def one(url, *a):
            if "dead" in url:
                raise net.Unreachable("no answer")
            return get(url, *a)
        self.service.get = one
        for _ in range(60):
            self.now += 600
            self.service.round()
        self.assertEqual(list(self.read("fetcher.json")["errors"]), [dead])

    def test_a_round_longer_than_the_hub_keeps_a_connection(self):
        pid = self.subscribe("a", rss(item(1)))
        get = self.service.get

        def slow(*a):
            self.assertIsNone(self.service.hub.conn)
            return get(*a)
        self.service.get = slow
        self.service.round()
        self.assertEqual(self.titles(pid), ["Episode 1"])

    def refuse(self, path):
        raise client.Refused(500, "damaged")

    def test_an_older_feed_put_in_place_by_another_is_fetched_again(self):
        """Its server answers 304 to the ETag of the newer one, which the service had."""
        pid = self.subscribe("a", rss(item(2) + item(1)))
        self.service.round()
        path = "feeds/%s.json" % pid
        old = feed.parse(rss(item(1)), self.feeds.url + "/a.xml")
        v = self.hub.request("GET", "/v1/c/podcasts/files/" + path)[1]["Hub-Version"]
        self.hub.request("PUT", "/v1/c/podcasts/files/%s?base=%s" % (path, v), feed.dump(old))
        self.service.round()
        self.now += 2 * 3600
        self.service.round()
        self.assertEqual(self.titles(pid), ["Episode 2", "Episode 1"])

    def test_a_write_that_fails_is_made_again_at_once(self):
        pid = self.subscribe("a", rss(item(1)))
        put = self.service.hub.put

        def gone(*a):
            raise client.Offline("restarting")
        self.service.hub.put = gone
        with self.assertRaises(client.Offline):
            self.service.round()
        self.service.hub.put = put
        self.service.forget()
        self.service.round()
        self.assertEqual(self.titles(pid), ["Episode 1"])


class NetTest(Case):
    def test_only_the_public_web(self):
        with self.assertRaisesRegex(net.Error, "local network"):
            net.get(self.feeds.url + "/a.xml")
        self.assertEqual(self.feeds.asked, [])
        for ip in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "100.100.1.1", "169.254.1.1", "::1", "fd7a::1",
                   "::ffff:192.168.1.1", "224.0.0.1", "0.0.0.0", "nonsense"):
            self.assertFalse(net.public(ip), ip)
        self.assertTrue(net.public("1.1.1.1") and net.public("2606:4700:4700::1111"))

    def test_a_redirect_goes_only_to_the_web(self):
        self.feeds.pages.update({"/a": self.feeds.url + "/b", "/b": rss(item(1)), "/c": "ftp://127.0.0.1/x"})
        self.assertEqual(net.get(self.feeds.url + "/a", local=True)[0], rss(item(1)))
        with self.assertRaisesRegex(net.Error, "isn't to the web"):
            net.get(self.feeds.url + "/c", local=True)

    def test_near_this_machine(self):
        self.assertFalse(net.public("64:ff9b::c0a8:101"))
        self.assertTrue(net.near("5.6.7.8", "5.6.7.8") and net.near("2a00:1:2:3::9", "2a00:1:2:3::1"))
        self.assertFalse(net.near("5.6.7.9", "5.6.7.8") or net.near("2a00:1:2:4::9", "2a00:1:2:3::1"))

    def test_the_deadline_covers_connecting_to_dead_addresses(self):
        full = socket.create_server(("127.0.0.1", 0), backlog=0)       # never accepts: once full, a connect waits
        self.addCleanup(full.close)
        port = full.getsockname()[1]
        for _ in range(2):
            s = socket.socket()
            s.setblocking(False)
            s.connect_ex(("127.0.0.1", port))
            self.addCleanup(s.close)
        found = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))] * 8
        was = net.DEADLINE, net.TIMEOUT, socket.getaddrinfo
        net.DEADLINE, net.TIMEOUT, socket.getaddrinfo = 1, 0.4, lambda *a, **kw: found
        try:
            start = time.monotonic()
            with self.assertRaises(net.Unreachable):
                net.get("http://dead.example:%d/" % port, local=True)
            self.assertLess(time.monotonic() - start, 2)
        finally:
            net.DEADLINE, net.TIMEOUT, socket.getaddrinfo = was

    def test_the_deadline_cuts_tls_too(self):
        """A server that never finishes its handshake or drips: the raw socket's handle is TLS's by then."""
        if not shutil.which("openssl"):
            self.skipTest("no openssl")
        d = self.hub.dir
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=DNS:localhost", "-keyout", d + "/k", "-out", d + "/c"],
                       check=True, capture_output=True)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(d + "/c", d + "/k")
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def drip():
            try:
                with ctx.wrap_socket(server.accept()[0], server_side=True) as s:
                    s.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n")
                    for _ in range(100):
                        s.sendall(b"x")
                        time.sleep(0.1)
            except OSError:
                pass
        t = threading.Thread(target=drip, daemon=True)
        t.start()
        was, net.DEADLINE = net.DEADLINE, 1
        os.environ["SSL_CERT_FILE"] = d + "/c"
        try:
            start = time.monotonic()
            with self.assertRaisesRegex(net.Error, "too slow"):
                net.get("https://localhost:%d/" % server.getsockname()[1], local=True)
            self.assertLess(time.monotonic() - start, 5)
        finally:
            net.DEADLINE = was
            del os.environ["SSL_CERT_FILE"]
        t.join(10)

    def test_too_big(self):
        import gzip
        self.feeds.pages["/z"] = gzip.compress(b"x" * 3000)
        was, net.LIMIT = net.LIMIT, 2000
        try:
            with self.assertRaisesRegex(net.Error, "too big"):
                net.get(self.feeds.url + "/z", local=True)
        finally:
            net.LIMIT = was


class OwnSocketTest(Case):
    """The service's own socket: its collection, for this user's processes."""

    def setUp(self):
        super().setUp()
        self.sock = os.path.join(self.hub.dir, "podcasts.sock")
        self.server = hub_http.make_server(self.hub.store, access.OwnUser("podcasts"), sock=self.sock)
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.client = client.Client(self.sock)
        self.addCleanup(self.client.close)

    def test_its_collection_and_no_other(self):
        self.assertEqual(self.client.put("feeds/x.json", b"{}", 0), 1)
        self.assertEqual(self.client.get("feeds/x.json"), (1, b"{}"))
        for method, path in (("GET", "/v1/c/tasks/changes"), ("PUT", "/v1/c/tasks/files/a?base=0"),
                             ("GET", "/v1/collections"), ("GET", "/v1/info"), ("POST", "/v1/c/podcasts/uploads/a"),
                             ("GET", "/v1/c/podcasts/files/../../tasks/changes"), ("GET", "/v1/uploads/x"),
                             ("GET", "/v1/c/podcasts2/changes")):
            status, _, data = self.client.request(method, path, b"x" if method == "PUT" else None)
            self.assertIn(status, (400, 403), "%s %s" % (method, path))
            self.client.close()
        self.assertIsNone(self.hub.store.get("tasks", "a"))

    def test_only_this_user(self):
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        guard = access.OwnUser("podcasts")
        self.assertTrue(guard.verify(a))
        was, access.peer_uid = access.peer_uid, lambda conn: os.geteuid() + 1
        try:
            self.assertFalse(guard.verify(a))
        finally:
            access.peer_uid = was


class ProcessTest(unittest.TestCase):
    def test_the_two_processes(self):
        """`hub serve` and `hub podcasts` as their units start them, but for the port and the local feeds."""
        feeds = Feeds()
        self.addCleanup(feeds.close)
        feeds.pages["/a.xml"] = rss(item(1))
        folder = tempfile.TemporaryDirectory(prefix="hub-podcasts-")
        self.addCleanup(folder.cleanup)

        def start(*args):
            p = subprocess.Popen([sys.executable, "-m", "hub", *args], cwd=helpers.ROOT, stdout=subprocess.PIPE, text=True)

            def stop():
                p.send_signal(signal.SIGTERM)
                p.wait(10)
                p.stdout.close()
            self.addCleanup(stop)
            return p.stdout.readline()
        line = start("serve", "--data", os.path.join(folder.name, "d"), "--port", "0", "--podcasts-socket",
                     os.path.join(folder.name, "run", "p.sock"))
        url = re.search(r"http://127\.0\.0\.1:\d+", line).group(0)
        start("podcasts", "--hub", url)
        c = client.Client(url)
        self.addCleanup(c.close)
        address = feeds.url + "/a.xml"
        pid = feed.feed_id(address)
        c.put("subs/%s.json" % pid, json.dumps({"feed": address}).encode(), 0)
        end = time.monotonic() + 20
        while c.get("feeds/%s.json" % pid)[1] is None and time.monotonic() < end:
            time.sleep(0.1)
        self.assertEqual([e["title"] for e in json.loads(c.get("feeds/%s.json" % pid)[1])["episodes"]], ["Episode 1"])


if __name__ == "__main__":
    unittest.main()
