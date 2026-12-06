#!/usr/bin/env python3
"""
Scrape concert listings from https://www.appalachianchamber.org/ and write an ICS file.

The site is built on Wix. Each concert is a repeater item laid out like this:

    <h2>Holiday Highlights</h2>
    <p>December 29, 2026 at 7:00:00 PM</p>
    <p>Zion Episcopal Church</p>
    <p>301 E Congress St, Charles Town, WV 25414, USA</p>
    <p>...description...</p>
    <p>$30 General Admission/$10 Students ...</p>
    <a href="https://buytickets.at/...">More Info & Tickets</a>

The scraper does not rely on Wix class names (they change). It reads the page's
headings, paragraphs and links in document order and anchors on the date line.

Pages scraped: the homepage, every internal page it links to (the Events menu
includes the Happy Retreat series, Winter Residency and the Summer Festival),
plus a few seed pages in case the menu changes. Archive pages are skipped.

Usage:
    python acmf_events.py                    # writes acmf.ics
    python acmf_events.py -o out.ics -v      # verbose
    python acmf_events.py --include-past     # keep concerts that already happened

Requires: requests, beautifulsoup4
"""

import argparse
import hashlib
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
BASE_URL = "https://www.appalachianchamber.org/"
ORGANIZATION = "Appalachian Chamber Music Festival"
CATEGORY = "Music & Film & State"
TZID = "America/New_York"
DEFAULT_DURATION = timedelta(hours=1)   # site: "Concerts will run approximately one hour"
REQUEST_DELAY = 1.0                     # seconds between page fetches
FOLD_LINES = False                      # RFC 5545 75-char folding; off so URLs stay intact

SEED_PATHS = [
    "",
    "happy-retreat",
    "winter-residency",
    "festivalvenues",
]
# Internal pages that never hold upcoming events (or hold old ones).
SKIP_PATTERNS = [
    r"past-events", r"20\d\d-winter-residency", r"donate", r"contact",
    r"termsandconditions", r"volunteer", r"advertise", r"board-of-trustees",
    r"staff", r"mission", r"press", r"blank",
]
# The current Summer Festival page has a year in its slug; always include the
# current and next year's versions in case the menu link is missing.
for _y in (datetime.now().year, datetime.now().year + 1):
    SEED_PATHS.append(f"{_y}-summer-festival")

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/124.0 Safari/537.36"),
    "Accept-Language": "en-US,en;q=0.9",
}

MONTHS = ("January|February|March|April|May|June|July|August|September|"
          "October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|"
          "Oct|Nov|Dec")
# "December 28, 2026 at 2:00:00 PM"  /  "Dec 28, 2026, 2:00 PM"  /  "December 28, 2026"
DATE_RE = re.compile(
    rf"^\s*(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*,?\s+)?"
    rf"(?P<month>{MONTHS})\.?\s+(?P<day>\d{{1,2}}),?\s+(?P<year>\d{{4}})"
    rf"(?:\s*(?:at|,|@|-|–)?\s*(?P<hour>\d{{1,2}})(?::(?P<min>\d{{2}}))?(?::\d{{2}})?\s*"
    rf"(?P<ampm>[AaPp]\.?[Mm]\.?))?\s*$"
)
ADDRESS_RE = re.compile(r"\b(WV|VA|MD|PA|USA|West Virginia)\b|\d{5}")
PRICE_RE = re.compile(r"\$\d|\bfree\b", re.I)


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------
def fetch(session, url, verbose=False):
    try:
        r = session.get(url, headers=HEADERS, timeout=30)
    except requests.RequestException as e:
        print(f"  ! {url}: {e}", file=sys.stderr)
        return None
    if r.status_code != 200:
        if verbose:
            print(f"  ! {url}: HTTP {r.status_code}", file=sys.stderr)
        return None
    return r.text


