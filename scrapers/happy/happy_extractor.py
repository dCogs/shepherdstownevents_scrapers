#!/usr/bin/env python3
"""
Scraper for Happy Retreat events (https://www.happyretreat.org/events/)

Organization: Happy Retreat
Source:       https://www.happyretreat.org/

How the site works (WordPress + Divi):
  * Events are a custom post type "event", exposed by the WP REST API at
    /wp-json/wp/v2/event. Upcoming events carry category 32 ("upcoming-events");
    past ones are moved to category 33.
  * The REST API gives title, link and excerpt, but NOT the event date: that
    lives in an ACF field (event_date) the API doesn't expose. So each event's
    own page is fetched for:
        - the date in the top bar          e.g. "December 20, 2026"
        - the day/time heading (an <h3>)   e.g. "Sunday, December 20th 3-4pm"
                                                "Sunday, December 13th at 2 pm"
                                                "Sunday, December 6th 2026, 2pm-4pm"
        - ticket links (tickettailor / buytickets.at)
  * Venue is Happy Retreat unless the page says otherwise, e.g. the ACMF series
    note "except the concert on March 14th will be at Zion Episcopal Church".

Usage:
    python happyretreat_scraper.py                     # writes happyretreat.ics
    python happyretreat_scraper.py -o out.ics --json   # also prints events as JSON
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sys
from dataclasses import dataclass, asdict, field
from datetime import date, datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from icalendar import Calendar, Event

ORGANIZATION = "Happy Retreat"
SOURCE = "happyretreat.org/"
EVENTS_PAGE = "https://www.happyretreat.org/events/"
API_URL = "https://www.happyretreat.org/wp-json/wp/v2/event"
UPCOMING_CATEGORY = 32
CATEGORY = "Music & Film & State"

DEFAULT_LOCATION = "Happy Retreat, 600 Mordington Ave, Charles Town, WV 25414"
DEFAULT_DURATION = timedelta(hours=2)
TZ = ZoneInfo("America/New_York")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; ShepherdstownEvents/1.0; +https://shepherdstownevents.com)"
}
TIMEOUT = 30

MONTHS = ("January|February|March|April|May|June|July|August|"
          "September|October|November|December")
FULL_DATE_RE = re.compile(rf"^\s*({MONTHS})\s+(\d{{1,2}}),\s*(\d{{4}})\s*$", re.I)
WEEKDAY_RE = re.compile(r"\b(Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day\b", re.I)

_T = r"(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?"
TIME_RANGE_RE = re.compile(rf"\b{_T}\s*(?:-|–|—|to|until)\s*{_T}", re.I)
TIME_SINGLE_RE = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)", re.I)
NOON_RE = re.compile(r"\bnoon\b", re.I)

EXCEPT_VENUE_RE = re.compile(
    rf"except\s+the\s+\w+\s+on\s+({MONTHS})\s+(\d{{1,2}})(?:st|nd|rd|th)?\s+"
    r"will\s+be\s+(?:held\s+)?at\s+([^.;]+)",
    re.I,
)
TICKET_HOSTS = ("tickettailor.com", "buytickets.at", "eventbrite.com")


@dataclass
class HREvent:
    id: int
    title: str
    url: str
    start: Optional[datetime] = None      # tz-aware; None if date unknown
    end: Optional[datetime] = None
    all_day: bool = False
    day: Optional[date] = None
    location: str = DEFAULT_LOCATION
    description: str = ""
    ticket_url: Optional[str] = None
    categories: list = field(default_factory=list)
    organization: str = ORGANIZATION
    source: str = SOURCE


# ---------------------------------------------------------------- parsing helpers

def clean_text(fragment: str) -> str:
    """HTML fragment -> plain text, paragraphs separated by blank lines."""
    soup = BeautifulSoup(fragment or "", "html.parser")
    paras = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
    text = "\n\n".join(p for p in paras if p) or soup.get_text(" ", strip=True)
    text = html.unescape(text).replace("\xa0", " ")
    return re.sub(r"[ \t]+", " ", text).strip()


def _to_24h(hour: int, minute: int, ampm: Optional[str]) -> time:
    if ampm:
        pm = ampm.lower().startswith("p")
        if hour == 12:
            hour = 12 if pm else 0
        elif pm:
            hour += 12
    return time(hour % 24, minute)


def parse_times(text: str) -> tuple[Optional[time], Optional[time]]:
    """Find a start (and optional end) time in free text like '3-4pm', 'at 2 pm',
    '2pm-4pm', '@ 6pm', '3:00 PM'. Bare numbers without am/pm are ignored
    unless they're the first half of a range whose second half has one."""
    if not text:
        return None, None
    m = TIME_RANGE_RE.search(text)
    if m and (m.group(3) or m.group(6)):
        h1, m1, ap1, h2, m2, ap2 = m.groups()
        h1, h2 = int(h1), int(h2)
        if h1 <= 12 and h2 <= 12:
            ap2 = ap2 or ap1
            if not ap1:
                # "3-4pm" -> 3pm, "11-1pm" -> 11am, "10-12pm" -> 10am, "12-2pm" -> noon
                other = "am" if ap2.lower().startswith("p") else "pm"
                if h1 == 12:
                    ap1 = ap2
                elif h2 == 12 or h1 > h2:
                    ap1 = other
                else:
                    ap1 = ap2
            start = _to_24h(h1, int(m1 or 0), ap1)
            end = _to_24h(h2, int(m2 or 0), ap2)
            return start, end
    m = TIME_SINGLE_RE.search(text)
    if m:
        h, mm, ap = m.groups()
        if int(h) <= 12:
            return _to_24h(int(h), int(mm or 0), ap), None
    if NOON_RE.search(text):
        return time(12, 0), None
    return None, None


