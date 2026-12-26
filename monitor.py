#!/usr/bin/env python3
"""SEO site monitor.

One run: read the sitemap, open every page, keep only the SEO fields, compare them
with the last confirmed state, read again anything that looks different, and send one
email with the changes that are still there.

Needs Python 3.9 or newer and nothing else.

    python monitor.py               one check
    python monitor.py --loop 15     a check every 15 minutes
    python monitor.py --test-email  send one test message and stop
"""
import argparse
import json
import os
import re
import smtplib
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from email.message import EmailMessage
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

HERE = Path(__file__).resolve().parent

### SETTINGS
### What: every value you may want to change. config.json overrides them, the code stays the same.
### Why:  the same monitor can watch another copy of the site or write to other people.
DEFAULTS = {
    "site_url": "",
    "sitemap_url": "",               # empty = site_url + /sitemap.xml
    "recipients": [],
    "sender": "",
    "smtp_host": "",
    "smtp_port": 587,
    "sendmail": "",                  # or the mail program of the server, e.g. /usr/sbin/sendmail
    "user_agent": "SEO-Site-Monitor/1.0",
    "seconds_between_requests": 1.2,  # never more than one request per second
    "confirm_wait_seconds": 60,       # pause before a suspicious page is read again
    "error_wait_seconds": 120,        # extra pause before an error is believed
    "content_drop_percent": 50,
    "max_pages_outside_sitemap": 300,
    # Parts that are new on every request. Blocks are skipped by their CSS class, texts by a pattern.
    # In a price only the number is hidden, so a price that disappears is still seen.
    "ignore_classes": ["live-note", "deal", "stamp"],
    "ignore_texts": ["\\d+ seats? left"],
    "hide_numbers": ["[฿₫៛$€] ?\\d[\\d.,]*", "\\d[\\d.,]* ?[฿₫៛$€]"],
    "timeout_seconds": 25,
    "data_dir": "data",
}

### WHAT WE TRACK, AND WHY
### One line per field: (name in the email, why it matters). The second text is also printed in the alert.
FIELDS = {
    "status": ("HTTP status", "Only a page that answers 200 can stay in Google."),
    "redirect_to": ("Redirect target", "Visitors and link value now go to a different address."),
    "redirect_end": ("End of the redirect", "A redirect must end on a page that works, best in one step."),
    "robots_meta": ("Robots meta tag", "It decides if the page may be indexed and its links followed."),
    "x_robots_tag": ("X-Robots-Tag header", "Same power as the meta tag, but not visible in the page code."),
    "canonical": ("Canonical URL", "It tells Google which address should rank."),
    "in_sitemap": ("In the sitemap", "The sitemap is the list of pages the site asks Google to crawl."),
    "outside": ("Page outside the sitemap", "Another page points to it, but the site does not ask Google to crawl it."),
    "title": ("Title", "The title is a ranking signal and the headline in search results."),
    "h1": ("H1", "The H1 tells Google and visitors what the page is about."),
    "refresh": ("Redirect inside the page", "The page answers 200, but the browser is sent to another address. Google treats it like a redirect."),
    "hidden": ("Hidden content", "The text is in the HTML, but visitors do not see it."),
    "nofollow": ("Nofollow on own links", "It tells Google not to follow links to pages of this site."),
    "viewport": ("Mobile viewport", "Without it a phone shows the page as a small desktop page. Google indexes the mobile version."),
    "hreflang": ("Hreflang", "It decides which language version is shown."),
    "schema_types": ("Schema types", "Losing a type can remove rich results."),
    "faq": ("FAQ questions", "Questions bring long searches and are often used in AI answers."),
    "faq_schema": ("FAQ schema matches the page", "Google wants the marked-up questions to be visible on the page."),
    "schema_unseen": ("Schema data not on the page", "Google wants the data in the schema to be the same as what visitors see."),
    "words": ("Amount of text", "The page answers 200 but a large part of the content is gone."),
    "link_count": ("Links in the HTML", "Google follows links in the HTML. Links that are gone or only in JavaScript may not be followed."),
    "offer_count": ("Timetable rows in the HTML", "Most AI crawlers do not run JavaScript, so they see only what is in the HTML."),
    "broken": ("Broken link", "Visitors and Google reach an error from pages of this site."),
    "orphan": ("Links to the page", "A page that no other page links to is hard to find and to rank."),
    "address": ("Second address of a page", "The same page at two addresses competes with itself and wastes crawling."),
    "not_found": ("Address that does not exist", "It must answer 404, or empty pages can get into Google."),
    "rules": ("robots.txt rules", "One line can block a whole section from crawling."),
    # From here down: written to the log, not emailed.
    "description": ("Meta description", "The text under the title in search results was edited."),
    "faq_answers": ("FAQ answers", "The text of an answer was edited."),
    "headings": ("Subheadings (H2 to H4)", "A section was added, removed or renamed."),
    "outline": ("Heading levels", "The same heading has another level, for example H2 became H3."),
    "text": ("Page text", "Text on the page was edited. Only the lines that changed are shown."),
    "offers": ("Timetable and offers", "A row in the timetable was edited. Prices and seats are left out."),
    "links": ("Internal and external links", "A link was added to the page or removed from it."),
    "link_texts": ("Link texts", "The words of a link tell Google what the other page is about."),
    "buttons": ("Buttons", "A button was added, removed or disabled."),
    "schema_details": ("Schema details", "A value inside the schema was edited, for example a name."),
    "scripts": ("Script files", "Useful when content moves from the HTML to JavaScript."),
    "redirected": ("Link to a redirect", "One extra step for visitors and Google. Better to link to the final address."),
    "social": ("Social tags", "This decides how the page looks when it is shared."),
    "lang": ("Page language", "The language the page says it is written in."),
    "lastmod": ("Last edit date in the sitemap", "The date (lastmod) the site gives Google as the last edit of this page."),
}
### LOG ONLY
### What: changes that are written to the log and never emailed.
### Why:  they are normal editing work. If every edit sent an email, people would stop reading the alerts.
LOG_ONLY = ("description", "faq_answers", "headings", "outline", "text", "offers", "links", "link_texts", "buttons",
            "schema_details", "scripts", "social", "lang", "redirected", "lastmod")
### AMOUNTS
### What: numbers that only alert when half or more is gone (content_drop_percent).
### Why:  this is how content that moves into JavaScript looks from outside: the page answers 200 and looks fine
###       in a browser, but its text, links or timetable are no longer in the HTML.
AMOUNTS = {"words": "words", "link_count": "links", "offer_count": "rows"}
CONTENT_FIELDS = ("robots_meta", "x_robots_tag", "canonical", "title", "h1", "refresh", "hidden", "nofollow", "viewport",
                  "hreflang", "schema_types", "faq", "faq_schema", "schema_unseen") + tuple(AMOUNTS) + LOG_ONLY[:-2]
MISSING = "(missing)"
LASTMOD_BACK = "The new date is older than the one before, so it does not show when the page was really changed."


### SMALL HELPERS

def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def clean(text):
    """Extra spaces and line breaks are not a change."""
    return " ".join((text or "").split())


def squeeze(value):
    """For comparing only: a new tag or line break inside a text adds or removes a space, not a meaning."""
    return ["".join(v.split()) for v in value] if isinstance(value, list) else "".join(str(value).split())


def is_older(new, old):
    """Compares two sitemap dates. They can have a time and a time zone."""
    if MISSING in (new, old):
        return False
    try:
        a, b = (datetime.fromisoformat(d.replace("Z", "+00:00")) for d in (new, old))
        return a < b
    except (TypeError, ValueError):  # one with a time zone and one without, or a form Python does not know
        return new[:10] < old[:10]


def join(*notes):
    return " ".join(n for n in notes if n)


def full_url(base, link):
    """Same address written in two ways (relative, capital letters in the host) is not a change."""
    try:
        parts = urlsplit(urljoin(base, link.strip()))
    except ValueError:  # a mistake such as https://[name], keep it as it is written
        return link.strip()
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", parts.query, ""))


def load_settings(path, site=None):
    settings = dict(DEFAULTS)
    if Path(path).exists():
        settings.update(json.loads(Path(path).read_text(encoding="utf-8")))
    if site:
        settings["site_url"], settings["sitemap_url"] = site, ""
    if os.environ.get("MONITOR_SITE_URL"):
        settings["site_url"] = os.environ["MONITOR_SITE_URL"]
        settings["sitemap_url"] = ""
    if os.environ.get("MONITOR_RECIPIENTS"):
        settings["recipients"] = [r.strip() for r in os.environ["MONITOR_RECIPIENTS"].split(",") if r.strip()]
    if not settings["site_url"]:
        sys.exit("Set site_url in config.json, or use --site https://example.com/")
    settings["site_url"] = settings["site_url"].rstrip("/") + "/"
    settings["sitemap_url"] = settings["sitemap_url"] or settings["site_url"] + "sitemap.xml"
    settings["seconds_between_requests"] = max(1.05, settings["seconds_between_requests"])  # a little over 1: clocks are not exact
    settings["data_dir"] = (Path(path).resolve().parent / settings["data_dir"])
    return settings


### READING THE SITE
### What: one address at a time, never faster than one request per second, with the monitor's own name.
### Why:  a monitor must be polite to the site, and a redirect must be seen, not followed.

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # we want to see the redirect itself