def internal_links(html, base):
    soup = BeautifulSoup(html, "html.parser")
    host = urlparse(BASE_URL).netloc
    out = []
    for a in soup.find_all("a", href=True):
        href = urljoin(base, a["href"]).split("#")[0].split("?")[0].rstrip("/")
        p = urlparse(href)
        if p.netloc != host:
            continue
        path = p.path.strip("/")
        # One level deep only: series detail pages (/happy-retreat/<slug>)
        # repeat what the listing page already shows.
        if "/" in path:
            continue
        if any(re.search(pat, path) for pat in SKIP_PATTERNS):
            continue
        out.append(href)
    return out


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------
def clean(text):
    text = text.replace("\u200b", "").replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def page_blocks(html):
    """Return headings, paragraphs and links in document order."""
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript", "svg", "header", "footer", "nav"]):
        t.decompose()
    blocks = []
    tags = ["h1", "h2", "h3", "h4", "h5", "h6", "p", "a", "li"]
    for el in soup.find_all(tags):
        if el.name == "a":
            if el.get("href"):
                blocks.append({"kind": "a", "text": clean(el.get_text(" ")),
                               "href": el["href"]})
            continue
        if el.name == "li" and el.find(["p", "h1", "h2", "h3", "h4", "h5", "h6"]):
            continue  # container, its children are handled separately
        # Skip a block nested in another text block (avoid double counting).
        if el.find_parent(["p", "h1", "h2", "h3", "h4", "h5", "h6"]):
            continue
        text = clean(el.get_text("\n"))
        if text:
            kind = "h" if el.name.startswith("h") else "p"
            blocks.append({"kind": kind, "text": text})
    return blocks


def parse_date(text):
    m = DATE_RE.match(text.replace("\n", " "))
    if not m:
        return None
    month = m["month"][:3].title()
    try:
        day = datetime.strptime(f"{month} {m['day']} {m['year']}", "%b %d %Y")
    except ValueError:
        return None
    if m["hour"]:
        hour = int(m["hour"]) % 12
        if m["ampm"].lower().startswith("p"):
            hour += 12
        return day.replace(hour=hour, minute=int(m["min"] or 0)), False
    return day, True   # all-day


def parse_events(html, page_url):
    blocks = page_blocks(html)
    date_idx = [i for i, b in enumerate(blocks)
                if b["kind"] in ("p", "h") and parse_date(b["text"])]

    # Title of each event: closest heading (or text) above its date line.
    title_idx = []
    for n, i in enumerate(date_idx):
        floor = date_idx[n - 1] if n else -1
        t = None
        for j in range(i - 1, floor, -1):
            if blocks[j]["kind"] == "h":
                t = j
                break
        if t is None:
            for j in range(i - 1, floor, -1):
                if blocks[j]["kind"] == "p":
                    t = j
                    break
        title_idx.append(t)

    events = []
    for n, i in enumerate(date_idx):
        if title_idx[n] is None:
            continue
        start, all_day = parse_date(blocks[i]["text"])
        title = blocks[title_idx[n]]["text"].replace("\n", " ")
        end = (title_idx[n + 1] if n + 1 < len(date_idx) and title_idx[n + 1]
               else len(blocks))
        body = blocks[i + 1:end]

        texts = [b["text"] for b in body if b["kind"] in ("p", "h")]
        links = [b for b in body if b["kind"] == "a"]

        venue = address = None
        if texts and not PRICE_RE.search(texts[0]) and len(texts[0]) < 100:
            venue = texts.pop(0)
            if texts and ADDRESS_RE.search(texts[0]) and len(texts[0]) < 120:
                address = texts.pop(0)
        elif venue is None and ADDRESS_RE.search(texts[0] if texts else ""):
            address = texts.pop(0)

        price = next((t for t in texts if PRICE_RE.search(t) and len(t) < 160), None)
        desc = [t for t in texts if t != price]

        url = None
        for a in links:
            if re.search(r"ticket|more info|register|learn more", a["text"], re.I):
                url = urljoin(page_url, a["href"])
                break

        location = ", ".join(x for x in (venue, address) if x)
        description = "\n\n".join(desc)
        extras = []
        if price:
            extras.append(f"Tickets: {price}")
        if url:
            extras.append(f"More info & tickets: {url}")
        extras.append(f"Source: {page_url}")
        description = (description + "\n\n" + "\n".join(extras)).strip()

        events.append({
            "title": title, "start": start, "all_day": all_day,
            "location": location, "description": description,
            "url": url or page_url,
        })
    return events


# ---------------------------------------------------------------------------
# ICS output
# ---------------------------------------------------------------------------
VTIMEZONE = """BEGIN:VTIMEZONE
TZID:America/New_York
X-LIC-LOCATION:America/New_York
BEGIN:DAYLIGHT
TZOFFSETFROM:-0500
TZOFFSETTO:-0400
TZNAME:EDT
DTSTART:19700308T020000
RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU
END:DAYLIGHT
BEGIN:STANDARD
TZOFFSETFROM:-0400
TZOFFSETTO:-0500
TZNAME:EST
DTSTART:19701101T020000
RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU
END:STANDARD
END:VTIMEZONE"""