def parse_full_date(text: str) -> Optional[date]:
    m = FULL_DATE_RE.match(text or "")
    if not m:
        return None
    try:
        return datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%B %d %Y").date()
    except ValueError:
        return None


def parse_detail_page(page_html: str) -> dict:
    """Pull date, time heading, ticket link and venue note from an event page."""
    soup = BeautifulSoup(page_html, "html.parser")
    out: dict = {"day": None, "time_line": None, "ticket_url": None, "venue_notes": []}

    # Date in the top bar: an element whose whole text is "Month D, YYYY".
    for el in soup.find_all(["strong", "b", "p", "span", "div", "h2", "h3", "h4"]):
        if el.find(["p", "div"]):          # skip containers; we want the leaf
            continue
        d = parse_full_date(el.get_text(" ", strip=True))
        if d:
            out["day"] = d
            break

    # Day/time heading: the first h3 that names a weekday or contains a time.
    for h in soup.find_all(["h3", "h4"]):
        t = h.get_text(" ", strip=True)
        if WEEKDAY_RE.search(t) or TIME_SINGLE_RE.search(t):
            out["time_line"] = t
            break

    for a in soup.find_all("a", href=True):
        if any(host in a["href"] for host in TICKET_HOSTS):
            out["ticket_url"] = a["href"]
            break

    # Venue exception note, e.g. "...except the concert on March 14th will be at Zion Episcopal Church."
    body_text = soup.get_text(" ", strip=True)
    out["venue_notes"] = [
        (m.group(1), int(m.group(2)), m.group(3).strip())
        for m in EXCEPT_VENUE_RE.finditer(body_text)
    ]
    return out


def parse_listing_dates(page_html: str) -> dict[str, date]:
    """Fallback: map event URL -> date from the /events/ listing page, where each
    card is a title link followed by a <p>Month D, YYYY</p>."""
    soup = BeautifulSoup(page_html, "html.parser")
    dates: dict[str, date] = {}
    for a in soup.select('h2 a[href*="/event/"]'):
        url = a["href"].split("#")[0]
        nxt = a.find_parent("h2").find_next(["p", "div", "span"])
        if nxt:
            d = parse_full_date(nxt.get_text(" ", strip=True))
            if d and url not in dates:
                dates[url] = d
    return dates


# ---------------------------------------------------------------- fetching

def fetch_upcoming(session: requests.Session) -> list[dict]:
    posts, page = [], 1
    while True:
        r = session.get(API_URL, params={
            "categories": UPCOMING_CATEGORY,
            "per_page": 100,
            "page": page,
            "_fields": "id,link,title,excerpt,categories,modified_gmt",
        }, timeout=TIMEOUT)
        if r.status_code == 400 and page > 1:   # past the last page
            break
        r.raise_for_status()
        batch = r.json()
        posts.extend(batch)
        if page >= int(r.headers.get("X-WP-TotalPages", 1)):
            break
        page += 1
    return posts