class Fetcher:
    """Opens addresses one by one, never faster than the limit in the settings."""

    def __init__(self, settings):
        self.settings = settings
        self.opener = urllib.request.build_opener(NoRedirect)
        self.last = 0.0
        self.count = 0

    def get(self, url):
        """Returns (status, headers, text). Status 0 means there was no answer, then the text is the reason."""
        wait = self.settings["seconds_between_requests"] - (time.monotonic() - self.last)
        if wait > 0:
            time.sleep(wait)
        self.last = time.monotonic()
        self.count += 1
        try:
            address = quote(url, safe="%/:?=&#+,;@~!$'()*[]")  # letters such as é and spaces, the way a browser sends them
            request = urllib.request.Request(address, headers={
                "User-Agent": self.settings["user_agent"], "Cache-Control": "no-cache"})
            with self.opener.open(request, timeout=self.settings["timeout_seconds"]) as answer:
                return answer.status, answer.headers, self.decode(answer)
        except urllib.error.HTTPError as error:
            try:
                text = self.decode(error) if error.code >= 400 else ""  # the error page often says what is wrong
            except Exception:
                text = ""
            error.close()
            return error.code, error.headers, text
        except Exception as error:  # timeout, DNS, dropped connection, an address that is not valid
            return 0, {}, str(getattr(error, "reason", error))

    @staticmethod
    def decode(answer):
        return answer.read().decode(answer.headers.get_content_charset() or "utf-8", "replace")


