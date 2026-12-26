# SEO site monitor

Checks every page in a sitemap on a schedule and sends one email when something that matters for SEO changes. One Python file, no extra packages.

## Install

```
git clone https://github.com/Kenndovina/seo-site-monitor.git
cd seo-site-monitor
python monitor.py --site https://example.com/
```

It needs Python 3.9 or newer and nothing else. The first check saves the starting point, the next ones compare with it. For emails and other settings see the steps below.

## How to run it

1. Install Python 3.9 or newer. On a Mac and on Linux the command is `python3` instead of `python`.
   To only try it, one command is enough: `python monitor.py --site https://example.com/`. Without a config file no email is sent.
2. Copy `config.example.json` to `config.json`. Set `site_url`, `recipients`, `sender` and `smtp_host`.
3. Put the mailbox login in two environment variables: `SMTP_USER` and `SMTP_PASSWORD` (Windows: `setx SMTP_USER "name"` and then a new window; Mac and Linux: `export SMTP_USER="name"`). The login is never stored in a file.
4. Test the email: `python monitor.py --test-email`
5. Run one check: `python monitor.py`. The first check only saves the starting point.
6. Repeat it every 15 minutes, in one of two ways:
   - `python monitor.py --loop 15`
   - a scheduler, for example cron: `*/15 * * * * cd /path/to/site-monitor && python3 monitor.py`

To watch another copy of the site (another domain or a folder such as `https://example.com/copy/`), change `site_url` and set a new `data_dir`. Both the site and the recipients can also come from the environment: `MONITOR_SITE_URL` and `MONITOR_RECIPIENTS` (comma separated).

On a server with its own mail program, set `sendmail` (for example `/usr/sbin/sendmail`) instead of `smtp_host`; then no login is needed.

Without either of them, or without `recipients`, nothing is sent. The same message is saved in `data/outbox/`.

## What it checks and how often

Every 15 minutes, for every page in the sitemap, every page that used to be in it, and every page outside the sitemap that another page links to or names in its code:

| Check | Email |
|---|---|
| HTTP status, the target of a redirect, the number of steps and what is at the end | yes |
| Index and follow rules, from the robots meta tag and from the X-Robots-Tag header, each on its own. A rule for one crawler, such as `googlebot`, is kept apart | yes |
| Canonical URL | yes |
| In the sitemap or not | yes, together with the status of the page (see below) |
| Title and H1 | yes, with a note if the title is too long or already used on another page |
| Redirect inside the page: a `refresh` tag or header that opens another address | yes. The status is still 200, so the status alone would not show it |
| Hidden content: the H1, or half of the text or more, has `hidden`, `display: none` or `visibility: hidden` in the HTML | yes. A hidden menu or a small popup is normal and gives no alert |
| `nofollow` on links to pages of the same site | yes, when a link that was followed gets it, or loses it. A new link with `nofollow` is only logged as a link |
| Mobile viewport tag | yes, when it is removed or no longer fits a phone. Google indexes the mobile version |
| Pages outside the sitemap | yes, when a new one appears. It finds them through links, and also through addresses that are only in a canonical, hreflang, `og:url` or schema, so a page without any link can be found too. A sitemap can be incomplete |
| robots.txt rules | yes, for each crawler: `gptbot: Disallow: /`. One line can block a whole section or one search engine |
| Amount of text, if it falls by half or more | yes, if at least 20 words are gone: a page can answer 200 and still be almost empty. It is compared with the fullest version seen, so a slow loss is found too |
| Links and timetable rows in the HTML, if half or more is gone (at least 3, or all of them) | yes, this is how content that moves into JavaScript looks. The note says if the missing text was found inside a script |
| Second address of a page: with or without the last slash for one page from every section, and one `http` address | yes, if it stops redirecting. The same page at two addresses competes with itself |
| An address that does not exist | yes, if it stops answering 404 |
| Pages that lose their last internal link (orphan pages) | yes, they are hard to find and to rank |
| Broken internal links, button links and search forms | yes, once per broken address, with the number of pages that link to it |
| FAQ questions | yes, they bring long searches and are easy to quote in AI answers |
| FAQ schema matches the visible questions | yes, Google wants the marked-up questions to be visible |
| Data in the schema against the page: name, headline, FAQ answer, date, time, price, rating, phone and address | yes, when a value in the schema is not on the page any more. A date can be written in any usual way |
| Schema types | yes, a lost type can remove rich results |
| Hreflang | yes, it matters on a site with many languages |
| Meta description, subheadings and their level (H2 to H4), page text, FAQ answers, timetable, links, link texts, links that go through a redirect, buttons, schema values, script files, social tags, page language, last edit date in the sitemap (`lastmod`) | log only: normal editing, useful to look back when rankings move |