def build_event(post: dict, detail: dict, listing_dates: dict[str, date]) -> HREvent:
    url = post["link"]
    ev = HREvent(
        id=post["id"],
        title=clean_text(post["title"]["rendered"]),
        url=url,
        description=clean_text(post.get("excerpt", {}).get("rendered", "")),
        ticket_url=detail.get("ticket_url"),
        categories=post.get("categories", []),
    )
    ev.day = detail.get("day") or listing_dates.get(url)
    if not ev.day:
        return ev

    start_t, end_t = parse_times(detail.get("time_line") or "")
    if not start_t:                         # fall back to the excerpt text
        start_t, end_t = parse_times(ev.description)

    if start_t:
        ev.start = datetime.combine(ev.day, start_t, TZ)
        ev.end = datetime.combine(ev.day, end_t, TZ) if end_t else ev.start + DEFAULT_DURATION
        if ev.end <= ev.start:
            ev.end = ev.start + DEFAULT_DURATION
    else:
        ev.all_day = True

    for month, dom, venue in detail.get("venue_notes", []):
        if month.lower() == ev.day.strftime("%B").lower() and dom == ev.day.day:
            ev.location = f"{venue}, Charles Town, WV" if "WV" not in venue else venue
            break
    return ev


def scrape(session: Optional[requests.Session] = None) -> list[HREvent]:
    s = session or requests.Session()
    s.headers.update(HEADERS)
    posts = fetch_upcoming(s)

    try:
        listing_dates = parse_listing_dates(s.get(EVENTS_PAGE, timeout=TIMEOUT).text)
    except requests.RequestException as e:
        print(f"warning: listing page failed: {e}", file=sys.stderr)
        listing_dates = {}

    events = []
    for post in posts:
        try:
            r = s.get(post["link"], timeout=TIMEOUT)
            r.raise_for_status()
            detail = parse_detail_page(r.text)
        except requests.RequestException as e:
            print(f"warning: {post['link']}: {e}", file=sys.stderr)
            detail = {}
        ev = build_event(post, detail, listing_dates)
        if ev.day is None:
            print(f"warning: no date found for {ev.title!r} ({ev.url}); skipped", file=sys.stderr)
            continue
        events.append(ev)

    events.sort(key=lambda e: (e.day, e.start or datetime.min.replace(tzinfo=TZ)))
    return events


# ---------------------------------------------------------------- output

def to_ics(events: list[HREvent]) -> bytes:
    cal = Calendar()
    cal.add("prodid", "-//shepherdstownevents.com//Happy Retreat//EN")
    cal.add("version", "2.0")
    cal.add("x-wr-calname", ORGANIZATION)
    cal.add("x-wr-timezone", "America/New_York")
    now = datetime.now(TZ)

    for ev in events:
        ie = Event()
        ie.add("uid", f"happyretreat-{ev.id}@shepherdstownevents.com")
        ie.add("dtstamp", now)
        ie.add("summary", ev.title)
        if ev.all_day:
            ie.add("dtstart", ev.day)
            ie.add("dtend", ev.day + timedelta(days=1))
        else:
            ie.add("dtstart", ev.start)
            ie.add("dtend", ev.end)
        desc = ev.description
        if ev.ticket_url:
            desc += f"\n\nTickets: {ev.ticket_url}"
        desc += f"\n\nMore info: {ev.url}\nSource: {ORGANIZATION} ({SOURCE})"
        ie.add("description", desc.strip())
        ie.add("location", ev.location)
        ie.add("url", ev.url)
        ie.add("categories", CATEGORY)
        ie.add("source", SOURCE)
        cal.add_component(ie)
    return cal.to_ical()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Scrape Happy Retreat events to ICS")
    ap.add_argument("-o", "--output", default="happyretreat.ics")
    ap.add_argument("--json", action="store_true", help="also print events as JSON")
    args = ap.parse_args(argv)

    today = datetime.today()
    today_formatted = today.strftime("%Y%m%d")
    output_file = 'happy_' + today_formatted + '.ics'


    events = scrape()
    with open(output_file, "wb") as f:
        f.write(to_ics(events))
    print(f"{len(events)} events -> {output_file}", file=sys.stderr)

    if args.json:
        print(json.dumps([asdict(e) for e in events], default=str, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())