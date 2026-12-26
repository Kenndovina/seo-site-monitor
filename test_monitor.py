"""Runs the monitor against a small fake site with planned changes and constant noise.

    python test_monitor.py

It counts missed changes and false alarms, and needs no internet.
"""
import json
import random
import tempfile
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import monitor


class FakeSite:
    """Pages live in a dictionary, so a test can change one thing and check again."""

    def __init__(self):
        self.pages = {p: dict(status=200, title=f"Title {p}", h1=f"Heading {p}", robots="index, follow", header=None,
                              canonical=p, schema="Article", text=300, desc="Text", location=None,
                              faq={"How long?": "Two hours."}, marked=None, departs="08:30", links=["/", "/a", "/help"],
                              button="", seats=True) for p in
                      ("/", "/a", "/b", "/c", "/d", "/e")}
        self.sitemap = list(self.pages)
        self.pages["/help"] = dict(self.pages["/a"], title="Linked, but not in the sitemap")
        self.sitemap_status, self.robots, self.fail_next, self.dead = 200, "User-agent: *\nDisallow: /_admin", {}, False
        self.once, self.robots_status, self.requests = {}, 200, 0
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                status, headers, body = site.answer(self.path)
                body = body.encode()
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, path):
        self.requests += 1
        if self.once.get(path):  # the next answers of this page, one after another
            change, later = self.once[path][0], self.once[path][1:]
            real, self.pages[path], self.once[path] = self.pages[path], dict(self.pages[path], **change), []
            try:
                return self.answer(path)
            finally:
                self.pages[path], self.once[path] = real, later
        if self.dead:
            return self.dead if isinstance(self.dead, tuple) else (503, [], "down")
        if path == "/robots.txt":
            return self.robots_status, [], f"# generated {random.random()}\n{self.robots}"
        if path == "/sitemap.xml":
            return self.sitemap_status, [], ('<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                                             f"<sitemap><loc>{self.url}/sub.xml</loc></sitemap></sitemapindex>")
        if path == "/sub.xml":
            urls = "".join(f"<url><loc>{self.url}{p}</loc><lastmod>2026-12-01</lastmod></url>" for p in self.sitemap)
            return 200, [], f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'
        if self.fail_next.get(path, 0) > 0:
            self.fail_next[path] -= 1
            return 500, [], "error"
        p = self.pages.get(path)
        if not p:
            return 404, [], "not found"
        if p.get("js"):  # the content is loaded by a script, the HTML is almost empty
            html = f'<html><head><title>{p["title"]}</title><link rel="canonical" href="{path}"></head><body><h1>{p["h1"]}</h1><script>{p["js"]}</script></body></html>'
            return 200, [("Content-Type", "text/html; charset=utf-8")], html
        if p["status"] != 200:
            return p["status"], [("Location", p["location"])] if p["location"] else [], ""
        # price, seats, visitor counter, build number and request id are new on every request
        noise = f'<script>var build="{random.random()}"</script><p class="live-note">{random.randint(1, 99)} people are looking</p>'
        robots = f'<meta name="robots" content="{p["robots"]}">' if p["robots"] is not None else ""
        canonical = f'<link rel="canonical" href="{p["canonical"]}">' if p["canonical"] else ""
        schema = f'<script type="application/ld+json">{json.dumps({"@type": p["schema"], "price": random.randint(1, 99)})}</script>'
        marked = p["faq"] if p["marked"] is None else p["marked"]
        faq = json.dumps({"@type": "FAQPage", "mainEntity": [{"@type": "Question", "name": q, "acceptedAnswer":
                          {"@type": "Answer", "text": a}} for q, a in marked.items()]})
        schema += f'<script type="application/ld+json">{faq}</script>' if marked else ""
        seats = f"{random.randint(1, 40)} seats left" if p["seats"] else "Sold out"
        noise += (f'<div class="deal"><a href="/{random.random()}">Deal {random.random()}</a></div>'
                  f'<table><tr><td>Bus</td><td>{p["departs"]}</td><td>฿{random.randint(100, 9999):,}</td><td>{seats}</td></tr></table>'
                  f'<p>from {random.randint(100, 999)},000₫</p><a class="btn" {p["button"]}>Book</a>'
                  + "".join(f'<details><summary>{q}</summary><p>{a}</p></details>' for q, a in p["faq"].items())
                  + "".join(f'<a href="{link}">link</a>' for link in p["links"]))
        html = (f'<html><head><title>{p["title"]}</title><meta name="description" content="{p["desc"]}">{robots}{canonical}'
                f'{schema}{p.get("head", "")}</head><body><svg><title>icon</title></svg><h1>{p["h1"]}</h1>{noise}{"word " * p["text"]}{p.get("extra", "")}</body></html>')
        return 200, [("Content-Type", "text/html; charset=utf-8")] + ([("X-Robots-Tag", p["header"])] if p["header"] else []), html


class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.site = FakeSite()
        self.folder = tempfile.TemporaryDirectory()
        self.settings = dict(monitor.DEFAULTS, site_url=self.site.url + "/", sitemap_url=self.site.url + "/sitemap.xml",
                             seconds_between_requests=0, confirm_wait_seconds=0, error_wait_seconds=0,
                             data_dir=Path(self.folder.name))
        self.assertEqual(self.check(), set(), "the first check must stay silent")

    def tearDown(self):
        self.site.server.shutdown()
        self.site.server.server_close()
        self.folder.cleanup()

    def check(self):
        """One check. Returns what it alerted on as (path, field)."""
        file = Path(self.folder.name) / "alerts.jsonl"
        before = len(file.read_text(encoding="utf-8").splitlines()) if file.exists() else 0
        monitor.Monitor(self.settings).run()
        lines = file.read_text(encoding="utf-8").splitlines()[before:] if file.exists() else []
        self.alerts = [json.loads(line) for line in lines]
        return {(a["url"].replace(self.site.url, ""), a["field"]) for a in self.alerts}

    def logged(self):
        file = Path(self.folder.name) / "logged.jsonl"
        lines = [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines()] if file.exists() else []
        return [(a["url"].replace(self.site.url, ""), a["field"], a["old"], a["new"]) for a in lines]

    def expect(self, *wanted):
        """The change is reported once, exactly, and then stays silent."""
        self.assertEqual(self.check(), set(wanted))
        self.assertEqual(self.check(), set())

    def test_noise_only(self):
        for _ in range(10):
            self.assertEqual(self.check(), set())
        self.assertEqual(self.logged(), [])

    def test_faq(self):
        self.site.pages["/a"]["faq"] = {"How long?": "Two hours.", "Is it safe?": "Yes."}
        self.expect(("/a", "FAQ questions"))
        self.site.pages["/a"]["marked"] = {"How long?": "Two hours."}  # the page has it, the schema lost it
        self.expect(("/a", "FAQ schema matches the page"))

    def test_broken_link_and_button(self):
        self.site.pages["/a"]["links"] = ["/", "/a", "/help", "/typo"]
        self.expect(("/typo", "Broken link"))
        self.site.pages["/b"]["button"] = 'href="/nowhere"'
        self.expect(("/nowhere", "Broken link"))
        self.site.pages["/help"]["status"] = 500
        self.expect(("/help", "HTTP status"))  # outside the sitemap, but watched like every other page
        self.site.pages["/c"]["links"] = ["/", "/a", "/help", "#missing"]
        self.expect(("/c#missing", "Broken link"))

    def test_deleted_page_that_is_still_linked_is_one_alert(self):
        self.site.pages["/a"]["status"] = 404
        self.assertEqual(self.check(), {("/a", "HTTP status")})
        self.assertEqual(self.alerts[0]["note"], "Still in the sitemap. The sitemap still sends Google to this error. 6 page(s) link to it.")
        self.site.sitemap.remove("/a")  # cleaned up later: good to know, not a problem
        self.assertEqual(self.check(), {("/a", "In the sitemap")})
        self.assertEqual(self.alerts[0]["level"], "NOTICE")

    def test_deleted_and_removed_from_the_sitemap_is_one_alert(self):
        """A page is deleted and removed from the sitemap, and later only comes back to the sitemap."""
        self.site.pages["/b"]["status"] = 404
        self.site.sitemap.remove("/b")
        self.assertEqual(self.check(), {("/b", "HTTP status")})
        self.assertEqual((self.alerts[0]["level"], self.alerts[0]["note"]), ("CRITICAL", "Also removed from the sitemap."))
        self.site.sitemap.append("/b")  # back in the sitemap, but the page is still gone
        self.assertEqual(self.check(), {("/b", "In the sitemap")})
        self.assertEqual(self.alerts[0]["level"], "CRITICAL")

    def test_edits_are_logged_and_not_emailed(self):
        self.site.pages["/a"].update(departs="09:15")
        self.site.pages["/b"].update(seats=False)
        self.site.pages["/c"].update(faq={"How long?": "Three hours."})
        self.site.pages["/d"].update(button='aria-disabled="true"')
        self.expect()
        seen = {(url, field): (old, new) for url, field, old, new in self.logged()}
        self.assertEqual(seen[("/a", "Timetable and offers")], ("Bus | 08:30 | (price) |", "Bus | 09:15 | (price) |"))
        self.assertEqual(seen[("/b", "Timetable and offers")][1], "Bus | 08:30 | (price) | Sold out")
        self.assertEqual(seen[("/c", "FAQ answers")], ("How long? Two hours.", "How long? Three hours."))
        self.assertEqual(seen[("/d", "Buttons")][1], "Book (disabled)")

    def test_required_fields(self):
        pages = self.site.pages
        pages["/a"]["robots"] = "noindex, follow"
        pages["/b"]["header"] = "noindex"
        pages["/c"]["canonical"] = "/a"
        pages["/d"]["title"] = "New title"
        pages["/e"]["h1"] = "New heading"
        self.expect(("/a", "Robots meta tag"), ("/b", "X-Robots-Tag header"), ("/c", "Canonical URL"),
                    ("/d", "Title"), ("/e", "H1"))
        pages["/a"]["robots"] = "index, nofollow"
        self.expect(("/a", "Robots meta tag"))

    def test_redirect_shows_target(self):
        self.site.pages["/a"].update(status=301, location="/b")
        self.assertEqual(self.check(), {("/a", "HTTP status")})
        self.assertEqual(self.alerts[0]["new"], f"301 -> {self.site.url}/b")
        self.site.pages["/a"].update(location="/c")
        self.expect(("/a", "Redirect target"))
        self.site.pages["/a"].update(status=302)
        self.expect(("/a", "HTTP status"))

    def test_deleted_back_and_deleted_again(self):
        page = self.site.pages["/b"]
        for _ in range(2):
            page["status"] = 404
            self.site.sitemap.remove("/b")
            self.expect(("/b", "HTTP status"))
            page["status"] = 200
            self.site.sitemap.append("/b")
            self.assertEqual(self.check(), {("/b", "HTTP status")})
            self.assertEqual((self.alerts[0]["level"], self.alerts[0]["old"], self.alerts[0]["new"]), ("IMPORTANT", "404", "200"))
            self.assertIn("The page works again. Also back in the sitemap.", self.alerts[0]["note"])
        page["status"] = 404
        self.assertEqual(self.check(), {("/b", "HTTP status")})
        self.assertEqual(self.alerts[0]["level"], "CRITICAL")

    def test_page_deleted_and_back_with_a_new_title(self):
        self.site.pages["/a"]["status"] = 404
        self.expect(("/a", "HTTP status"))
        self.site.pages["/a"].update(status=200, title="Different")
        self.expect(("/a", "HTTP status"), ("/a", "Title"))

    def test_sitemap_changes(self):
        self.site.sitemap.remove("/a")
        self.assertEqual(self.check(), {("/a", "In the sitemap")})
        self.assertEqual(self.alerts[0]["level"], "IMPORTANT")  # the page is live, only the sitemap lost it
        self.site.pages["/a"]["title"] = "Still watched"
        self.expect(("/a", "Title"))
        self.site.pages["/new"] = dict(self.site.pages["/b"], canonical="/new")
        self.site.sitemap += ["/new", "/a"]
        self.expect(("/new", "In the sitemap"), ("/a", "In the sitemap"))

    def test_same_meaning_is_not_a_change(self):
        pages = self.site.pages
        pages["/a"]["robots"] = None
        pages["/b"]["robots"] = "ALL"
        pages["/c"]["canonical"] = self.site.url + "/c"
        pages["/d"]["title"] = "  Title \n /d "
        pages["/e"]["header"] = "index, follow"
        self.expect()

    def test_rewritten_code_with_the_same_meaning(self):
        """A release that only rewrites the HTML."""
        for path in self.site.sitemap:
            self.site.pages[path].update(robots="index,follow", canonical=self.site.url + path,
                                         h1=f"<span>Heading {path}</span>", title=f"\n  Title {path}\n")
        self.expect()
        self.assertEqual(self.logged(), [])

    def test_short_error_is_not_an_alert(self):
        self.site.fail_next["/a"] = 1
        self.expect()

    def test_lasting_error_is_an_alert(self):
        self.site.pages["/a"]["status"] = 500
        self.expect(("/a", "HTTP status"))
        self.site.pages["/a"]["status"] = 200
        self.expect(("/a", "HTTP status"))

    def test_whole_site_down_is_one_alert(self):
        self.site.dead = True
        self.expect(("/", "Availability"))
        self.site.dead = False
        self.expect(("/", "Availability"))

    MAINTENANCE = (503, [("Retry-After", "900"), ("Content-Type", "text/html; charset=utf-8")],
                   "<html><head><title>Down for maintenance</title></head><body><p>Demo</p><h1>We&#39;ll be back <b>soon</b></h1>"
                   "<p>Planned work until 6:00.</p></body></html>")

    def test_site_down_says_the_code_and_the_reason(self):
        self.site.pages["/e"].update(status=301, location="/")
        self.check()
        self.site.dead = self.MAINTENANCE
        self.assertEqual(self.check(), {("/", "Availability")})
        self.assertEqual(len(self.alerts), 1)
        alert = self.alerts[0]
        self.assertEqual((alert["level"], alert["old"], alert["new"]), ("CRITICAL", "200 on 6, 301 on 1 of 7 pages", "503 on 7 of 7 pages"))
        for words in ('"Down for maintenance", "We\'ll be back soon", "Planned work until 6:00."', "in 15 minutes (Retry-After: 900)", "temporary stop"):
            self.assertIn(words, alert["note"])
        self.assertIn("503 on 7 of 7 pages", monitor.write_email(self.alerts, "x")[0])
        self.site.dead = (500, [], "")  # still down, but in another way: no second alert, the end names the last answer
        self.assertEqual(self.check(), set())
        self.site.dead = False
        self.assertEqual(self.check(), {("/", "Availability")})
        self.assertEqual((self.alerts[0]["old"], self.alerts[0]["new"]), ("500 on 7 of 7 pages", "200 on 6, 301 on 1 of 7 pages"))
        self.assertIn("It was first seen at 20", self.alerts[0]["note"])
        self.assertEqual(len(self.alerts), 1)

    def test_site_that_works_again_during_the_check(self):
        """The sitemap was read while the site was down. Without a new reading that would be a late, wrong alert."""
        self.site.dead, self.settings["error_wait_seconds"] = self.MAINTENANCE, 7
        self.site.pages["/new"] = dict(self.site.pages["/b"], canonical="/new")
        self.site.sitemap.append("/new")
        self.site.pages["/a"]["links"] = ["/", "/a", "/help", "/new"]
        def wait(seconds):
            if seconds == 7:
                self.site.dead = False
        with mock.patch.object(monitor.time, "sleep", wait):
            self.assertEqual(self.check(), {("/new", "In the sitemap")})
        self.settings["error_wait_seconds"] = 0
        self.assertEqual(self.check(), set())

    def test_one_page_down_says_the_reason(self):
        self.site.pages["/a"]["status"] = 500
        self.check()
        self.assertIn("The error page gives no reason.", self.alerts[0]["note"])
        self.assertIn("timed out", monitor.error_details(0, {}, "timed out"))
        self.assertIn('says: "Planned work"', monitor.error_details(503, {}, "<!-- <h1>Old</h1> --><p>Planned work</p>"))
        self.assertIn("in 90 seconds", monitor.error_details(503, {"Retry-After": "90"}, ""))
        for odd in ("9" * 400, "tomorrow", "", None):
            self.assertNotIn("come back", monitor.error_details(503, {"Retry-After": odd}, "<h1>" * 50000))
        self.assertIn("at Sun, 27 Dec 2026 06:00:00 GMT", monitor.error_details(503, {"Retry-After": "Sun, 27 Dec 2026 06:00:00 GMT"}, ""))

    def test_outage_that_started_with_an_older_version(self):
        older = monitor.Monitor(self.settings)
        older.state["problems"][self.settings["site_url"]] = "most pages do not answer"
        older.save()
        self.expect(("/", "Availability"))

    def test_broken_sitemap_does_not_mean_deleted_pages(self):
        self.site.sitemap_status = 500
        self.expect(("/sitemap.xml", "Availability"))
        self.site.sitemap_status = 200
        self.expect(("/sitemap.xml", "Availability"))

    def test_extra_fields(self):
        self.site.pages["/a"]["schema"] = "WebPage"
        self.site.pages["/b"]["text"] = 20
        self.site.pages["/c"]["desc"] = "Only logged"
        self.site.robots += "\nDisallow: /a"
        self.expect(("/a", "Schema types"), ("/b", "Amount of text"), ("/robots.txt", "robots.txt rules"))

    def test_failed_email_is_sent_later(self):
        real, sent = monitor.send_email, []
        self.settings.update(smtp_host="mail.test", recipients=["seo@example.com"])
        try:
            def broken(*args):
                raise OSError("no connection")
            monitor.send_email = broken
            self.site.pages["/a"]["title"] = "New"
            self.check()
            monitor.send_email = lambda settings, subject, body: sent.append(body)
            self.check()
        finally:
            monitor.send_email = real
        self.assertEqual(len(sent), 1)
        self.assertIn("Old:      Title /a\nNew:      New", sent[0])

    def mailbox(self):
        """Every email that would be sent lands in this list."""
        real, sent = monitor.send_email, []
        self.addCleanup(setattr, monitor, "send_email", real)
        monitor.send_email = lambda settings, subject, body: sent.append(subject)
        self.settings.update(smtp_host="mail.test", recipients=["seo@example.com"])
        return sent

    def test_an_email_is_never_sent_twice(self):
        sent = self.mailbox()
        (Path(self.folder.name) / "emails").write_text("a file where the folder should be")  # saving the copy fails
        self.site.pages["/a"]["title"] = "New"
        with self.assertRaises(OSError):
            self.check()
        self.check()
        self.assertEqual(len(sent), 1)

    def test_the_subject_names_the_most_serious_change(self):
        change = lambda level, field: dict(level=level, field=field, url="https://x.test/a", old="1", new="2", detected="", why="", note="")
        subject, _ = monitor.write_email([change("NOTICE", "Hreflang"), change("CRITICAL", "HTTP status")], "x")
        self.assertEqual(subject, "[CRITICAL] HTTP status changed on /a and 1 more")

    def test_noindex_for_one_crawler(self):
        self.site.pages["/a"]["head"] = '<meta name="googlebot" content="noindex">'
        self.site.pages["/b"]["header"] = "googlebot: noindex, nofollow"
        self.site.pages["/c"]["header"] = "max-snippet: 20"
        self.expect(("/a", "Robots meta tag"), ("/b", "X-Robots-Tag header"), ("/c", "X-Robots-Tag header"))
        self.site.pages["/a"].update(head="", robots="noindex")  # now it is for everybody: also a change
        self.assertEqual(self.check(), {("/a", "Robots meta tag")})
        self.assertEqual((self.alerts[0]["level"], self.alerts[0]["old"], self.alerts[0]["new"]),
                         ("CRITICAL", "index, follow | googlebot: noindex", "noindex"))
        self.site.pages["/a"].update(robots="index", head='<meta name="googlebot" content="noindex">')  # better than before
        self.check()
        self.assertEqual(self.alerts[0]["level"], "IMPORTANT")

    def test_old_and_new_are_the_words_of_the_site(self):
        self.site.pages["/a"]["header"] = "noindex"
        self.site.pages["/b"]["robots"] = None
        self.expect(("/a", "X-Robots-Tag header"))
        self.assertEqual((self.alerts, self.logged()), ([], []))
        self.site.pages["/a"]["header"] = None
        self.site.pages["/b"]["robots"] = "NONE"
        self.check()
        shown = {(a["field"], a["level"], a["old"], a["new"]) for a in self.alerts}
        self.assertEqual(shown, {("X-Robots-Tag header", "IMPORTANT", "noindex", "(no header)"), ("Robots meta tag", "CRITICAL", "(no tag)", "NONE")})

    def test_new_words_with_the_same_meaning_are_kept_for_the_next_alert(self):
        self.site.pages["/a"]["robots"] = "INDEX,FOLLOW"
        self.expect()
        self.site.once["/a"] = [dict(robots="noindex")]  # only one reading: not confirmed, so not the old value of the next alert
        self.expect()
        self.site.pages["/a"]["robots"] = "noindex,follow"
        self.check()
        self.assertEqual([(a["old"], a["new"]) for a in self.alerts], [("INDEX,FOLLOW", "noindex,follow")])
        self.site.pages["/b"]["header"] = "max-snippet: 20"
        self.check()
        self.site.pages["/b"]["header"] = "max-snippet:20"
        self.expect()
        self.site.pages["/b"]["header"] = "max-snippet:0"
        self.check()
        self.assertEqual([(a["old"], a["new"]) for a in self.alerts], [("max-snippet:20", "max-snippet:0")])

    def test_saved_state_from_before_the_exact_words(self):
        def older():
            fresh = monitor.Monitor(self.settings)
            for page in fresh.state["pages"].values():
                page.pop("sent", None)
            fresh.save()
        older()
        self.expect()
        self.site.pages["/a"]["header"] = "noindex"
        self.check()
        self.assertEqual((self.alerts[0]["old"], self.alerts[0]["new"]), ("(no header)", "noindex"))
        older()
        self.site.pages["/a"]["header"] = None  # a change at the very first check after the update
        self.check()
        self.assertEqual((self.alerts[0]["old"], self.alerts[0]["new"]), ("noindex, follow", "(no header)"))

    def test_meta_tag_and_header_that_disagree(self):
        self.site.pages["/a"]["header"] = "noindex"
        self.check()
        self.assertIn("The Robots meta tag still says index, but the stricter rule counts.", self.alerts[0]["note"])
        self.site.pages["/a"]["robots"] = "nofollow"
        self.check()
        self.assertIn("The X-Robots-Tag header says noindex, and the stricter rule counts.", self.alerts[0]["note"])

    def test_new_page_that_is_closed_only_by_the_header(self):
        self.site.pages["/new"] = dict(self.site.pages["/b"], canonical="/new", header="noindex")
        self.site.sitemap.append("/new")
        self.check()
        self.assertIn("X-Robots-Tag: noindex", next(a["note"] for a in self.alerts if a["field"] == "In the sitemap"))

    def test_noindex_and_out_of_the_sitemap_together(self):
        self.site.pages["/a"]["robots"] = "noindex"
        self.site.sitemap.remove("/a")
        self.check()
        self.assertNotIn("still in the sitemap", next(a["note"] for a in self.alerts if a["field"] == "Robots meta tag"))

    def test_noindex_before_the_first_check_is_in_the_log(self):
        self.site.pages["/a"]["header"] = "noindex"
        lines = []
        with tempfile.TemporaryDirectory() as other, mock.patch.object(monitor.Monitor, "log", lambda self, text: lines.append(text)):
            monitor.Monitor(dict(self.settings, data_dir=Path(other))).run()
        self.assertIn("/a is in the sitemap, but it may not be indexed (index, follow, X-Robots-Tag: noindex)", "\n".join(lines))

    def test_canonical_that_moves_with_the_base_tag(self):
        self.site.pages["/a"].update(canonical="guide", head='<base href="/en/">')
        self.expect(("/a", "Canonical URL"))
        self.site.pages["/a"]["head"] = '<base href="/fr/">'
        self.assertEqual(self.check(), {("/a", "Canonical URL")})
        self.assertEqual(self.alerts[0]["new"], self.site.url + "/fr/guide")

    def test_robots_txt_that_appears_later(self):
        self.site.robots_status = 404
        self.expect(("/robots.txt", "HTTP status"))
        self.site.robots_status, self.site.robots = 200, "User-agent: *\nAllow: /"
        self.expect(("/robots.txt", "HTTP status"), ("/robots.txt", "robots.txt rules"))
        fresh = monitor.Monitor(self.settings)  # the same, when there was no robots.txt from the first day
        fresh.state["robots_txt"] = {"status": 404}
        fresh.save()
        self.expect(("/robots.txt", "HTTP status"))
        self.site.robots = "User-agent: *\nDisallow: /"
        self.expect(("/robots.txt", "robots.txt rules"))

    def test_exactly_half_of_the_text(self):
        a, page = Path(self.folder.name) / "state.json", self.site.url + "/a"
        words = json.loads(a.read_text(encoding="utf-8"))["pages"][page]["words"]
        self.assertIn("words", monitor.differences({"status": 200, "words": words * 2}, {"status": 200, "words": words}, 50))
        self.assertEqual(monitor.differences({"status": 200, "words": 0}, {"status": 200, "words": 0}, 50), [])
        few = lambda n: {"status": 200, "words": n}
        self.assertEqual(monitor.differences(few(2), few(1), 50), [])  # "Air port" and "Airport"
        self.site.pages["/a"]["text"] = 190  # two steps, each smaller than half
        self.expect()
        self.site.pages["/a"]["text"] = 100
        self.expect(("/a", "Amount of text"))

    def test_one_odd_reading_is_not_an_alert(self):
        self.site.once["/a"] = [dict(title="New"), dict(title="New", text=5)]  # short only at the second reading
        self.assertEqual(self.check(), {("/a", "Title")})
        self.check()
        self.site.once["/b"] = [dict(links=["/", "#hours"])]
        self.expect()
        self.site.pages["/c"]["h1"] = "Head<b>ing</b> /c"  # a new tag inside a word
        self.expect()

    def test_redirect_target_that_is_not_stable(self):
        self.site.once["/a"] = [dict(status=301, location="/b")]
        self.site.pages["/a"].update(status=301, location="/c")
        self.assertEqual(self.check(), {("/a", "HTTP status")})
        self.assertEqual(self.alerts[0]["new"], f"301 -> {self.site.url}/b or {self.site.url}/c")

    def test_a_short_error_does_not_repeat_the_broken_link(self):
        self.site.pages["/a"]["links"] = ["/", "/a", "/help", "/gone"]
        self.expect(("/gone", "Broken link"))
        self.site.fail_next["/a"] = 1
        self.expect()
        before = self.site.requests
        self.check()
        normal = self.site.requests - before
        self.assertLessEqual(normal, 6 + 3 + 2 + 7, "a known broken link is read once per check")

    def test_mistakes_in_links_do_not_stop_the_check(self):
        self.site.pages["/a"]["links"] = ["/", "/a", "/help", "http://[x", "#top", "/caf\u00e9", "/a b"]
        self.site.pages["/caf%C3%A9"] = self.site.pages["/a%20b"] = dict(self.site.pages["/b"])
        self.site.pages["/subscribe"] = dict(self.site.pages["/b"], status=405)  # only accepts POST
        self.site.pages["/a"]["extra"] = '<form method="post" action="/subscribe"></form>'
        self.site.pages["/c"]["head"] = '<base href="https://[STAGING_HOST]/">'
        self.expect(("/caf\u00e9", "Page outside the sitemap"), ("/a b", "Page outside the sitemap"))
        self.site.pages["/b"]["canonical"] = "https://[bad/b"
        self.expect(("/b", "Canonical URL"))
        self.site.pages["/a"]["button"] = 'href="/subscribe"'  # a normal button to the same address is broken
        self.expect(("/subscribe", "Broken link"))

    def test_new_page_with_a_short_error(self):
        self.site.pages["/new"] = dict(self.site.pages["/b"], canonical="/new")
        self.site.sitemap.append("/new")
        self.site.fail_next["/new"] = 1
        self.expect(("/new", "In the sitemap"))

    def test_only_one_check_at_a_time(self):
        path = Path(self.folder.name) / "running.lock"
        first = monitor.take_lock(path)
        self.assertIsNone(monitor.take_lock(path))
        first.close()
        monitor.take_lock(path).close()

    # Content that is no longer in the HTML

    def test_content_that_moves_into_javascript(self):
        rows = "".join(f"<tr><td>Operator number {n}</td><td>0{n}:15</td></tr>" for n in range(6))
        self.site.pages["/b"]["extra"] = f"<table>{rows}</table>"
        self.expect()
        self.site.pages["/b"]["js"] = 'load([{"name":"Operator number 3"}])'
        self.site.pages["/b"].update(schema=None, faq={})
        found = self.check()
        self.assertIn(("/b", "Amount of text"), found)
        self.assertNotIn(("/b", "Timetable rows in the HTML"), found, "one cause is one alert")
        note = next(a["note"] for a in self.alerts if a["field"] == "Amount of text")
        self.assertIn('now only inside JavaScript, for example "Operator number 3"', note)
        self.assertIn("rows", note)
        self.assertEqual(self.check(), set())

    def test_only_the_timetable_disappears(self):
        rows = "".join(f"<tr><td>Bus {n}</td></tr>" for n in range(6))
        self.site.pages["/b"]["extra"] = f"<table>{rows}</table>"
        self.expect()
        self.site.pages["/b"]["extra"] = ""
        self.expect(("/b", "Timetable rows in the HTML"))

    def test_redirect_chain_and_its_end(self):
        pages = self.site.pages
        pages["/old"] = dict(pages["/b"], status=301, location="/c")
        pages["/b"].update(status=301, location="/old")
        self.assertEqual(self.check(), {("/b", "HTTP status")})
        self.assertIn(f"The redirect ends with 200 after 2 redirects, at {self.site.url}/c.", self.alerts[0]["note"])
        pages["/old"].update(location="/d")  # the same number of steps, another page at the end
        self.expect(("/b", "End of the redirect"))
        state = monitor.Monitor(self.settings)  # a state saved by a version that did not know the end
        del state.state["pages"][self.site.url + "/b"]["redirect_end"]
        state.save()
        self.expect()
        pages["/old"].update(location="/nowhere")
        self.expect(("/b", "End of the redirect"))
        pages["/old"].update(location="/b")
        self.assertEqual(self.check(), {("/b", "End of the redirect")})
        self.assertIn("a loop", self.alerts[0]["new"])

    def test_link_to_a_redirect_is_logged_and_to_a_dead_redirect_is_an_alert(self):
        pages = self.site.pages
        pages["/r1"] = dict(pages["/b"], status=301, location="/c")
        pages["/r2"] = dict(pages["/b"], status=301, location="/nowhere")
        pages["/a"]["links"] = ["/", "/a", "/help", "/r1"]
        self.expect()
        self.assertIn(("/r1", "Link to a redirect", "direct or not linked", "200 after 1 redirect"), self.logged())
        pages["/a"]["links"] = ["/", "/a", "/help", "/r2"]
        self.expect(("/r2", "Broken link"))

    def test_second_address_and_unknown_address(self):
        self.site.pages["/b/"] = dict(self.site.pages["/b"], canonical="/b/")  # the page opens twice, each names itself
        self.expect(("/b/", "Second address of a page"))
        self.site.pages["/c/"] = dict(self.site.pages["/b"], status=301, location="/entry")
        self.site.pages["/entry"] = dict(self.site.pages["/b"])
        self.expect(("/c/", "Second address of a page"))
        self.site.pages["/entry"]["status"] = 404
        self.expect(("/c/", "Second address of a page"))
        self.site.pages["/this-page-does-not-exist"] = dict(self.site.pages["/b"])
        self.expect(("/this-page-does-not-exist", "Address that does not exist"))

    def test_page_that_loses_its_last_link(self):
        for page in self.site.pages.values():
            page["links"] = ["/", "/a", "/help", "/b", "/c", "/d", "/e"]
        self.expect()
        for page in self.site.pages.values():
            page["links"] = ["/", "/a", "/help", "/b", "/c", "/e"]
        self.expect(("/d", "Links to the page"))
        for page in self.site.pages.values():
            page["links"] = ["/", "/a", "/help", "/e"]
        self.expect(("/", "Links to the page"))  # two pages, one alert

    def test_page_outside_the_sitemap(self):
        self.site.pages["/help"]["title"] = "Changed"
        self.expect(("/help", "Title"))
        self.site.pages["/hidden"] = dict(self.site.pages["/b"], links=["/deeper"], canonical="/hidden")
        self.site.pages["/deeper"] = dict(self.site.pages["/b"], canonical="/deeper")
        self.site.pages["/a"]["links"] = ["/", "/a", "/help", "/hidden"]
        self.expect(("/hidden", "Page outside the sitemap"), ("/deeper", "Page outside the sitemap"))
        self.site.sitemap.append("/hidden")
        self.expect(("/hidden", "In the sitemap"))
        self.site.pages["/self"] = dict(self.site.pages["/b"], links=["/self"], canonical="/self")
        self.site.once["/b"] = [dict(links=["/", "/a", "/help", "/self"])]  # linked in one reading only
        self.expect()

    def test_new_page_that_is_only_named_in_the_code(self):
        page, url = self.site.pages, self.site.url
        for path in ("/fr", "/target", "/item"):  # no link and no sitemap leads to them
            page[path] = dict(page["/b"], canonical=path)
        page["/a"]["head"] = f'<link rel="alternate" hreflang="fr" href="/fr"><script type="application/ld+json">{{"@type": "ListItem", "item": "{url}/item#top", "image": {{"url": "{url}/photo.jpg"}}}}</script>'
        page["/c"]["canonical"] = "/target"
        new = {a for a in self.check() if a[1] == "Page outside the sitemap"}
        self.assertEqual(new, {(p, "Page outside the sitemap") for p in ("/fr", "/target", "/item")})
        self.assertTrue(all("orphan" in a["note"] for a in self.alerts if a["field"] == "Page outside the sitemap"))
        self.expect()
        page["/fr"]["title"] = "Changed"
        self.expect(("/fr", "Title"))  # it is watched from now on

    def test_redirect_inside_the_page(self):
        a = self.site.pages["/a"]
        a["head"] = '<meta http-equiv="refresh" content="300"><noscript><meta http-equiv="refresh" content="0;url=/nojs"></noscript>'
        self.expect()  # it only reloads itself, and the second one is not for normal browsers
        a["head"] = """<meta http-equiv="Refresh" content="0; URL='/b'">"""
        self.expect(("/a", "Redirect inside the page"))
        a["head"] = '<meta http-equiv="refresh" content="0; /b">'
        self.expect()  # the same target, written in another way
        self.assertIn("CRITICAL", (Path(self.folder.name) / "alerts.jsonl").read_text(encoding="utf-8"))

    def test_hidden_content(self):
        a = self.site.pages["/a"]
        a["extra"] = '<div hidden><p>A small menu that opens with a click</p></div><p style="display:none">popup<p>text</p>'
        self.expect()  # normal on many sites
        a["extra"] = f'<div style="color:red; display : none"><div>{"more " * 400}</div>{"words " * 10}</div><p>end</p>'
        self.expect(("/a", "Hidden content"))
        self.site.pages["/b"]["h1"] = '<span style="visibility:hidden">Heading /b</span>'
        self.expect(("/b", "Hidden content"))
        self.site.pages["/c"]["h1"] = 'Heading /c<span hidden></span>'
        self.expect()

    def test_hidden_parts_that_are_normal(self):
        for page in self.site.pages.values():  # icons, a list without end tags, a menu that opens with a click
            page["head"] = '<svg style="display:none"><path></svg><template hidden><p>x</p></template><ul><li>a<li hidden>b</ul><div class="deal" hidden>x</div>'
        self.site.pages["/a"]["extra"] = f'<nav hidden>{"menu " * 400}</nav>'
        self.assertNotIn("Hidden content", {field for _, field in self.check()})
        self.site.pages["/b"]["h1"] = "<span hidden>Heading /b</span>"
        self.expect(("/b", "Hidden content"))

    def test_short_error_and_new_schema_at_the_same_time(self):
        self.site.pages["/a"]["head"] = '<script type="application/ld+json">{"@type": "Product", "name": "Not on the page"}</script>'
        self.site.once["/a"] = [dict(status=404)]
        self.check()  # the first reading has no fields at all
        self.assertIn(("/a", "Schema data not on the page"), self.check())

    def test_nofollow_on_links_that_were_followed(self):
        a = self.site.pages["/a"]
        a["extra"] = '<a rel="nofollow" href="/d">new link</a>'
        self.expect()  # a new link with nofollow is a normal edit, it is only in the log
        a["extra"], a["links"] = '<a rel="nofollow" href="/d">new link</a><a rel="noopener NoFollow" href="/help">link</a>', ["/", "/a"]
        self.expect(("/a", "Nofollow on own links"))
        self.assertEqual((self.alerts, self.site.pages["/a"]["links"]), ([], ["/", "/a"]))

    def test_viewport(self):
        for page in self.site.pages.values():
            page["head"] = '<meta name="viewport" content="width=device-width, initial-scale=1">'
        self.check()
        self.site.pages["/a"]["head"] = '<meta content="initial-scale=1,width=device-width,maximum-scale=5" name="viewport">'
        self.expect()
        self.site.pages["/a"]["head"] = ""
        self.assertEqual(self.check(), {("/a", "Mobile viewport")})
        self.assertIn("width=device-width", self.alerts[0]["old"])
        self.expect()

    def test_link_texts_and_heading_levels_are_only_logged(self):
        a = self.site.pages["/a"]
        a["extra"] = '<h2>Tips</h2><h2>Prices</h2><p><a href="/b">Bus to B</a></p>'
        self.expect()
        self.assertFalse({"Link texts", "Heading levels"} & {row[1] for row in self.logged()})  # a new heading and a new link
        a["extra"] = '<h3>Tips</h3><h2>Prices</h2><p><a href="/b">Click here</a></p>'
        self.expect()
        rows = [row for row in self.logged() if row[1] in ("Link texts", "Heading levels")]
        self.assertEqual(sorted(rows), [("/a", "Heading levels", "H2 Tips", "H3 Tips"), ("/a", "Link texts", "/b: Bus to B", "/b: Click here")])

    def test_addresses_with_a_comma(self):
        self.site.pages["/a,b"] = dict(self.site.pages["/a"], title="With a comma", canonical="/a,b")
        self.site.pages["/a"]["canonical"] = "/a,b"
        self.expect(("/a", "Canonical URL"), ("/a,b", "Page outside the sitemap"))

    def test_filters_do_not_take_the_place_of_pages(self):
        self.settings["max_pages_outside_sitemap"] = 2
        for n in (1, 2, 3):
            self.site.pages[f"/a?color={n}"] = dict(self.site.pages["/a"])
        self.site.pages["/new"] = dict(self.site.pages["/a"], title="New")
        self.site.pages["/a"]["links"] = ["/", "/a", "/help", "/a?color=1", "/a?color=2", "/a?color=3", "/new"]
        self.expect(("/new", "Page outside the sitemap"))

    def test_new_page_with_one_404(self):
        self.site.pages["/new"] = dict(self.site.pages["/a"], title="New")
        self.site.once["/new"] = [dict(status=404)]
        self.site.sitemap.append("/new")
        self.expect(("/new", "In the sitemap"))

    def test_one_very_long_answer_is_not_the_new_normal(self):
        self.site.once["/a"] = [dict(text=1500)]
        self.check()
        self.expect()

    def test_the_same_change_on_many_pages_is_one_block_in_the_email(self):
        change = lambda path: dict(level="NOTICE", field="Schema types", url="https://x.test" + path, old="1", new="2", detected="", why="", note="")
        _, body = monitor.write_email([change("/a"), change("/b"), change("/c")], "x")
        self.assertEqual(body.count("Schema types"), 1)
        self.assertIn("Schema types on 3 pages\nURL:      https://x.test/a\n          https://x.test/b\n", body)

    def test_copy_of_the_site_in_a_folder(self):
        pages = self.site.pages
        pages["/copy/"] = dict(pages["/b"], links=["/copy/a", "/copy/help"], canonical="/copy/")
        pages["/copy/a"] = dict(pages["/b"], links=["/copy/", "/copy/help"], canonical="/copy/a")
        pages["/copy/help"] = dict(pages["/copy/a"], canonical="/copy/help")
        self.site.sitemap = ["/copy/", "/copy/a"]
        with tempfile.TemporaryDirectory() as folder:
            settings = dict(self.settings, site_url=self.site.url + "/copy/", data_dir=Path(folder))
            monitor.Monitor(settings).run()
            state = json.loads((Path(folder) / "state.json").read_text(encoding="utf-8"))
        self.assertEqual({u.replace(self.site.url, "") for u in state["pages"]}, {"/copy/", "/copy/a", "/copy/help"})
        self.assertEqual((state["broken_links"], state["robots_txt"]["status"]), ({}, 200))

    def test_schema_data_is_compared_with_the_page(self):
        page = self.site.pages["/b"]
        schema = {"@type": "TouristDestination", "name": "Koh Bee", "dateModified": "2026-11-02"}
        page.update(h1="Koh Bee", head=f'<script type="application/ld+json">{json.dumps(schema)}</script>', extra="<p>Updated 2 November <b>2026</b></p>")
        self.expect(("/b", "H1"), ("/b", "Schema types"))
        page["h1"] = "Koh Cee"  # the page has a new name, the schema the old one
        self.assertEqual(self.check(), {("/b", "H1"), ("/b", "Schema data not on the page")})
        self.assertIn("TouristDestination.name: Koh Bee", [a["new"] for a in self.alerts])
        page["extra"] = "<p>Updated 3 November 2026</p>"
        self.expect(("/b", "Schema data not on the page"))
        page["head"] = page["head"].replace("Bee", "Cee").replace("11-02", "11-03")
        self.expect(("/b", "Schema data not on the page"))
        self.site.pages["/a"]["faq"] = {"How long?": "Two hours."}
        self.check()
        self.site.pages["/a"]["marked"] = {"How long?": "Another answer."}
        self.expect(("/a", "Schema data not on the page"))

    def test_schema_values_written_in_another_way(self):
        def unseen(html, **schema):
            html = f'<script type="application/ld+json">{json.dumps({"@type": "Product", **schema})}</script><body>{html}</body>'
            page = monitor.PageParser(monitor.DEFAULTS)
            page.feed(html)
            page.close()
            return monitor.schema_not_on_page(monitor.read_schema(page.schema_blocks)[3], page)
        self.assertEqual(unseen("<p>from ฿1,250</p>", price="1250.00"), [])
        self.assertEqual(unseen("<p>1250 people, from ฿990</p>", price=1250), ["Product.price: (number)"])
        self.assertEqual(unseen("<p>Nov 2, 2026 at 8:30, +66 (2) 123-4567</p>", datePublished="2026-11-02T10:00:00Z",
                                departureTime="2026-11-02T08:30", telephone="+6621234567"), [])
        self.assertEqual(unseen("<p><span>$</span><b>25</b></p>", price=25), [])
        self.assertEqual(unseen("<table><tr><td>25</td><td>$ 90</td></tr></table>", price=25), ["Product.price: (number)"])
        self.assertEqual(unseen("<p>8:30 PM</p>", departureTime="20:30"), [])
        self.assertEqual(unseen("<p>8:30 AM</p>", departureTime="20:30"), ["Product.departureTime: 20:30"])
        self.assertEqual(unseen("<p>08:30</p>", departureTime="08:30:00"), [])
        self.assertEqual(unseen("<p>8:30 p.m.</p>", departureTime="08:30"), ["Product.departureTime: 08:30"])
        self.assertEqual(unseen("<p>4.5 of 5, 1,204 reviews</p>", ratingValue="4.5", reviewCount=1204), [])
        self.assertEqual(unseen("<p>x</p>", name=None, price="", dateModified="2026-99-99"), ["Product.dateModified: 2026-99-99", "Product.name: None"])

    def test_one_schema_mistake_is_fixed_and_another_appears(self):
        two = [{"@type": "Organization", "name": "Acme"}, {"@type": "Product", "name": "Boot"}]
        page = self.site.pages["/b"]
        page.update(head=f'<script type="application/ld+json">{json.dumps(two)}</script>', extra="<p>Boot</p>")
        self.check()
        page["extra"] = "<p>Acme</p>"
        self.expect(("/b", "Schema data not on the page"))

    def test_sitemap_dates(self):
        self.assertTrue(monitor.is_older("2026-11-15", "2026-12-25"))
        self.assertTrue(monitor.is_older("2026-11-02T09:59:00Z", "2026-11-02T12:00:00+02:00"))
        self.assertFalse(monitor.is_older("2026-11-02T11:30:00Z", "2026-11-02T12:00:00+02:00"))
        self.assertFalse(monitor.is_older("2026-11-02", "2026-11-02T12:00:00Z"))
        self.assertFalse(monitor.is_older(monitor.MISSING, "2026-11-02"))

    def test_maintenance_page_instead_of_a_sitemap(self):
        fetcher = type("F", (), {"get": lambda self, url: (200, {}, "<html><body>Maintenance</body></html>")})()
        self.assertEqual(monitor.read_sitemap(fetcher, "https://x/s.xml"), ({}, "https://x/s.xml is not a sitemap"))

    def test_second_address_that_stays_down(self):
        self.site.pages["/a/"] = dict(self.site.pages["/b"], status=503)
        self.assertEqual(self.check(), set())  # it can pass
        self.expect(("/a/", "Second address of a page"))

    def test_changing_wrong_date_does_not_hide_a_new_mistake(self):
        def head(**more):
            return "".join(f'<script type="application/ld+json">{json.dumps(x)}</script>' for x in [{"@type": "Event", **more}])
        page, day = self.site.pages["/b"], iter(range(10, 99))
        page.update(h1="Koh Bee", head=head(headline="Koh Bee", dateModified="2026-01-01"))
        self.check()
        def fresh():  # a new date in every reading, like a date with the time of the request
            page["head"] = head(headline="Koh Bee", dateModified=f"20{next(day)}-01-01")
        fresh()
        self.expect()
        page["h1"] = "Koh Cee"
        original = monitor.read_page
        def read(fetcher, url):
            fresh()
            return original(fetcher, url)
        monitor.read_page = read
        try:
            self.assertEqual(self.check(), {("/b", "H1"), ("/b", "Schema data not on the page")})
        finally:
            monitor.read_page = original

    def test_ignored_block_without_an_end_tag(self):
        for html in ('<ul><li class="deal">Deal<li>Next</ul><h2>End</h2>', '<ul><li class="deal">Deal</ul><p>Next</p><h2>End</h2>',
                     '<ul><li class="deal"><ul><li>Deal<li>Deal</ul>Deal</li><li>Next</li></ul><h2>End</h2>',
                     '<table><tr><td class="deal">Deal<td>Next</table><h2>End</h2>', '<div class="deal"><div>Deal</div>Deal</div><p>Next</p><h2>End</h2>'):
            page = monitor.PageParser(monitor.DEFAULTS)
            page.feed(f"<body>{html}</body>")
            page.close()
            self.assertEqual((page.text + page.offers, page.headings), (["Next"], ["End"]), html)

    def test_settings_without_a_config_file(self):
        settings = monitor.load_settings(Path(self.folder.name) / "none.json", "https://example.com/copy")
        self.assertEqual((settings["site_url"], settings["sitemap_url"]), ("https://example.com/copy/", "https://example.com/copy/sitemap.xml"))

    def test_robots_txt_names_the_blocked_crawler(self):
        self.site.robots = "User-agent: *\nDisallow: /_admin\n\nUser-agent: GPTBot\nUser-agent: ClaudeBot\nDisallow: /"
        self.assertEqual(self.check(), {("/robots.txt", "robots.txt rules")})
        alert = self.alerts[0]
        self.assertEqual((alert["level"], alert["old"], alert["new"]), ("CRITICAL", "(none)", "claudebot: Disallow: /\ngptbot: Disallow: /"))
        self.site.robots = "User-agent: ClaudeBot\nDisallow: /\nUser-agent: GPTBot\nDisallow: /\nUser-agent: *\nDisallow: /_admin"
        self.expect()  # another order, the same rules
        self.site.robots = "User-agent: ClaudeBot\nDisallow: /\nUser-agent: *\nDisallow: /_admin"
        self.assertEqual(self.check(), {("/robots.txt", "robots.txt rules")})
        self.assertEqual((self.alerts[0]["level"], self.alerts[0]["old"]), ("IMPORTANT", "gptbot: Disallow: /"))

    def test_notes_that_save_a_look_at_the_page(self):
        pages = self.site.pages
        pages["/a"]["title"] = "Title /b"
        pages["/b"]["title"] = "Long " * 14
        pages["/c"]["robots"] = "noindex"
        pages["/d"]["h1"] = "One</h1><h1>Two"
        self.check()
        notes = {a["url"][-2:]: a["note"] for a in self.alerts}
        self.assertIn("/b has the same title.", notes["/a"])
        self.assertIn("69 characters", notes["/b"])
        self.assertIn("still in the sitemap", notes["/c"])
        self.assertIn("2 H1 headings", notes["/d"])

    def test_paragraph_without_an_end_tag(self):
        self.site.pages["/a"]["extra"] = '<p class="live-note">5 are looking<h2>Still read</h2>'
        self.expect()
        self.assertIn(("/a", "Subheadings (H2 to H4)", "(none)", "Still read"), self.logged())


if __name__ == "__main__":
    monitor.Monitor.log = lambda self, text: None  # keep the test output short
    unittest.main(verbosity=2)