Why 15 minutes: a site can change several times a day, so a change is found soon and one that lasts only a short time is less likely to be missed. One check of a small site with 15 pages is about 30 requests and takes less than a minute. The monitor waits 1.2 seconds between requests, never less than 1.05 whatever the setting says, and names itself `SEO-Site-Monitor/1.0`.

## How it decides that something changed

1. It keeps only the fields above, never the full HTML.
2. It compares them with the last confirmed state.
3. If a value differs, it waits 60 seconds and reads the page again. Only a value that is the same both times becomes an alert.
4. An error (no answer, 429 or 5xx) gets a third reading 120 seconds later. New broken links are read again in the same way.
5. The new value becomes the confirmed state, so each change is reported once.

Index rules are compared by meaning, but the alert shows the exact words of the site, for example `(no header)` before and `noindex` now. So `index,follow` rewritten as `index, follow` sends nothing, and a real change can be found on the site by the same words. If the meta tag and the header disagree, the note says that the stricter rule counts.

One cause gives one alert: a page that turns into a 404 does not also report a missing title, and the same change on many pages is one block in the email with a list of the pages. If more than half of the pages fail together, that is one "site is down" alert with the answers (`503 on 14 of 14 pages`), the reason and the time to come back (`Retry-After`), if the error page gives them. The log repeats it at every check until the site works again. If the sitemap cannot be read, its pages are not reported as removed.

A deleted page and the sitemap are read together:

| What happened | Alert |
|---|---|
| Page is gone and also removed from the sitemap | one CRITICAL alert, with the sitemap in the note |
| Page is gone and still in the sitemap | one CRITICAL alert, the note says that the sitemap sends Google to an error |
| Page works but was removed from the sitemap | IMPORTANT |
| Page was gone before and is now removed from the sitemap | NOTICE, this is the right clean-up |

If an email fails, the alert stays in a queue and is sent with the next check.

## What it ignores on purpose

- Prices, seats, visitor counters, deals, the order of cards, build numbers and request ids. They change on every request. Which blocks and texts to skip is a setting (`ignore_classes`, `ignore_texts`, `hide_numbers`).
- The same tag written in another way: extra spaces, order of attributes, relative or full canonical, `index,follow` or `index, follow`, a new tag around the H1 text or inside it.
- A missing robots tag compared with `index, follow`. Google treats them the same.
- Comments and the order of rules in robots.txt. The rules found at the first check are the normal state.

## Known limits

- A change that appears and disappears between two checks is not seen.
- It reads the HTML the server sends. It does not run JavaScript or read CSS files, so it does not see a redirect made by a script or a text that is hidden only in a CSS file.
- It finds pages through the sitemap, links, canonical, hreflang, `og:url` and schema. A page that no other page names in any of these is not seen, because no crawler can list the files of a server. For those, compare with an export from the CMS, the server logs or Search Console. Addresses with a `?` are only checked as links.
- Pages are read one by one, so 1,000 pages take about 20 minutes. A bigger site needs groups of pages with different schedules.
- If the server stops in the short moment after an email is sent and before that is saved, the same email is sent once more. The other way round, an alert would be lost.
- If the monitor itself stops, nobody gets an email. The time of the last check in `data/monitor.log` shows it.
- For a page that redirects or answers with an error, only the status, the target and the end of the redirect are compared. Google does not index such a page, so its other tags do not matter.
- A form that sends data (`method="post"`) is noted but not opened, because that could create an order or a message.
- An internal link that redirects to a working page is only logged. One that ends in an error or a loop is an alert.

## Files

- `monitor.py`: the monitor
- `test_monitor.py`: 75 tests on a fake site with planned changes and constant noise. Run: `python test_monitor.py`
- `config.example.json`: the settings
- `data/monitor.log`: what happened in every check
- `data/alerts.jsonl`: every alert
- `data/emails/`: a copy of every email that was sent
- `data/logged.jsonl`: every edit that was logged and not emailed
- `data/state.json`: the last confirmed state