def esc(s):
    return (s.replace("\\", "\\\\").replace(";", "\\;")
             .replace(",", "\\,").replace("\r\n", "\\n").replace("\n", "\\n"))


def fold(line):
    """Fold lines at 75 octets per RFC 5545."""
    out, cur = [], ""
    for ch in line:
        if len((cur + ch).encode("utf-8")) > 75:
            out.append(cur)
            cur = " " + ch
        else:
            cur += ch
    out.append(cur)
    return "\r\n".join(out)


def build_ics(events):
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//shepherdstownevents//ACMF scraper//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{esc(ORGANIZATION)}",
        f"X-WR-TIMEZONE:{TZID}",
    ]
    lines += VTIMEZONE.split("\n")
    for ev in events:
        uid_src = f"{ev['title']}|{ev['start'].isoformat()}"
        uid = hashlib.sha1(uid_src.encode()).hexdigest()[:16] + "@appalachianchamber.org"
        lines += ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{now}"]
        if ev["all_day"]:
            d = ev["start"].strftime("%Y%m%d")
            d2 = (ev["start"] + timedelta(days=1)).strftime("%Y%m%d")
            lines += [f"DTSTART;VALUE=DATE:{d}", f"DTEND;VALUE=DATE:{d2}"]
        else:
            lines += [
                f"DTSTART;TZID={TZID}:{ev['start'].strftime('%Y%m%dT%H%M%S')}",
                f"DTEND;TZID={TZID}:"
                f"{(ev['start'] + DEFAULT_DURATION).strftime('%Y%m%dT%H%M%S')}",
            ]
        lines.append(f"SUMMARY:{esc(ev['title'])}")
        if ev["location"]:
            lines.append(f"LOCATION:{esc(ev['location'])}")
        if ev["description"]:
            lines.append(f"DESCRIPTION:{esc(ev['description'])}")
        lines.append(f"URL:{ev['url']}")
        lines.append(f"ORGANIZER;CN=\"{ORGANIZATION}\":{BASE_URL}")
        lines.append(f"X-ORGANIZATION:{esc(ORGANIZATION)}")
        # One category; escaping keeps "&" text intact (no commas to split on).
        lines.append(f"CATEGORIES:{esc(CATEGORY)}")
        lines.append(f"SOURCE:appalachianchamber.org/"),
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")

    # No line folding: some importers don't unfold continuation lines,
    # which splits URLs. Google, Apple and Outlook all accept long lines.
    out = (fold(l) for l in lines) if FOLD_LINES else lines
    return "\r\n".join(out) + "\r\n"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def scrape(verbose=False, include_past=False):
    session = requests.Session()
    queue = [urljoin(BASE_URL, p).rstrip("/") for p in SEED_PATHS]
    seen, events = set(), {}

    home = fetch(session, BASE_URL, verbose)
    if home:
        queue += internal_links(home, BASE_URL)

    for url in queue:
        key = url.rstrip("/").lower()
        if key in seen:
            continue
        seen.add(key)
        html = home if key == BASE_URL.rstrip("/").lower() and home else fetch(session, url, verbose)
        if url != BASE_URL.rstrip("/"):
            time.sleep(REQUEST_DELAY)
        if not html:
            continue
        found = parse_events(html, url)
        if verbose:
            print(f"  {url}: {len(found)} event(s)", file=sys.stderr)
        for ev in found:
            k = (re.sub(r"\W+", "", ev["title"].lower()), ev["start"])
            # Keep the copy with the longer description if a concert appears twice.
            if k not in events or len(ev["description"]) > len(events[k]["description"]):
                events[k] = ev

    result = sorted(events.values(), key=lambda e: e["start"])
    if not include_past:
        cutoff = datetime.now() - timedelta(days=1)
        result = [e for e in result if e["start"] >= cutoff]
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-o", "--output", default="acmf.ics")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--include-past", action="store_true")
    args = ap.parse_args()

    today = datetime.today()
    today_formatted = today.strftime("%Y%m%d")
    output_file = 'acmf_' + today_formatted + '.ics'

    events = scrape(args.verbose, args.include_past)
    with open(output_file, "w", encoding="utf-8", newline="") as f:
        f.write(build_ics(events))
    print(f"Wrote {len(events)} event(s) to {output_file}")
    if args.verbose:
        for e in events:
            print(f"  {e['start']:%a %b %d %Y %I:%M %p}  {e['title']}  @ {e['location']}")
    if not events:
        print("Warning: no events found. The site layout may have changed.", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()