### READING ONE PAGE
### What: the HTML is read tag by tag, and only the parts that matter for SEO are kept.
### Why:  prices, counters and build numbers are new on every request. A comparison of the full HTML
###       would raise a false alarm in every check.
class PageParser(HTMLParser):
    """Walks through the HTML once and sorts what it finds: tags for Google, text, links, buttons."""

    BLOCKS = {"p", "li", "div", "section", "article", "aside", "main", "header", "footer", "nav", "form", "table",
              "tr", "ul", "ol", "dl", "dt", "dd", "h1", "h2", "h3", "h4", "h5", "h6", "summary", "details", "body"}
    LISTS = {"ul", "ol", "dl", "table"}
    NO_END = {"p": BLOCKS, "li": {"li"}, "dt": {"dt", "dd"}, "dd": {"dt", "dd"}, "tr": {"tr"}, "td": {"td", "th", "tr"}, "th": {"td", "th", "tr"}}
    VOID = {"meta", "link", "br", "img", "input", "hr", "source", "path", "rect", "circle", "stop", "wbr"}

    def __init__(self, settings):
        super().__init__(convert_charrefs=True)
        self.ignore = set(settings["ignore_classes"])
        self.ignore_texts = re.compile("|".join(settings["ignore_texts"]) or "$^")
        self.hide_numbers = re.compile("|".join(settings["hide_numbers"]) or "$^")
        self.title, self.description, self.lang, self.words, self.base = None, None, "", 0, ""
        self.h1s, self.robots, self.canonicals, self.hreflang, self.schema_blocks = [], [], [], [], []
        self.headings, self.text, self.offers, self.links, self.buttons = [], [], [], [], []
        self.faq, self.social, self.ids = [], [], set()
        self.scripts, self.script_text, self.post_forms = set(), [], []
        self.refresh, self.viewport, self.outline = "", None, []
        self.link, self.link_texts, self.nofollow, self.followed = None, [], [], []
        self.hide = None                     # [tag, depth] of a block that visitors do not see
        self.hidden_words, self.h1_seen, self.h1_hidden = 0, False, False
        self.noscript = False
        self.visible = []                    # all the text a visitor can see, only to compare the schema with it
        self.catch, self.buffer = None, []   # title or schema, read as raw text
        self.line = []                       # visible text of the block we are in
        self.skip = None                     # [tag, depth, open lists] of a block we do not read
        self.open = {}                       # how many header, footer, nav, tr, details, h1... are open
        self.button = None

    def tidy(self, parts):
        """Text without the numbers and words that are new on every request."""
        line = self.hide_numbers.sub("(price)", " ".join(parts))
        return re.sub(r" ([,.;:!?])", r"\1", clean(self.ignore_texts.sub("", line)))

    def flush(self):
        """End of a block: decide where its text belongs."""
        line = self.tidy(self.line)
        self.line = []
        if not line:
            return
        self.words += len(line.split())
        is_open = lambda *tags: any(self.open.get(t) for t in tags)
        if is_open("h1"):
            self.h1s.append(line)
        elif is_open("header", "footer", "nav"):
            return  # the same on every page, the links are still kept
        elif is_open("summary"):
            self.faq.append([line, ""])
        elif is_open("details") and self.faq:
            self.faq[-1][1] = clean(self.faq[-1][1] + " " + line)
        elif is_open("tr"):
            self.offers.append(line)
        elif is_open("h2", "h3", "h4"):
            self.headings.append(line)
            self.outline.append(next(t.upper() for t in ("h2", "h3", "h4") if self.open.get(t)) + " " + line)
        else:
            self.text.append(line)

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCKS or tag in ("td", "th", "br"):
            self.visible.append("\n")  # "$" and "25" in two inline tags are one price, two table cells are not
        a = {k: (v or "") for k, v in attrs}
        if self.skip and self.skip[0] in self.NO_END and not self.skip[2] and tag in self.NO_END[self.skip[0]]:
            self.skip = None  # </p>, </li>, </td>... may be left out: the next one ends the block
        if self.skip:
            self.skip[1] += tag == self.skip[0] and tag not in self.NO_END
            self.skip[2] += tag in self.LISTS
            return
        if a.get("id"):
            self.ids.add(a["id"])
        if self.hide and self.hide[0] in self.NO_END and tag in self.NO_END[self.hide[0]]:
            self.hide = None
        if tag in ("script", "style", "svg", "template") or self.ignore & set(a.get("class", "").split()):
            pass  # not text that we read, for example a hidden set of icons
        elif self.hide:
            self.hide[1] += tag == self.hide[0]
        elif tag not in self.VOID and (a.get("hidden", "until-found").lower() != "until-found"
                                       or re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", a.get("style", "").lower())):
            self.hide = [tag, 1]
        if tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self.catch, self.buffer = "schema", []
        elif tag in ("script", "style", "svg", "template") or self.ignore & set(a.get("class", "").split()):
            if tag not in self.VOID:
                self.skip = [tag, 1, 0]
            if tag == "script" and a.get("src"):
                self.scripts.add(a["src"].split("?")[0])
        elif tag == "title" and self.title is None:
            self.catch, self.buffer = "title", []
        elif tag == "html":
            self.lang = a.get("lang", "").lower()
        elif tag == "noscript":
            self.noscript = True
        elif tag == "base":
            self.base = self.base or a.get("href", "")  # relative links and canonicals start from here
        elif tag == "meta":
            name = (a.get("name") or a.get("property", "")).lower()
            if name == "robots" or re.fullmatch(r"(googlebot|bingbot|yandex)[\w-]*", name):
                self.robots.append((name, a.get("content", "")))
            elif name == "description" and self.description is None:
                self.description = clean(a.get("content"))
            elif name == "viewport":
                self.viewport = clean(a.get("content"))
            elif a.get("http-equiv", "").lower() == "refresh" and not self.noscript:  # in noscript it is not for normal browsers
                self.refresh = self.refresh or a.get("content", "")
            elif name.startswith(("og:", "twitter:")):
                self.social.append(f"{name} = {clean(a.get('content'))}")
        elif tag == "link":
            rel = a.get("rel", "").lower().split()
            if "canonical" in rel and a.get("href"):
                self.canonicals.append(a["href"])
            elif "alternate" in rel and a.get("hreflang"):
                self.hreflang.append((a["hreflang"].lower(), a.get("href", "")))
        else:
            if tag in self.BLOCKS:
                self.flush()
                self.open[tag] = self.open.get(tag, 0) + 1
                self.link = None  # a card: its text is already in the page text
            elif tag in ("td", "th") and self.line:
                self.line.append("|")
            if tag == "a" and a.get("href"):
                self.links.append(a["href"])
                (self.nofollow if "nofollow" in a.get("rel", "").lower().split() else self.followed).append(a["href"])
                self.link = [a["href"], []]
            if tag == "form":
                (self.post_forms if a.get("method", "").lower() == "post" else self.links).append(a.get("action") or "")
            if tag == "button" or "btn" in a.get("class", "").split() or a.get("role") == "button":
                off = "disabled" in a or a.get("aria-disabled") == "true"
                self.button = [tag, " (disabled)" if off else f" -> {a['href']}" if a.get("href") else "", ""]

    def handle_endtag(self, tag):
        if tag in self.BLOCKS or tag in ("td", "th"):
            self.visible.append("\n")
        if self.skip and self.skip[0] in self.NO_END and not self.skip[2] and tag in self.BLOCKS and tag != self.skip[0]:
            self.skip = None  # the block around it ends, so the skipped one ends too
        if self.hide and self.hide[0] in self.NO_END and tag in self.BLOCKS | {"table"} and tag != self.hide[0] and not self.skip:
            self.hide = None
        if self.skip:
            self.skip[2] -= tag in self.LISTS and self.skip[2] > 0
            self.skip[1] -= tag == self.skip[0] and not (tag in self.NO_END and self.skip[2])
            if not self.skip[1]:
                self.skip = None
        elif tag == "noscript":
            self.noscript = False
        elif tag == "script" and self.catch == "schema":
            self.schema_blocks.append("".join(self.buffer))
            self.catch = None
        elif tag == "title" and self.catch == "title":
            self.title, self.catch = clean("".join(self.buffer)), None
        else:
            if self.link and tag == "a":
                self.link_texts.append((self.link[0], self.tidy(self.link[1])))
                self.link = None
            if self.button and tag == self.button[0]:
                self.buttons.append(clean(self.button[2]) + self.button[1])
                self.button = None
            if tag in self.BLOCKS:
                self.flush()
                self.open[tag] = max(0, self.open.get(tag, 0) - 1)
                if tag == "table" and not self.open[tag]:
                    self.open["tr"] = 0  # </tr> may be left out
            if self.hide and tag == self.hide[0]:
                self.hide[1] -= 1
                if not self.hide[1]:
                    self.hide = None

    def handle_data(self, data):
        if not self.catch and not (self.skip and self.skip[0] in ("script", "style", "svg", "template")):
            self.visible.append(data)
        if self.catch:
            self.buffer.append(data)
        elif self.skip and self.skip[0] == "script":
            self.script_text.append(data)
        elif not self.skip:
            self.line.append(data)
            if self.hide and not any(self.open.get(t) for t in ("header", "footer", "nav")):
                self.hidden_words += len(data.split())
            if self.open.get("h1") and data.strip():
                self.h1_hidden, self.h1_seen = self.h1_hidden or bool(self.hide), self.h1_seen or not self.hide
            if self.link:
                self.link[1].append(data)
            if self.button:
                self.button[2] += data


### INDEX, NOINDEX, FOLLOW, NOFOLLOW
### What: the rules are turned into one standard form, for example "index, nofollow". A rule for one crawler
###       only is added after it: "index, follow | googlebot: noindex, follow".
### Why:  "INDEX,FOLLOW", "index, follow", "all" and no tag at all mean the same to Google. "googlebot: noindex"
###       and "robots: noindex" do not mean the same.
RULES_WITH_VALUE = ("max-snippet", "max-image-preview", "max-video-preview", "unavailable_after")


def directives(values):
    """Takes pairs (crawler, rules). The crawler is empty when the rules are for everybody."""
    groups = {"": set()}
    for bot, text in values:
        for part in text.lower().split(","):
            name, colon, rest = part.strip().partition(":")
            if colon and re.fullmatch(r"\*|[a-z][\w-]*", name) and name not in RULES_WITH_VALUE:
                bot, part = name, rest  # "googlebot: noindex" in the X-Robots-Tag header
            if part.strip():
                groups.setdefault("" if bot in ("robots", "*") else bot, set()).add(part.strip())

    def standard(words):
        if "none" in words:
            words = words | {"noindex", "nofollow"}
        main = ["noindex" if "noindex" in words else "index", "nofollow" if "nofollow" in words else "follow"]
        return ", ".join(main + sorted(words - {"none", "all", "index", "noindex", "follow", "nofollow"}))

    everybody = standard(groups[""])
    special = {bot: standard(groups[""] | words) for bot, words in groups.items() if bot}
    return " | ".join([everybody] + [f"{bot}: {rules}" for bot, rules in sorted(special.items()) if rules != everybody])


### SCHEMA (JSON-LD)
### What: the types, the FAQ questions and the values. Prices and stock numbers are hidden.
### Why:  a lost type can remove rich results, and marked-up questions must also be visible on the page.
def read_schema(blocks):
    """Returns the types, the marked-up questions, every value inside the schema and the values a visitor should see."""
    types, questions, details, facts = set(), set(), set(), []

    def walk(item, place):
        if isinstance(item, list):
            for child in item:
                walk(child, place)
        elif isinstance(item, dict):
            kinds = item.get("@type")
            kinds = [str(k) for k in (kinds if isinstance(kinds, list) else [kinds]) if k]
            types.update(kinds)
            if "Question" in kinds:
                questions.add(clean(str(item.get("name", ""))))
                answer = item.get("acceptedAnswer")
                facts.append(("Answer.text", answer.get("text", "") if isinstance(answer, dict) else "", clean(str(item.get("name", "")))))
            for key, child in item.items():
                walk(child, f"{'/'.join(kinds) or place}.{key}")
        elif not place.endswith((".@type", ".@context")):
            facts.append((place, item, ""))
            # prices and stock numbers move all the time, availability does not
            number = re.search(r"price$|inventorylevel", place.lower()) and re.search(r"\d", str(item))
            details.add(f"{place}: {'(number)' if number else clean(str(item))}")

    for block in blocks:
        try:
            walk(json.loads(block), "")
        except ValueError:
            types.add("(broken JSON-LD)")
    return ", ".join(sorted(types)) or MISSING, questions, sorted(details), facts


### SCHEMA AGAINST THE PAGE
### What: takes the names, headlines, answers, dates, times, prices, ratings, phones and addresses from the schema and
###       looks for each one in the text of the page. A date may be written in any usual way ("2 November 2026").
### Why:  the types can be right while the data is old: the page says one name or price and the schema another.
###       Google can then ignore the schema. A price is new on every request, so its value is not stored.
SEEN = ("name", "headline", "telephone", "streetaddress", "addresslocality", "price", "lowprice", "highprice", "ratingvalue",
        "reviewcount", "ratingcount", "datemodified", "datepublished", "startdate", "departuretime", "arrivaltime")
NOT_SEEN = ("Question.", "WebSite.", "ImageObject.")  # questions have their own check, the others are not text


def schema_not_on_page(facts, page):
    text = "".join("".join(page.visible).split()).lower()
    numbers = lambda t: {float(n) for n in re.findall(r"\d+(?:\.\d+)?", re.sub(r"(?<=\d),(?=\d{3})", "", t))}
    all_text = "".join(page.visible)
    prices = numbers(" ".join(m.group() for m in page.hide_numbers.finditer(all_text)))
    known, missing = {squeeze(q) for q, _ in page.faq}, []
    for place, value, question in facts:
        name, value = place.split(".")[-1].lower(), clean(re.sub(r"<[^>]+>", " ", str(value)))
        answer = place == "Answer.text" and squeeze(question) in known
        if not value or not (answer or name in SEEN) or place.startswith(NOT_SEEN):
            continue
        day = re.match(r"(\d{4})-(\d\d)-(\d\d)", value)
        clock = re.search(r"(?:T|^)(\d\d):(\d\d)", value)
        if "price" in name:
            found, value = bool(numbers(value) & prices), "(number)"
        elif name.startswith("rating") or name == "reviewcount":
            found = bool(numbers(value) & numbers(all_text))
        elif name == "telephone":
            found = re.sub(r"\D", "", value)[-8:] in re.sub(r"\D", "", text)
        elif name.endswith("time") and clock:
            hour, minute = int(clock[1]), clock[2]
            half, other = ("p", "a") if hour >= 12 else ("a", "p")  # 20:30 is 8:30 PM, and not 8:30 AM
            found = bool(re.search(rf"(?<!\d)0?{hour}:{minute}(?!\s*{other}\.?m)|(?<!\d)0?{hour % 12 or 12}:{minute}\s*{half}\.?m", all_text, re.I))
        elif day:
            year, month, number = day.groups()
            full = datetime(2000, int(month), 1).strftime("%B").lower() if 1 <= int(month) <= 12 else "?"
            ways = [f"{n}{m}{year}" for n in (number, str(int(number))) for m in (full, full[:3])]
            ways += [f"{m}{n},{year}" for n in (number, str(int(number))) for m in (full, full[:3])]
            ways += [value[:10]] + [f"{a}{sign}{b}{sign}{year}" for a, b in ((number, month), (month, number)) for sign in "/.-"]
            found = any(way in text for way in ways)
        else:
            found = squeeze(value).lower() in text
        if not found:
            missing.append(f"{place}: {value}")
    return sorted(missing)


### LINKS
### What: every link is stored the same way, however it was written in the code.
### Why:  "/about" and the full address of the same page are one link, not a change.
def link_target(url, base, href):
    """'/routes/x' for a page of this site, the full address for another site, '#x' inside the page."""
    href = href.strip()
    if href.startswith("#"):
        return href
    try:
        link = urlsplit(urljoin(base, href))
    except ValueError:
        return f"not a valid address: {href}"
    if link.scheme not in ("http", "https"):
        return f"{link.scheme}:"
    if link.netloc.lower() == urlsplit(url).netloc.lower():
        return urlunsplit(("", "", link.path or "/", link.query, ""))
    return urlunsplit((link.scheme, link.netloc.lower(), link.path, link.query, ""))


def mentioned(record, site):
    """Paths of this site that a page names in its canonical, hreflang, og:url or schema. A visitor sees no link there."""
    parts = [record.get("canonical", ""), record.get("hreflang", "")] + [x for x in record.get("social", []) if x.startswith("og:url")] \
            + [x for x in record.get("schema_details", []) if re.match(r"\S*\.(url|item|@id|mainentityofpage): ", x, re.I)]
    paths = {u[len(site):].split("#")[0] or "/" for u in (x.rstrip(",") for x in re.findall(r"https?://\S+", " ".join(parts))) if (u + "/").startswith(site + "/")}
    return sorted(p for p in paths if "{" not in p and not re.search(r"\.(jpe?g|png|webp|gif|svg|ico|pdf)$", p, re.I))


### REDIRECTS
### What: follows a redirect to its end and counts the steps.
### Why:  "301" alone can hide a chain, a loop or an error at the end.
def follow(fetcher, url):
    """Returns (last status, number of redirects, last address). Another site is not opened, a loop counts as no answer."""
    site, steps = urlsplit(url).netloc.lower(), 0
    while steps <= 5:
        status, headers, _ = fetcher.get(url)
        if not (300 <= status < 400 and headers.get("Location")):
            return status, steps, url
        url, steps = full_url(url, headers["Location"]), steps + 1
        if urlsplit(url).netloc.lower() != site:
            return 200, steps, url
    return 0, steps, url


def steps_text(status, steps, url=""):
    end = "a loop, stopped" if steps > 5 else str(status or "no answer")
    place = f", at {url}" if 1 < steps <= 5 and url else ""  # with one redirect the address is already in the alert
    return f"{end} after {steps} redirect{'s' if steps != 1 else ''}{place}"


### REDIRECT INSIDE THE PAGE, AND HIDDEN CONTENT
### What: the "refresh" tag or header that opens another address, and text with "hidden" or "display: none" in the HTML.
### Why:  the status is still 200 and the text is still in the code, so nothing else would show it. A page that only
###       reloads itself is fine. A hidden menu or a small popup is normal too, so only a hidden H1 or half of the
###       text counts. Menus (header, nav, footer) are left out.
def refresh_target(url, base, value):
    parts = re.split(r"[;,\s]+", value.strip(), maxsplit=1)  # "0; url=/new", and "0; /new" works in browsers too
    link = re.sub(r"^url\s*=\s*", "", parts[1], flags=re.I).strip(" \"'") if len(parts) > 1 else ""
    target = full_url(base, link) if link else url
    return "(none)" if target == full_url(url, url) else target


def hidden_parts(page):
    parts = ["the H1"] if page.h1_hidden and not page.h1_seen else []
    if page.hidden_words >= 20 and page.hidden_words * 2 >= page.words:
        parts.append("half of the text or more")
    return ", ".join(parts) or "(none)"


### ONE PAGE, ONE RECORD
### What: all fields of one page together, like one row in a crawl export.
### Why:  two rows of the same page are easy to compare. Only a page that answers 200 has SEO fields.
def read_page(fetcher, url):
    """Turns one page into a small record of SEO fields."""
    status, headers, html = fetcher.get(url)
    record = {"status": status}
    if 300 <= status < 400 and headers.get("Location"):
        record["redirect_to"] = full_url(url, headers["Location"])
        same_site = urlsplit(record["redirect_to"]).netloc.lower() == urlsplit(url).netloc.lower()
        status, steps, end = follow(fetcher, record["redirect_to"]) if same_site else (200, 0, "")
        record["redirect_end"] = steps_text(status, steps + 1, end)
        return record
    if status != 200:
        record["_error"] = error_details(status, headers, html, fetcher.settings)  # only for the note, never compared or saved
        return record
    page = PageParser(fetcher.settings)
    page.feed(html)
    page.close()
    page.flush()
    try:
        base = urljoin(url, page.base)
        urlsplit(base)
    except ValueError:  # a <base> tag that is not a valid address is ignored, like in a browser
        base = url
    canonicals = {full_url(base, c) for c in page.canonicals}
    for header in headers.get_all("Link") or []:
        for target, rest in re.findall(r'<([^>]*)>((?:[^,"]|"[^"]*")*)', header):
            if re.search(r'rel\s*=\s*("[^"]*\bcanonical\b|canonical\b)', rest, re.I):
                canonicals.add(full_url(url, target.strip()))
    types, marked, details, facts = read_schema(page.schema_blocks)
    questions = {q for q, _ in page.faq}
    links = {link_target(url, base, link) for link in page.links}
    if not marked:
        match = "no FAQ schema"
    elif {squeeze(q) for q in marked} == {squeeze(q) for q in questions}:
        match = "yes"
    else:
        match = "no, only in schema: " + ("; ".join(sorted(marked - questions)) or "-") \
                + " / only on page: " + ("; ".join(sorted(questions - marked)) or "-")
    rules_in_header = headers.get_all("X-Robots-Tag") or []
    record["sent"] = {  # see OLD AND NEW VALUE
        "robots_meta": " | ".join(("" if bot == "robots" else f"{bot}: ") + (clean(text) or "(empty)") for bot, text in page.robots) or "(no tag)",
        "x_robots_tag": " | ".join(clean(value) or "(empty)" for value in rules_in_header) or "(no header)",
        "viewport": MISSING if page.viewport is None else page.viewport or "(empty)"}
    record.update({
        "robots_meta": directives(page.robots),
        "x_robots_tag": directives([("", value) for value in rules_in_header]),
        "canonical": " | ".join(sorted(canonicals)) or MISSING,
        "title": page.title or MISSING,
        "h1": " | ".join(h for h in page.h1s if h) or MISSING,
        "refresh": refresh_target(url, base, page.refresh or headers.get("Refresh") or ""),
        "hidden": hidden_parts(page),
        "nofollow": sorted(x for x in {link_target(url, base, link) for link in page.nofollow}
                           - {link_target(url, base, link) for link in page.followed} if x.startswith("/")),
        "viewport": MISSING if page.viewport is None else "for phones" if "device-width" in page.viewport.lower() else page.viewport.lower() or "(empty)",
        "hreflang": ", ".join(f"{lang} {full_url(base, link)}" for lang, link in sorted(page.hreflang)) or "(none)",
        "schema_types": types,
        "words": page.words,
        "description": page.description or MISSING,
        "faq": sorted(questions),
        "faq_schema": match,
        "schema_unseen": schema_not_on_page(facts, page),
        "faq_answers": sorted(f"{q} {a}" for q, a in page.faq),
        "headings": sorted(page.headings),
        "outline": sorted(page.outline),
        "text": sorted(set(page.text)),
        "offers": sorted(page.offers),
        # a form that sends data is only noted: opening it could create an order or a message
        "links": sorted([link for link in links if not link.startswith("#")] + [f"POST {t}" for t in {link_target(url, base, f) for f in page.post_forms}]),
        "link_texts": sorted({f"{link_target(url, base, link)}: {text}" for link, text in page.link_texts if text}),
        "buttons": sorted(page.buttons),
        "schema_details": details,
        "scripts": sorted(page.scripts),
        "link_count": len([link for link in links if link.startswith("/")]),
        "offer_count": len(page.offers),
        "_html": "html" in headers.get("Content-Type", "html"),
        "_script_text": "".join("".join(page.script_text).split()),  # only for this check, never saved
        "social": sorted(page.social),
        "lang": page.lang or MISSING,
        "dead_anchors": sorted(link for link in links if link.startswith("#") and link[1:] not in page.ids | {"", "top"}),
    })
    return record


### WHY A PAGE OR THE SITE IS DOWN
### What: the title, H1 and first sentence of the error page, and when the server asks to come back (Retry-After).
### Why:  "503, down for scheduled maintenance, back in 15 minutes" and a crash need a different reaction.
def error_details(status, headers, html, settings=DEFAULTS):
    if status == 0:
        return f"Reason: {clean(html)[:200] or 'unknown'}."
    html = html[:200000]
    page, below = PageParser(settings), PageParser(settings)
    page.feed(html)
    page.flush()
    below.feed(html[max(html.lower().find("</h1"), 0):] if page.h1s else html)  # the sentence under the H1 is the reason
    below.flush()
    words = dict.fromkeys(clean(text)[:200] for text in [page.title or ""] + page.h1s[:1] + [text for text in below.text if re.search(r"\w", text)][:1])
    words = ", ".join(f'"{text}"' for text in words if text)
    notes = [f"The error page says: {words}." if words else "The error page gives no reason."]
    later = clean(headers.get("Retry-After"))
    if re.fullmatch(r"[0-9]{1,7}", later):
        seconds = int(later)
        time_left = f"{seconds // 60} minutes" if seconds and seconds % 60 == 0 else f"{seconds} seconds"
        notes.append(f"The server asks to come back in {time_left} (Retry-After: {later}).")
    elif re.fullmatch(r"\w{3}, \d\d \w{3} \d{4} \d\d:\d\d:\d\d GMT", later):
        notes.append(f"The server asks to come back at {later} (Retry-After).")
    if status == 503:
        notes.append("503 means a temporary stop: Google usually keeps the pages it knows for a while, but can drop them if it lasts for days.")
    return " ".join(notes)


def answers(records):
    """What a group of pages answers, for example "503 on 12, 200 on 2 of 14 pages"."""
    records = list(records)
    end = lambda r: re.match(r"(no answer|\d+) after", r.get("redirect_end", "")) if is_error(r) else None
    counts = Counter(f"{r['status'] or 'no answer'}" + (f" -> {end(r).group(1)}" if end(r) else "") for r in records)
    return ", ".join(f"{answer} on {count}" for answer, count in counts.most_common()) + f" of {len(records)} pages"


### SITEMAP
### What: the list of pages to check. It also reads every smaller sitemap in the index.
### Why:  if one file cannot be read, a problem is returned instead of a shorter list. Otherwise all pages
###       from that file would look deleted.
def read_sitemap(fetcher, url, seen=None):
    """Returns ({page: lastmod}, problem). An index is followed into every smaller sitemap."""
    top, seen = seen is None, set() if seen is None else seen
    if url in seen:
        return {}, None
    if len(seen) >= 1000:
        return {}, "more than 1,000 sitemap files"
    seen.add(url)
    status, _, text = fetcher.get(url)
    if status != 200:
        return {}, f"{url} answers {status or 'nothing'}"
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except ET.ParseError:
        return {}, f"{url} is not valid XML"
    if not root.tag.endswith(("sitemapindex", "urlset")):  # for example a maintenance page that answers 200
        return {}, f"{url} is not a sitemap"
    pages = {}
    if root.tag.endswith("sitemapindex"):
        for item in root.findall("{*}sitemap"):
            more, problem = read_sitemap(fetcher, clean(item.findtext("{*}loc")), seen)
            if problem:
                return {}, problem
            pages.update(more)
    else:
        for item in root.findall("{*}url"):
            if clean(item.findtext("{*}loc")):
                pages[clean(item.findtext("{*}loc"))] = clean(item.findtext("{*}lastmod")) or MISSING
    return pages, f"{url} is empty" if top and not pages else None


### ROBOTS.TXT
### What: only the rules, without comments.
### Why:  one line can block a whole section. The rules that were there at the start are the
###       normal state and are not reported, a new or changed rule is.
def read_robots_txt(fetcher, site):
    status, _, text = fetcher.get(site + "robots.txt")
    if status != 200:
        return {"status": status}
    lines = [clean(line.split("#")[0]) for line in text.splitlines()]
    return {"status": 200, "rules": "\n".join(line for line in lines if line) or "(empty)"}


def robots_entries(rules):
    """One line per crawler and rule, for example 'gptbot: Disallow: /'. The order of the file does not matter."""
    entries, agents, open_group = set(), [], False
    for line in (rules or "").splitlines():
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            agents = agents + [value.lower()] if open_group else [value.lower()]
            open_group = True
        elif key == "sitemap":
            entries.add(f"Sitemap: {value}")
        else:
            open_group = False
            entries.update(f"{agent}: {key.capitalize()}: {value or '(nothing)'}" for agent in agents)
    return sorted(entries)


def end_of(record):
    """The last status of a page and the number of redirects before it."""
    if "redirect_end" not in record:
        return record["status"], 0
    code = re.match(r"\d+", record["redirect_end"])
    return int(code.group()) if code else 0, int(re.search(r"after (\d+) redirect", record["redirect_end"]).group(1))


### ONE PAGE, ONE ADDRESS
### What: opens a second address of one page from every section (with or without the last slash), one http
###       address and one address that does not exist.
### Why:  the first must redirect or name the main page as canonical, the second must answer 404. If that breaks,
###       every page gets a copy.
def address_rules(fetcher, site, pages):
    """Returns {address: answer}."""
    sections = {}
    for url in sorted(pages):
        path = url[len(site):] if url.startswith(site) else ""
        if path and pages[url]["status"] == 200:
            sections.setdefault(path.split("/")[0], url)
    tests = [u[:-1] if u.endswith("/") else u + "/" for u in sections.values()]
    if site.startswith("https:"):
        tests += ["http" + u[5:] for u in list(sections.values())[:1]]
    answers = {}
    for url in tests + [site + "this-page-does-not-exist"]:
        record = read_page(fetcher, url)
        answers[url] = show("status", record["status"], record) + (f", canonical {record['canonical']}" if record["status"] == 200 else "")
        if record.get("redirect_end", "200 after 1 redirect") != "200 after 1 redirect":
            answers[url] += f" ({record['redirect_end']})"
    return answers


def to_save(record):
    return {k: v for k, v in record.items() if not k.startswith("_")}


### DECIDING WHAT CHANGED
### What: compares the new record with the last confirmed one and returns the fields that differ.
### Why:  one cause must give one alert. A page that is gone has no title, H1 or canonical either,
###       so only the status is reported.

def names_only(values):
    """'Article.dateModified: 2026-11-02' becomes 'Article.dateModified'."""
    return sorted(v.split(":")[0] for v in values)


def differences(old, new, drop_percent):
    """Names of the fields where two records really differ."""
    if new["status"] != old["status"]:
        # A page that is down has no title or canonical, so report the cause once.
        changed = ["status"]
        if new["status"] != 200:
            return changed
    else:
        changed = []
    if new.get("redirect_to") != old.get("redirect_to") and new["status"] != 200:
        changed.append("redirect_to")
    elif new.get("redirect_end") != old.get("redirect_end", new.get("redirect_end")) and new["status"] != 200:
        changed.append("redirect_end")
    if new.get("rules") is not None and old.get("rules") is not None and robots_entries(new["rules"]) != robots_entries(old["rules"]):
        changed.append("rules")
    if new["status"] == 200:
        for field in CONTENT_FIELDS:
            if field not in old or field not in new:
                continue
            if field in AMOUNTS:
                was, is_now = old[field], new[field]
                enough = is_now == 0 or was - is_now >= (20 if field == "words" else 3)  # 2 links to 1 is normal editing
                if is_now < was and enough and is_now <= was * (100 - drop_percent) / 100:
                    changed.append(field)
            elif field == "schema_unseen":  # an alert when one more value is wrong or right, not when a wrong value changes
                lost_type = "schema_types" in changed and len(new[field]) <= len(old[field])  # reported as Schema types
                if names_only(new[field]) != names_only(old[field]) and not lost_type:
                    changed.append(field)
            elif field == "outline":  # a new or renamed heading is already reported as Subheadings
                if "headings" not in changed and new[field] != old[field]:
                    changed.append(field)
            elif field in ("nofollow", "link_texts"):  # only links that were there before; a new link is reported as a link
                both = [link for link in new["links"] if link in old["links"]]
                state = lambda record: [x for x in record[field] if x in both or x.split(": ", 1)[0] in both]
                if squeeze(state(new)) != squeeze(state(old)):
                    changed.append(field)
            elif squeeze(new[field]) != squeeze(old[field]):
                changed.append(field)
    return changed


### ERRORS THAT CAN PASS
### What: no answer, 429 and 5xx. They get one more reading than other changes.
### Why:  a server often fails for a few seconds. A 404 is different: it is a clear answer.
def is_error(record):
    end = re.match(r"(no answer|429|5\d\d) after", record.get("redirect_end", ""))
    return record["status"] == 0 or record["status"] == 429 or record["status"] >= 500 or bool(end)


### HOW SERIOUS IT IS
### CRITICAL:  the page can leave Google or cannot be used (error, noindex, redirect, wrong canonical, robots.txt).
### IMPORTANT: it can change rankings or clicks (title, H1, hidden content, follow rules, broken links).
### NOTICE:    good to know soon (new page, FAQ, schema, hreflang).
def closed_for(rules):
    """The crawlers that may not index the page, "" is everybody: "index, follow | googlebot: noindex" gives googlebot."""
    found = {re.fullmatch(r"(?:([a-z][\w-]*): )?noindex\b.*", part) for part in str(rules).split(" | ")}
    return {match.group(1) or "" for match in found if match}


def level_of(field, url, old, new):
    if field == "status":
        return "CRITICAL" if new != 200 else "IMPORTANT"
    if field in ("robots_meta", "x_robots_tag"):
        return "CRITICAL" if "" not in closed_for(old) and closed_for(new) - closed_for(old) else "IMPORTANT"
    if field == "canonical":
        return "CRITICAL" if new != full_url(url, url) else "IMPORTANT"
    if field == "in_sitemap":
        return "IMPORTANT" if new == "no" else "NOTICE"  # for a live page, see sitemap_and_status for the rest
    if field == "rules":  # a new ban or a lost permission can stop crawling, the rest cannot
        return "CRITICAL" if "Disallow: /" in str(new) or ": Allow:" in str(old) else "IMPORTANT"
    if field == "redirect_end":
        return "IMPORTANT" if str(new).startswith("200") else "CRITICAL"
    if field in ("words", "redirect_to"):
        return "CRITICAL"
    if field == "refresh":
        return "IMPORTANT" if new == "(none)" else "CRITICAL"
    if field in LOG_ONLY:
        return "LOG"
    return "NOTICE" if field in ("outside", "schema_types", "hreflang", "faq", "faq_schema", "schema_unseen") else "IMPORTANT"


### OLD AND NEW VALUE
### What: index rules and the viewport are compared by meaning, but the alert shows what the site really sent:
###       "(no header)" and "noindex", not "index, follow" and "noindex, follow".
### Why:  "index,follow" and "index, follow" are the same rule, so that is not a change. But a person who looks
###       for the mistake must find the same words on the site.
def show(field, value, record):
    if field in ("robots_meta", "x_robots_tag", "viewport"):
        return record.get("sent", {}).get(field) or str(value)
    if field == "status":
        if value == 0:
            return "no answer"
        return f"{value} -> {record['redirect_to']}" if record.get("redirect_to") else str(value)
    if field in AMOUNTS:
        return f"{value} {AMOUNTS[field]}"
    if isinstance(value, list):
        return "\n".join(value) or "(none)"
    return str(value)


def make_alert(url, field, old_record, new_record, note=""):
    old, new = old_record.get(field), new_record.get(field)
    if field == "rules":
        old, new = robots_entries(old), robots_entries(new)
    if isinstance(old, list) and isinstance(new, list):  # show only the lines that differ
        old_record, new_record = dict(old_record), dict(new_record)
        was, now_is = squeeze(old), squeeze(new)
        old, new = [x for x in old if squeeze(x) not in now_is], [x for x in new if squeeze(x) not in was]
    return {"detected": now(), "level": level_of(field, url, old, new), "url": url,
            "field": FIELDS[field][0], "old": show(field, old, old_record),
            "new": show(field, new, new_record), "why": FIELDS[field][1], "note": note}


### ADVICE
### What: a short note that saves the reader a look at the page.
### Why:  the change alone does not say if the new value is good: a title can be too long or used twice, a
###       canonical can point to an error, a redirect can be a chain.
def advice(field, url, old, record, pages):
    notes, new = [], record.get(field)
    if field in AMOUNTS:
        lost = [t.strip() for f in ("text", "offers", "headings") for line in old.get(f, []) if line not in record[f] for t in line.split("|")]
        moved = [t for t in lost if len(t) > 11 and "".join(t.split()) in record["_script_text"]]
        fresh = [x for x in record["scripts"] if x not in old.get("scripts", record["scripts"])]
        if moved:
            notes.append(f'The missing text is now only inside JavaScript, for example "{moved[0][:60]}".')
        elif fresh:
            notes.append(f"There is a new script file, so the content may now load with JavaScript: {fresh[0]}.")
    if field == "title":
        if len(new) > 60:
            notes.append(f"{len(new)} characters, Google may cut it after about 60.")
        same = [u for u, p in pages.items() if u != url and p["status"] == 200 and p.get("title") == new]
        if same:
            notes.append(f"{same[0]} has the same title.")
    if field == "h1" and " | " in new:
        notes.append(f"The page has {len(new.split(' | '))} H1 headings.")
    if field == "canonical" and pages.get(new, {}).get("status", 200) != 200:
        notes.append(f"The canonical points to a page that answers {pages[new]['status']}.")
    if field in ("canonical", "hreflang") and record["hreflang"] != "(none)" and record["canonical"] not in record["hreflang"].replace(",", "").split():
        notes.append("Hreflang does not name the canonical address, so the two disagree.")
    if field in ("robots_meta", "x_robots_tag") and closed_for(new) and old["in_sitemap"] == "yes":
        notes.append("The page is still in the sitemap.")
    if field in ("robots_meta", "x_robots_tag"):
        other = "x_robots_tag" if field == "robots_meta" else "robots_meta"
        if "" in closed_for(record[other]):
            notes.append(f"The {FIELDS[other][0]} says noindex, and the stricter rule counts.")
        elif "" in closed_for(new) and {"index", "all"} & {word.strip() for word in record["sent"][other].lower().split(",")}:
            notes.append(f"The {FIELDS[other][0]} still says index, but the stricter rule counts.")
    if field == "status" and is_error(record) and record.get("_error"):
        notes.append(record["_error"])
    if field in ("status", "redirect_to") and record.get("redirect_end"):
        notes.append(f"The redirect ends with {record['redirect_end']}.")
    return " ".join(notes)


def index_rules(record):
    """The robots meta tag, plus the header if there is one: noindex in one of them is enough."""
    header = record["sent"]["x_robots_tag"]
    return record["sent"]["robots_meta"] + ("" if header == "(no header)" else f", X-Robots-Tag: {header}")


### SITEMAP AND STATUS TOGETHER
### What: a page that is deleted and removed from the sitemap is one alert with a note.
### Why:  that is one clean change. The real problem is a page that is gone and still in the sitemap, because
###       then the site itself sends Google to an error.
def sitemap_and_status(url, old, status_alert, was_moved, place):
    """Adds the sitemap to the note of the status alert, or returns an alert of its own."""
    works = old["status"] == 200
    bad = "" if works else ("The sitemap still sends Google to a redirect." if 300 <= old["status"] < 400
                            else "The sitemap still sends Google to this error.")
    if status_alert and works:  # a deleted page came back; from now on 200 is normal, so a new deletion is a new alert
        status_alert["note"] = join("The page works again.", status_alert["note"])
        if place == "no" and not was_moved:
            status_alert["note"] = join(status_alert["note"], "It is not in the sitemap.")
    if not was_moved:
        if status_alert and not works:
            status_alert["note"] = join(status_alert["note"], f"Still in the sitemap. {bad}" if place == "yes" else "It is not in the sitemap.")
        return None
    if status_alert and works == (place == "yes"):
        status_alert["note"] = join(status_alert["note"], "Also back in the sitemap." if works else "Also removed from the sitemap.")
        return None
    alert = make_alert(url, "in_sitemap", {"in_sitemap": "no" if place == "yes" else "yes"}, {"in_sitemap": place},
                       f"The page itself answers {show('status', old['status'], old)}.")
    if not works:
        alert["level"] = "CRITICAL" if place == "yes" else "NOTICE"
        alert["note"] += f" {bad}" if place == "yes" else " It is right that it is no longer in the sitemap."
    return alert


### ONE CHECK
### What: sitemap, pages, comparison, second reading, email. The numbers 1 to 5 in run() show the order.
### Why:  the last confirmed state is kept in a file, so a check can be late or skipped and the next one
###       still finds the change.

class Monitor:
    def __init__(self, settings):
        self.settings = settings
        self.dir = settings["data_dir"]
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.dir / "state.json"
        self.state = (json.loads(self.state_file.read_text(encoding="utf-8")) if self.state_file.exists()
                      else {"site": settings["site_url"], "pages": {}, "robots_txt": None,
                            "problems": {}, "unsent": []})
        if self.state["site"] != settings["site_url"]:
            sys.exit("The data folder belongs to another site. Set a new data_dir for this one.")
        self.fetcher = Fetcher(settings)
        parts = urlsplit(settings["site_url"])  # the site can also be a folder: https://example.com/copy/
        self.origin, self.folder = f"{parts.scheme}://{parts.netloc}", parts.path

    def log(self, text):
        line = f"{now()}  {text}"
        print(line, flush=True)
        with (self.dir / "monitor.log").open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    def save(self):
        """Write to a side file first, so a crash can never leave a half-written state."""
        side = self.state_file.with_suffix(".tmp")
        side.write_text(json.dumps(self.state, indent=1, ensure_ascii=False), encoding="utf-8")
        side.replace(self.state_file)

    ### SECOND READING
    ### What: waits and opens the page again. A change counts only if both readings give the same new value.
    ###       For the amount of text, links and rows both readings must show the loss.
    ### Why:  this is the main protection from false alarms, for example during a release.
    def confirm(self, url, old, first, read):
        """Read again. Only fields with the same new value both times count."""
        percent = self.settings["content_drop_percent"]
        second = read()
        if is_error(first) or is_error(second):
            time.sleep(self.settings["error_wait_seconds"])
            third = read()
            if is_error(first) and not is_error(third):
                self.log(f"NOT CONFIRMED  {url}  short error ({show('status', first['status'], first)}), page works again, no alert")
            first, second = second, third
        kept = []
        differed = differences(old, first, percent)
        for field in differences(old, second, percent):
            same = (names_only(first.get(field, [])) == names_only(second[field]) if field == "schema_unseen"  # the wrong value itself can move
                    else field in AMOUNTS or squeeze(first.get(field)) == squeeze(second.get(field)))
            if field in differed and same:
                kept.append(field)
        targets = [str(r.get("redirect_to")) for r in (first, second)]
        if "status" in kept and targets[0] != targets[1]:  # the redirect is real, its target is not stable yet
            second = {**second, "redirect_to": " or ".join(targets)}
        for field in differed:
            if field not in kept:
                self.log(f"NOT CONFIRMED  {url}  {FIELDS[field][0]}: second reading did not agree, no alert")
        return kept, second

    def problem(self, key, text, alerts, works="works", note=""):
        """One alert when a site-wide problem starts and one when it ends."""
        known, since = self.state["problems"].get(key), self.state.setdefault("problems_since", {})
        if text:
            self.state["problems"][key] = text  # the newest answer is the old value when the problem ends
        if text and not known:
            since[key] = now()
            alerts.append({"detected": now(), "level": "CRITICAL", "url": key, "field": "Availability",
                           "old": works, "new": text, "why": "Google cannot read it either.", "note": note})
        elif known and not text:
            del self.state["problems"][key]
            started = since.pop(key, None)
            alerts.append({"detected": now(), "level": "IMPORTANT", "url": key, "field": "Availability",
                           "old": known, "new": works, "why": "The problem is over.", "note": f"It was first seen at {started}." if started else ""})

    def run(self):
        started, s, pages = time.monotonic(), self.settings, self.state["pages"]
        first_run, alerts, logged = not pages, [], []

        # 1. The sitemap. If it cannot be read, the last good list is kept.
        listed, problem = read_sitemap(self.fetcher, s["sitemap_url"])
        if problem:
            time.sleep(s["confirm_wait_seconds"])
            listed, problem = read_sitemap(self.fetcher, s["sitemap_url"])
        if problem and first_run:
            self.log(f"STOPPED  first check needs a working sitemap: {problem}")
            return False
        if problem:
            self.log(f"SITEMAP PROBLEM  {problem}; the last good list is used")
            listed = {u: p.get("lastmod", MISSING) for u, p in pages.items() if p["in_sitemap"] == "yes"}

        # 2. Every page in the sitemap, plus pages that used to be in it.
        found = {url: read_page(self.fetcher, url) for url in dict.fromkeys(list(listed) + list(pages))}
        robots = read_robots_txt(self.fetcher, self.origin + "/")

        # 3. If most pages fail at once, it is one problem and not dozens.
        def down():
            return len([1 for r in found.values() if is_error(r)]) > len(found) / 2
        if down():
            time.sleep(s["error_wait_seconds"])
            if problem:  # the sitemap was down together with the pages: it can work again by now
                again, problem = read_sitemap(self.fetcher, s["sitemap_url"])
                listed = listed if problem else again
            found = {url: read_page(self.fetcher, url) for url in dict.fromkeys(list(listed) + list(found))}
        if down():
            text = answers(found.values())
            reasons = [r for r in found.values() if is_error(r) and r.get("_error")]
            reasons = [r for r in reasons if r["status"]] or reasons  # an error page tells more than no answer
            reason = Counter(r["_error"] for r in reasons).most_common(1)[0][0] if reasons else ""
            self.log(f"{'STOPPED  first check needs a working site' if first_run else 'SITE DOWN'}  {text}. {reason}".rstrip())
            if first_run:
                return False
            self.problem(s["site_url"], text, alerts, answers(pages.values()), reason)
            return self.finish(alerts, logged, len(found), started)
        self.problem(s["site_url"], None, alerts, answers(found.values()))
        self.problem(s["sitemap_url"], problem, alerts)

        outside = self.read_outside(found)

        # 4. Compare with the last confirmed state and read suspicious pages again.
        percent = s["content_drop_percent"]
        suspects = [u for u in found if u in pages and differences(pages[u], found[u], percent)]
        moved = {u for u in found if u in pages and (pages[u]["in_sitemap"] == "yes") != (u in listed)}
        new = [u for u in found if u not in pages]
        old_robots = self.state["robots_txt"]
        robots_differs = old_robots and differences(old_robots, robots, percent)
        if not first_run and (suspects or moved or new or robots_differs):
            time.sleep(s["confirm_wait_seconds"])
        if not first_run and (moved or new):
            again, trouble = read_sitemap(self.fetcher, s["sitemap_url"])
            if trouble:
                again = listed
                moved, new = set(), []
            moved = {u for u in moved if (u in again) == (u in listed)}
            new = [u for u in new if u in again]

        for url, record in found.items():
            place = "yes" if url in listed else "no"
            if first_run:
                if is_error(record):  # do not save a short error as the normal state
                    time.sleep(s["error_wait_seconds"])
                    record = read_page(self.fetcher, url)
                pages[url] = {**to_save(record), "in_sitemap": "yes", "lastmod": listed[url], "first_seen": now()}
                if record["status"] != 200:
                    self.log(f"ALREADY A PROBLEM  {url} is in the sitemap and answers {show('status', record['status'], record)}")
                elif "" in closed_for(record["robots_meta"]) | closed_for(record["x_robots_tag"]):
                    self.log(f"ALREADY A PROBLEM  {url} is in the sitemap, but it may not be indexed ({index_rules(record)})")
                self.already_wrong(url, record)
                continue
            if url not in pages:
                if url in new:
                    if record["status"] != 200:  # a short error is not the normal state of a new page
                        time.sleep(s["error_wait_seconds"] if is_error(record) else 0)
                        record = read_page(self.fetcher, url)
                    pages[url] = {**to_save(record), "in_sitemap": "yes", "lastmod": listed[url], "first_seen": now()}
                    note = f"Page answers {show('status', record['status'], record)}"
                    note += f", robots: {index_rules(record)}, title: {record['title']}" if record["status"] == 200 else ""
                    alert = make_alert(url, "in_sitemap", {"in_sitemap": "no"}, {"in_sitemap": "yes"}, note)
                    if record["status"] != 200:
                        alert["level"] = "CRITICAL"  # the sitemap sends Google to an address that does not work
                    alerts.append(alert)
                continue
            old, fields = pages[url], []
            if url in suspects:
                fields, record = self.confirm(url, old, record, lambda u=url: read_page(self.fetcher, u))
                known = {**old, "in_sitemap": place if url in moved else old["in_sitemap"]}
                gone = [f for f in AMOUNTS if f in fields]
                for field in fields:
                    if field in gone[1:] or (field == "schema_unseen" and "words" in gone):
                        continue  # the same content left the page: one alert, the rest is in its note
                    alert = make_alert(url, field, old, record, advice(field, url, known, record, pages))
                    if field in gone:
                        more = [f"{old[f]} -> {show(f, record[f], record)}" for f in gone[1:]]
                        alert["note"] = join(alert["note"], f"Also: {', '.join(more)}." if more else "")
                    (logged if field in LOG_ONLY else alerts).append(alert)
                if {"status", "redirect_to", "redirect_end"} & set(fields):
                    for k in ("status", "redirect_to", "redirect_end"):
                        old.pop(k, None)
                        old.update({k: record[k]} if k in record else {})
                still = differences(old, record, percent)
                quiet = [f for f, main in (("outline", "headings"), ("nofollow", "links"), ("link_texts", "links")) if main in fields and f not in still]
                old.update({f: record[f] for f in fields + quiet if f in record})
                if "schema_types" in fields and len(record.get("schema_unseen", "-")) <= len(old.get("schema_unseen", [])):  # a lost type takes its data with it
                    old["schema_unseen"] = record["schema_unseen"]
            if record["status"] == 200:  # compare with the fullest version (seen in two checks), so a slow loss is seen too
                last = old.get("last_amounts", {})
                old.update({f: record[f] if f in fields or f not in old else max(old[f], min(record[f], last.get(f, 0))) for f in AMOUNTS})
                old["last_amounts"] = {f: record[f] for f in AMOUNTS}
            if "redirect_end" in record and record["status"] == old["status"]:
                old.setdefault("redirect_end", record["redirect_end"])
            if "schema_unseen" not in old:
                self.already_wrong(url, record)
            elif record["status"] == 200 and names_only(record["schema_unseen"]) == names_only(old["schema_unseen"]):
                old["schema_unseen"] = record["schema_unseen"]  # the same data is wrong, only its value is newer
            for field in CONTENT_FIELDS:  # a page that never answered 200 before, or a new kind of check
                if field in record:
                    old.setdefault(field, record[field])
            for field, text in record.get("sent", {}).items():  # the same meaning in other words: the next alert shows the newest words
                if squeeze(old[field]) == squeeze(record[field]):
                    old.setdefault("sent", {})[field] = text
            if url in listed:
                if url in moved:
                    old["lastmod"] = listed[url]
                if old.setdefault("lastmod", listed[url]) != listed[url]:
                    logged.append(make_alert(url, "lastmod", old, {"lastmod": listed[url]}, LASTMOD_BACK if is_older(listed[url], old["lastmod"]) else ""))
                old["lastmod"] = listed[url]
            if url in moved:
                old["in_sitemap"] = place
            status_alert = next((a for a in alerts if a["url"] == url and a["field"] == FIELDS["status"][0]), None)
            alert = sitemap_and_status(url, old, status_alert, url in moved, old["in_sitemap"])
            if alert:
                alerts.append(alert)

        self.add_outside(outside, found, first_run, alerts)

        # 5. robots.txt. The rules are compared, comments are not.
        robots_url = self.origin + "/robots.txt"
        if not old_robots:
            self.state["robots_txt"] = None if is_error(robots) else robots
        elif robots_differs:
            fields, record = self.confirm(robots_url, old_robots, robots,
                                          lambda: read_robots_txt(self.fetcher, self.origin + "/"))
            for field in fields:
                alerts.append(make_alert(robots_url, field, old_robots, record))
                old_robots[field] = record[field]
            if "status" in fields and "rules" in record:  # first rules after an error: compare with them from now on
                old_robots.setdefault("rules", record["rules"])

        self.check_links(found, alerts, logged)
        self.check_addresses(alerts)
        if first_run:
            self.log(f"BASELINE  {len(pages)} pages saved as the starting point, no alerts on the first check")
        return self.finish(alerts, logged, len(found), started)

    def already_wrong(self, url, record):
        """A mistake that was there before the monitor is not a change, but it must not stay hidden: it goes to the log."""
        wrong = [x for x in record.get("schema_unseen", []) if not x.endswith("(number)")]
        if wrong:
            self.log(f"ALREADY A PROBLEM  {url} has schema data that is not on the page: {'; '.join(wrong)[:200]}")

    ### PAGES OUTSIDE THE SITEMAP
    ### What: opens every internal link that is not in the sitemap, and every address that a page only names in its
    ###       canonical, hreflang, og:url or schema. If it is a page, it is watched like the others.
    ### Why:  a sitemap can be incomplete, and a page that nobody listed or linked can still be in Google.
    def read_outside(self, found):
        site, waiting, outside = self.origin, list(found.values()), {}
        while waiting:
            record = waiting.pop(0)
            for target in dict.fromkeys(record.get("links", []) + mentioned(record, site)):
                url = site + target
                same_kind = [u for u in outside if ("?" in u) == ("?" in url)]  # filters like ?color=1 must not take the place of pages
                if target.startswith(self.folder) and url not in found and url not in outside and len(same_kind) < self.settings["max_pages_outside_sitemap"]:
                    outside[url] = read_page(self.fetcher, url)
                    waiting.append(outside[url])  # it can link to more pages
        self.opened = {url: end_of(record) for url, record in outside.items()}
        return outside

    def add_outside(self, outside, found, first_run, alerts):
        pages, site = self.state["pages"], self.origin
        silent, waited = first_run or not self.state.get("outside_checked"), False
        for url, record in outside.items():
            path, live = url[len(site):], [p for p in pages.values() if p["status"] == 200]
            linked = any(path in p.get("links", []) for p in live)
            if record["status"] != 200 or not record["_html"] or "?" in url or not (linked or any(path in mentioned(p, site) for p in live)):
                continue
            if not silent:  # second reading, like for every other change
                time.sleep(0 if waited else self.settings["confirm_wait_seconds"])
                waited, record = True, read_page(self.fetcher, url)
                if record["status"] != 200:
                    continue
            found[url] = record
            pages[url] = {**to_save(record), "in_sitemap": "no", "lastmod": MISSING, "first_seen": now()}
            if silent:
                self.log(f"OUTSIDE THE SITEMAP  {url} is {'linked' if linked else 'named in the code of another page'}, so it is watched too ({index_rules(record)})")
            else:
                alerts.append(make_alert(url, "outside", {"outside": "not linked"}, {"outside": f"200, {index_rules(record)}"},
                                         f"Title: {record['title']}." + ("" if linked else " No page links to it (orphan), it is only named in a canonical, hreflang, og:url or schema.")))
        self.state["outside_checked"] = True

    ### BROKEN LINKS AND BUTTONS
    ### What: opens every internal link, button link and search form once, and checks "#place" links in the page.
    ### Why:  a deleted page is worse when other pages still link to it. The alert shows how many do.
    def check_links(self, found, alerts, logged):
        """Opens every internal link and form target once, however many pages use it."""
        site, linked, broken, redirected = self.origin, {}, {}, {}
        before, pages, wait = self.state.get("broken_links"), self.state["pages"], self.settings["confirm_wait_seconds"]
        for url in found:  # links come from the confirmed state, so one failed reading does not hide them
            for target in pages.get(url, {}).get("links", []) if pages.get(url, {}).get("status") == 200 else []:
                if target.startswith("/"):
                    linked.setdefault(target, []).append(url)
        for target, sources in linked.items():
            url = site + target
            if url in pages:
                status, steps = end_of(pages[url])
            else:
                status, steps = self.opened[url] if url in self.opened else follow(self.fetcher, url)[:2]
            fails = lambda code: code == 0 or code >= 400
            if fails(status) and url not in pages and url not in (before or {}):  # new: read it again first
                time.sleep(wait)
                status, steps, _ = follow(self.fetcher, url)
                if is_error({"status": status}):
                    time.sleep(self.settings["error_wait_seconds"])
                    status, steps, _ = follow(self.fetcher, url)
            if fails(status):
                broken[url] = [steps_text(status, steps) if steps else str(status or "no answer"), len(sources)]
            elif steps:
                redirected[url] = [steps_text(status, steps), len(sources)]
        for url, record in found.items():
            anchors, known = record.get("dead_anchors"), [b[len(url):] for b in before or {} if b.startswith(url + "#")]
            if anchors is None:  # the page did not answer this time
                anchors = known if pages.get(url, {}).get("status") == 200 else []
            elif before is not None and set(anchors) - set(known):  # new: read the page again first
                time.sleep(wait)
                again = read_page(self.fetcher, url).get("dead_anchors", [])
                anchors = [x for x in anchors if x in known or x in again]
            for anchor in anchors:
                broken[url + anchor] = ["no such place on the page", 1]
        self.state["broken_links"] = broken
        for url, (answer, count) in redirected.items():
            if url not in self.state.get("redirected_links", {}):
                logged.append({**make_alert(url, "redirected", {"redirected": "direct or not linked"}, {"redirected": answer}),
                               "note": f"{count} page(s) link to it"})
        self.state["redirected_links"] = redirected
        # pages that no other page links to
        lonely = [u for u, p in pages.items() if p["status"] == 200 and p["in_sitemap"] == "yes" and u != self.settings["site_url"]
                  and not set(linked.get(u[len(site):], [])) - {u}]
        fresh = [u for u in lonely if u not in self.state.get("lonely", lonely)]
        for alert in alerts:
            if alert["url"] in fresh and alert["field"] in (FIELDS["in_sitemap"][0], FIELDS["status"][0]):  # new or back
                alert["note"] = join(alert["note"].rstrip(".") + ".", "No other page links to it yet.")
                fresh.remove(alert["url"])
        if fresh:  # one removed block of links can leave many pages alone: still one alert
            alerts.append(make_alert(fresh[0] if len(fresh) == 1 else self.settings["site_url"], "orphan", {"orphan": "linked from other pages"},
                                     {"orphan": "no internal links" + ("" if len(fresh) == 1 else " to: " + ", ".join(u[len(site):] for u in fresh))}))
        self.state["lonely"] = lonely
        for url, (answer, count) in broken.items():
            note = f"{count} page(s) link to it"
            if before is None:
                self.log(f"ALREADY BROKEN  {url}  {answer}, {note}")
            elif url not in before:
                same = [a for a in alerts if a["url"] == url and a["field"] == FIELDS["status"][0]]
                if same:  # the page itself is already in this email
                    same[0]["note"] = f"{same[0]['note']} {note}.".strip()
                else:
                    alerts.append(make_alert(url, "broken", {"broken": "works or not linked"}, {"broken": answer}, note))
        for url, (answer, count) in (before or {}).items():
            if url not in broken:
                logged.append({**make_alert(url, "broken", {"broken": f"{answer}, linked from {count} page(s)"},
                                            {"broken": "fixed or no longer linked"}), "level": "LOG"})

    def check_addresses(self, alerts):
        """The answers of second addresses and of an unknown address must stay the same."""
        site, pages = self.settings["site_url"], self.state["pages"]
        known, answers = self.state.get("addresses", {}), address_rules(self.fetcher, self.settings["site_url"], pages)
        error = r"(.*\()?(no answer|429|5\d\d)"  # at the start, or at the end of the redirect
        answers, errors = {url: a for url, a in answers.items() if url in known or not re.match(error, a)}, []
        if any(url in known and known[url] != answer for url, answer in answers.items()):
            time.sleep(self.settings["confirm_wait_seconds"])
            again, failed = address_rules(self.fetcher, site, pages), self.state.get("address_errors", [])
            for url, answer in answers.items():
                if url not in known or known[url] == answer:
                    continue
                passing = re.match(error, answer) and url not in failed  # an error that can pass: wait for the next check
                errors += [url] if passing else []
                if again.get(url) != answer or passing:
                    answers[url] = known[url]
                    continue
                field = "not_found" if url == site + "this-page-does-not-exist" else "address"
                alerts.append(make_alert(url, field, {field: known[url]}, {field: answer}))
        self.state["addresses"], self.state["address_errors"] = {**known, **answers}, errors

    ### SAVING THE RESULT
    ### What: alerts, log and the new state go to files first, then the email is sent.
    ### Why:  if the mail server fails, the alert waits in the file and goes out with the next check.
    def finish(self, alerts, logged, checked, started):
        alerts.sort(key=lambda a: LEVELS[a["level"]])
        for a in alerts:
            self.log(f"ALERT {a['level']}  {a['url']}  {a['field']}: {a['old']!r} -> {a['new']!r}")
            with (self.dir / "alerts.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(a, ensure_ascii=False) + "\n")
        groups = {}
        for item in logged:  # the same edit on many pages is one line in the log
            groups.setdefault((item["field"], item["old"], item["new"]), []).append(item)
        for items in groups.values():
            entry = dict(items[0], pages=[i["url"] for i in items])
            more = f" and {len(items) - 1} more" if len(items) > 1 else ""
            self.log(f"LOGGED  {entry['url']}{more}  {entry['field']}: {entry['old'][:200]!r} -> {entry['new'][:200]!r}")
            with (self.dir / "logged.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.state["unsent"] += alerts
        self.state["last_check"] = now()
        self.save()  # saved before sending, so a mail problem cannot lose an alert
        self.deliver()
        seconds = round(time.monotonic() - started)
        with (self.dir / "runs.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"time": now(), "pages": checked, "alerts": len(alerts),
                                "requests": self.fetcher.count, "seconds": seconds}) + "\n")
        self.log(f"CHECK DONE  {checked} pages, {len(alerts)} alerts, {len(groups)} logged, {self.fetcher.count} requests, {seconds} s")
        self.fetcher.count = 0
        return True

    def keep_copy(self, folder, subject, body):
        """Every message is also kept as a text file, exactly as it was written."""
        name = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + ".txt"
        (self.dir / folder).mkdir(exist_ok=True)
        (self.dir / folder / name).write_text(f"Date: {now()}\nSubject: {subject}\n\n{body}", encoding="utf-8")
        return name

    def deliver(self):
        """Send everything that is waiting. If it fails, it stays in the queue for the next check."""
        waiting = self.state["unsent"]
        if not waiting:
            return
        subject, body = write_email(waiting, self.settings["site_url"])
        if not ((self.settings["smtp_host"] or self.settings["sendmail"]) and self.settings["recipients"]):
            self.log(f"EMAIL NOT SET UP  message saved to outbox/{self.keep_copy('outbox', subject, body)}")
        else:
            try:
                send_email(self.settings, subject, body)
            except Exception as error:
                self.log(f"EMAIL FAILED  {type(error).__name__}, will try again at the next check")
                return
            self.state["unsent"] = []
            self.save()  # first of all, so nothing after this line can send the same email twice
            self.log(f"EMAIL SENT  {subject}, copy in emails/{self.keep_copy('emails', subject, body)}")
        self.state["unsent"] = []
        self.save()


### EMAIL
### What: one email per check, the most serious change first. Each one has the URL, what changed, the old
###       and the new value, the time and the reason.
### Why:  ten changes in one release are one email, not ten.

LEVELS = {"CRITICAL": 0, "IMPORTANT": 1, "NOTICE": 2}


def write_email(alerts, site):
    groups = {}  # the same change on many pages, for example in the footer, is one alert with a list of pages
    for a in sorted(alerts, key=lambda a: LEVELS[a["level"]]):
        groups.setdefault((a["field"], a["old"], a["new"], a["note"]), []).append(a)
    top = next(iter(groups.values()))[0]
    path = urlsplit(top["url"]).path or "/"
    subject = f"[{top['level']}] {top['field']} changed on {path}"
    if top["field"] == "Availability" and len(top["new"]) < 60:
        subject += f": {top['new']}"
    if len(alerts) > 1:
        subject += f" and {len(alerts) - 1} more"
    blocks = []
    for same in groups.values():
        a = same[0]
        lines = [f"[{a['level']}] {a['field']}" + (f" on {len(same)} pages" if len(same) > 1 else ""),
                 "URL:      " + "\n          ".join(x["url"] for x in same), f"Old:      {a['old']}",
                 f"New:      {a['new']}", f"Detected: {a['detected']}", f"Why:      {a['why']}"]
        if a["note"]:
            lines.append(f"Note:     {a['note']}")
        blocks.append("\n".join(lines))
    return subject, f"{len(alerts)} change(s) on {site}\n\n" + "\n\n".join(blocks) + "\n"


def send_email(settings, subject, body):
    """The login is read from the environment and is never written in a file."""
    message = EmailMessage()
    message["Subject"], message["From"] = subject, settings["sender"]
    message["To"] = ", ".join(settings["recipients"])
    message.set_content(body)
    if settings["sendmail"]:
        subprocess.run([settings["sendmail"], "-t", "-i", "-f", settings["sender"]], input=message.as_bytes(), check=True, timeout=60)
        return
    port, secure = settings["smtp_port"], ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(settings["smtp_host"], port, timeout=30, context=secure)
    else:
        server = smtplib.SMTP(settings["smtp_host"], port, timeout=30)
        server.starttls(context=secure)
    with server:
        if os.environ.get("SMTP_USER"):
            server.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        server.send_message(message)


### START
### What: one check, or a check every N minutes. A locked file stops two checks from running together.
### Why:  two checks at once would send more than one request per second. The system releases the lock by
###       itself when the program ends, even after a crash.

def take_lock(path):
    """Returns the locked file, or None if another check holds it."""
    file = path.open("a")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return file
    except OSError:
        file.close()
        return None


def main():
    parser = argparse.ArgumentParser(description="SEO site monitor")
    parser.add_argument("--config", default=str(HERE / "config.json"))
    parser.add_argument("--site", metavar="URL", help="watch this site, also without a config file")
    parser.add_argument("--loop", type=float, metavar="MINUTES", help="repeat the check every MINUTES")
    parser.add_argument("--test-email", action="store_true")
    args = parser.parse_args()
    sys.stdout.reconfigure(errors="replace")  # old consoles cannot print every letter
    settings = load_settings(args.config, args.site)
    if args.test_email:
        if not settings["recipients"] or not (settings["smtp_host"] or settings["sendmail"]):
            sys.exit("Set recipients and smtp_host (or sendmail) in the config file first.")
        send_email(settings, "Test: the site monitor can send email", "This is only a test.\n")
        print("Test email sent.")
        return
    while True:
        begin = time.monotonic()
        settings["data_dir"].mkdir(parents=True, exist_ok=True)
        lock = take_lock(settings["data_dir"] / "running.lock")
        if not lock:
            print("Another check is still running, this one is skipped.")
        else:
            with lock:
                ok = Monitor(settings).run()
            if not ok and not args.loop:
                sys.exit(1)
        if not args.loop:
            break
        time.sleep(max(2, args.loop * 60 - (time.monotonic() - begin)))


if __name__ == "__main__":
    main()
