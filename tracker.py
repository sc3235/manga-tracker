"""Check manga sites for new chapters and notify via ntfy."""

import argparse
import calendar
import html
import json
import os
import re
import statistics
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).parent
SITES_FILE = ROOT / "sites.json"
STATE_FILE = ROOT / "state.json"
README_FILE = ROOT / "README.md"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0 Safari/537.36"
    ),
    "Accept-Language": "ja,en;q=0.8",
}
TIMEOUT = 20
DELAY_BETWEEN_SITES = 2
JST = ZoneInfo("Asia/Tokyo")
DISPLAY_TZ = ZoneInfo("America/New_York")  # for "Last checked" in the README
HISTORY_FOR_ESTIMATE = 8  # recent release dates used to estimate the next one
OVERDUE_GRACE_DAYS = 7  # next dates only count as overdue this long after the date
CHECK_DAYS_BEFORE = 1  # fixed next dates: start checking this many days before


def get(url):
    resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    resp.raise_for_status()
    return resp


def to_jst_date(dt):
    """ISO date (JST) for an aware datetime."""
    return dt.astimezone(JST).date().isoformat()


# --- Fetchers ---
# Each returns (chapter, history): chapter is {"id", "title", "url", "date"}
# for the latest chapter; history is recent release dates (ISO), newest first.


def fetch_rss(site):
    feed = feedparser.parse(get(site["url"]).content)
    if not feed.entries:
        raise ValueError("feed has no entries")
    entries = feed.entries
    dated = all(e.get("published_parsed") for e in entries)
    if dated:
        entries = sorted(entries, key=lambda e: e.published_parsed, reverse=True)
    dates = [
        to_jst_date(datetime(*e.published_parsed[:6], tzinfo=timezone.utc))
        for e in entries
    ] if dated else []
    latest = entries[0]
    chapter = {
        "id": latest.get("id") or latest.link,
        "title": latest.title,
        "url": latest.link.split("?")[0],
        "date": dates[0] if dates else None,
    }
    return chapter, dates


def fetch_comicnettai(site):
    # Chapters are listed newest first. The viewer link carries an encrypted,
    # per-request token, so use the content ID from the thumbnail path instead
    # and link the notification to the series page.
    soup = BeautifulSoup(get(site["url"]).text, "html.parser")
    items = soup.select("a.detail--product__item")
    if not items:
        raise ValueError("no chapter items found")
    dates = []
    for item in items:
        sdate = item.select_one(".detail--product__item__sdate")
        if sdate:
            dates.append(sdate.get_text(strip=True).replace(".", "-"))  # 2026.09.04
    item = items[0]
    title = item.select_one(".detail--product__item__title").get_text(strip=True)
    img = item.select_one("img")
    match = re.search(r"/book_contents/(\d+)/", img.get("data-src", "") if img else "")
    chapter = {
        "id": match.group(1) if match else title,
        "title": title,
        "url": site["url"],
        "date": dates[0] if dates else None,
    }
    return chapter, dates


def fetch_shuro(site):
    # WordPress series page. The episode list only shows the newest episode
    # plus the free first ones, so pick the newest by post ID; its date is the
    # page's "最終更新" (no history, hence the monthly schedule in sites.json).
    soup = BeautifulSoup(get(site["url"]).text, "html.parser")
    episodes = []
    for a in soup.select('a[href*="/episode/"]'):
        match = re.search(r"/episode/(\d+)/", a["href"])
        if match:
            episodes.append((int(match.group(1)), a))
    if not episodes:
        raise ValueError("no episodes found")
    post_id, a = max(episodes, key=lambda e: e[0])
    updated = re.search(r"最終更新:\s*(\d{4})年(\d{1,2})月(\d{1,2})日", soup.get_text())
    released = date(*map(int, updated.groups())).isoformat() if updated else None
    chapter = {
        "id": str(post_id),
        "title": a.get_text(strip=True),
        "url": a["href"],
        "date": released,
    }
    return chapter, [released] if released else []


def fetch_toti(site):
    # トーチweb series page: the "最新話を読む" link is the newest episode
    # (/story/<slug>_<n>), dated by the page's "'26/12/09 UPDATE". Older
    # episodes come and go from the list, so there's no history either.
    soup = BeautifulSoup(get(site["url"]).text, "html.parser")
    a = soup.select_one(".page_pager .next a")
    if not a:
        raise ValueError("no latest episode link found")
    title = a.select_one("span")
    updated = soup.select_one(".work_detail time")
    match = re.search(r"'(\d{2})/(\d{2})/(\d{2})", updated.get_text() if updated else "")
    released = None
    if match:
        yy, mm, dd = map(int, match.groups())
        released = date(2000 + yy, mm, dd).isoformat()
    chapter = {
        "id": a["href"].rstrip("/").rsplit("/", 1)[-1],
        "title": (title or a).get_text(strip=True),
        "url": a["href"],
        "date": released,
    }
    return chapter, [released] if released else []


def fetch_comicaction(site):
    # RSS for the chapter. The latest episode page announces when it turns
    # free ("2026年10月20日に無料公開予定"), which is the day the next chapter
    # comes out, so use that as the next release instead of estimating.
    chapter, dates = fetch_rss(site)
    try:
        page = get(chapter["url"]).text
    except requests.RequestException as e:
        print(f"[comicaction] could not read free date, estimating instead: {e!r}", file=sys.stderr)
        return chapter, dates
    free = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日に無料公開予定", page)
    if free:
        free_date = date(*map(int, free.groups())).isoformat()
        if not chapter["date"] or free_date > chapter["date"]:
            chapter["next"], chapter["next_is_estimate"] = free_date, False
    return chapter, dates


def decode_protobuf(data):
    """Minimal protobuf wire-format decoder: {field_number: [values]}.

    Varints become ints; length-delimited fields stay bytes (decode nested
    messages by calling this again).
    """
    def varint(i):
        value = shift = 0
        while True:
            byte = data[i]
            i += 1
            value |= (byte & 0x7F) << shift
            shift += 7
            if byte < 0x80:
                return value, i

    fields, i = {}, 0
    while i < len(data):
        key, i = varint(i)
        number, wire_type = key >> 3, key & 7
        if wire_type == 0:
            value, i = varint(i)
        elif wire_type == 2:
            length, i = varint(i)
            value, i = data[i:i + length], i + length
        elif wire_type == 1:
            value, i = data[i:i + 8], i + 8
        elif wire_type == 5:
            value, i = data[i:i + 4], i + 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire_type}")
        fields.setdefault(number, []).append(value)
    return fields


def fetch_mangaone(site):
    # The series page is a client-rendered Next.js app (and 404s without JS).
    # Its own API returns the chapter list as protobuf, newest first:
    #   response.1 = list; list.1 = chapters
    #   chapter: 1 = id, 2 = number ("第109話"), 3 = subtitle, 5 = date ("2026/09/09")
    title_id = re.search(r"/manga/(\d+)", site["url"]).group(1)
    resp = get(
        "https://manga-one.com/api/client?rq=viewer/chapter_list"
        f"&title_id={title_id}&type=chapter&page=1&limit={HISTORY_FOR_ESTIMATE}&sort_type=desc"
    )
    chapter_list = decode_protobuf(decode_protobuf(resp.content)[1][0])
    chapters = [decode_protobuf(c) for c in chapter_list.get(1, [])]
    if not chapters:
        raise ValueError("empty chapter list")

    def text(fields, number):
        return fields.get(number, [b""])[0].decode("utf-8")

    dates = [text(c, 5).replace("/", "-") for c in chapters if text(c, 5)]
    latest = chapters[0]
    chapter_id = latest[1][0]
    return {
        "id": str(chapter_id),
        "title": f"{text(latest, 2)} {text(latest, 3)}".strip(),
        "url": f"https://manga-one.com/manga/{title_id}/chapter/{chapter_id}",
        "date": dates[0] if dates else None,
    }, dates


FETCHERS = {
    "rss": fetch_rss,
    "comicnettai": fetch_comicnettai,
    "mangaone": fetch_mangaone,
    "shuro": fetch_shuro,
    "toti": fetch_toti,
    "comicaction": fetch_comicaction,
}


# --- Next-release estimate ---

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def next_month(d):
    return (d.year + d.month // 12, d.month % 12 + 1)


def nth_weekday(year, month, weekday, n):
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def estimate_next(site, history):
    """Return (ISO date, is_estimate) for the next release, or (None, False).

    sites.json can set a fixed "schedule":
      {"day": 25}                   -> the 25th of each month
      {"weekday": "fri", "nth": 1}  -> first Friday of each month
      {"dates": ["2026-10-13"]}     -> announced dates; once all have passed,
                                       falls back to the other schedule keys
                                       (e.g. {"day": 25, "dates": [...]}) or,
                                       without any, the estimate below
      {"monthly": true}             -> roughly monthly, no fixed day: latest
                                       date + 1 month, shown as an estimate
    Otherwise: latest date + median gap between recent releases.
    """
    if not history:
        return None, False
    last = date.fromisoformat(history[0])
    schedule = site.get("schedule")

    if schedule and "dates" in schedule:
        upcoming = sorted(d for d in schedule["dates"] if date.fromisoformat(d) > last)
        if upcoming:
            return upcoming[0], False
        schedule = {k: v for k, v in schedule.items() if k != "dates"} or None

    if schedule and schedule.get("monthly"):
        year, month = next_month(last)
        day = min(last.day, calendar.monthrange(year, month)[1])
        return date(year, month, day).isoformat(), True

    if schedule:
        year, month = last.year, last.month
        for _ in range(3):
            if "day" in schedule:
                day = min(schedule["day"], calendar.monthrange(year, month)[1])
                candidate = date(year, month, day)
            else:
                weekday = WEEKDAYS.index(schedule["weekday"])
                candidate = nth_weekday(year, month, weekday, schedule.get("nth", 1))
            if candidate > last:
                return candidate.isoformat(), False
            year, month = next_month(date(year, month, 1))
        return None, False

    dates = sorted({date.fromisoformat(d) for d in history[:HISTORY_FOR_ESTIMATE]}, reverse=True)
    gaps = [(a - b).days for a, b in zip(dates, dates[1:])]
    if len(gaps) < 2:
        return None, False
    return (last + timedelta(days=round(statistics.median(gaps)))).isoformat(), True


# --- State, README and notifications ---


def load_json(path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def save_state(state):
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def short_date(iso):
    """2026-09-05 -> <code>260905</code>: narrow on small screens, monospace so dates line up."""
    return f"<code>{date.fromisoformat(iso).strftime('%y%m%d')}</code>"


def is_overdue(chapter, today):
    """Overdue once the next date is more than a grace period in the past.

    Applies to fixed schedules too: they slip (holidays) or skip months.
    """
    nxt = (chapter or {}).get("next")
    if nxt is None:
        return False
    return date.fromisoformat(nxt) + timedelta(days=OVERDUE_GRACE_DAYS) < today


def is_completed(site, chapter):
    """Finished once a chapter released on or after the site's "final" date has been seen."""
    final = site.get("final")
    released = (chapter or {}).get("date")
    return bool(final and released and released >= final)


def refresh_fixed_next(site, chapter):
    """Recompute a schedule-based next date from the stored chapter.

    Picks up sites.json schedule edits on runs that skip fetching. Only
    fixed dates are updated; estimates need the full release history.
    """
    if site.get("schedule") and chapter.get("date"):
        nxt, is_estimate = estimate_next(site, [chapter["date"]])
        if nxt and not is_estimate:
            chapter["next"], chapter["next_is_estimate"] = nxt, False


def can_skip(chapter, today):
    """True while a fixed next date is still more than CHECK_DAYS_BEFORE away."""
    if not chapter or not chapter.get("next") or chapter.get("next_is_estimate"):
        return False
    return today < date.fromisoformat(chapter["next"]) - timedelta(days=CHECK_DAYS_BEFORE)


def write_readme(sites, state, failed, skipped=()):
    """Rewrite the status table between the markers in README.md."""
    today = datetime.now(JST).date()
    # HTML rather than a Markdown table so the overdue divider can span all columns.
    rows = ["<table>", "<tr>" + "".join(f'<th align="left">{h}</th>' for h in ["Series", "Last", "Released", "Next"]) + "</tr>"]

    def status(key):
        if is_completed(sites[key], state.get(key)):
            return "completed"
        return "late" if is_overdue(state.get(key), today) else "on schedule"

    def sort_key(key):
        # Upcoming by date, then unknown, then overdue, then completed at the bottom.
        group = ["on schedule", "late", "completed"].index(status(key))
        nxt = (state.get(key) or {}).get("next")
        return (group, nxt is None, nxt or "")

    def divider(label):
        return f'<tr><td colspan="4" align="center"><sub>{label}</sub></td></tr>'

    group = None
    for key in sorted(sites, key=sort_key):
        site = sites[key]
        name = html.escape(site["name"])
        if key in failed:
            name += " ⚠️"
        elif key in skipped:
            name += " 💤"
        chapter = state.get(key)
        if status(key) != group:
            group = status(key)
            labels = {"late": "over a week late", "completed": "completed: remove from sites.json"}
            rows.append(divider(labels.get(group, group)))
        if chapter is None:
            rows.append(f"<tr><td>{name}</td><td>—</td><td>—</td><td>—</td></tr>")
            continue
        title = chapter["title"].replace(site["name"], "").strip() or chapter["title"]
        latest = f'<a href="{html.escape(chapter["url"])}">{html.escape(title)}</a>'
        released = short_date(chapter["date"]) if chapter.get("date") else "—"
        nxt = "—"
        if group == "completed":
            nxt = "✅"
        elif chapter.get("next"):
            if is_overdue(chapter, today):
                marker = "🔴"
            elif chapter.get("next_is_estimate"):
                marker = "🟡"
            else:
                marker = "🟢"
            # Non-breaking space keeps the date and marker on one line.
            nxt = f"{short_date(chapter['next'])}&nbsp;{marker}"
        rows.append(f"<tr><td>{name}</td><td>{latest}</td><td>{released}</td><td>{nxt}</td></tr>")
    rows.append("</table>")

    checked = datetime.now(DISPLAY_TZ).strftime("%Y-%m-%d %H:%M %Z")
    notes = [
        "",
        f"_Last checked: {checked}. Dates are JST. Next: 🟢 = fixed schedule; "
        "🟡 = estimated from recent release gaps; 🔴 = over a week overdue; ✅ = series finished. ⚠️ = check failed this run; "
        "💤 = not checked (fixed next date still more than a day away)._",
    ]
    table = "\n".join(rows + notes)

    start, end = "<!-- status:start -->", "<!-- status:end -->"
    text = README_FILE.read_text(encoding="utf-8") if README_FILE.exists() else f"{start}\n{end}\n"
    before, rest = text.split(start, 1)
    _, after = rest.split(end, 1)
    README_FILE.write_text(f"{before}{start}\n{table}\n{end}{after}", encoding="utf-8")


def notify(topic, series, chapter):
    # JSON publishing avoids non-ASCII (Japanese) text in HTTP headers.
    requests.post(
        "https://ntfy.sh/",
        json={
            "topic": topic,
            "title": series,
            "message": chapter["title"],
            "click": chapter["url"],
        },
        timeout=TIMEOUT,
    ).raise_for_status()


# --- Main ---


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true",
                        help="print latest chapters; no notifications or file writes")
    parser.add_argument("--only", metavar="SITE_KEY", help="check a single site")
    args = parser.parse_args()

    all_sites = load_json(SITES_FILE, {})
    sites = all_sites
    if args.only:
        if args.only not in all_sites:
            sys.exit(f"unknown site key: {args.only} (known: {', '.join(all_sites)})")
        sites = {args.only: all_sites[args.only]}

    topic = os.environ.get("NTFY_TOPIC")
    if not args.dry_run and not topic:
        sys.exit("NTFY_TOPIC is not set (use --dry-run to test without it)")

    state = load_json(STATE_FILE, {})
    failed, skipped = set(), set()
    today = datetime.now(JST).date()
    fetched = 0

    for key, site in sites.items():
        # Sites with a fixed next date only need checking from the day before.
        # --dry-run and --only always fetch, since they're for debugging.
        previous = state.get(key)
        if previous and not args.dry_run and not args.only:
            refresh_fixed_next(site, previous)
            if can_skip(previous, today):
                skipped.add(key)
                print(f"[{key}] skipped until the day before {previous['next']}")
                continue
        if fetched:
            time.sleep(DELAY_BETWEEN_SITES)
        fetched += 1
        try:
            chapter, history = FETCHERS[site["type"]](site)
        except Exception as e:
            failed.add(key)
            print(f"[{key}] ERROR: {e!r}", file=sys.stderr)
            continue
        if not chapter.get("next"):  # a fetcher may already know the announced date
            chapter["next"], chapter["next_is_estimate"] = estimate_next(site, history)

        if args.dry_run:
            nxt = ("~" if chapter["next_is_estimate"] else "") + str(chapter["next"])
            print(f"[{key}] {site['name']}: {chapter['title']}  (released {chapter['date']}, next {nxt})"
                  f"\n    id={chapter['id']}\n    {chapter['url']}")
            continue

        if previous is None:
            print(f"[{key}] first run, recording {chapter['title']}")
        elif previous["id"] != chapter["id"]:
            print(f"[{key}] NEW: {chapter['title']}")
            try:
                notify(topic, site["name"], chapter)
            except Exception as e:
                failed.add(key)
                print(f"[{key}] notify failed, will retry next run: {e!r}", file=sys.stderr)
                continue
        else:
            print(f"[{key}] no change ({chapter['title']})")
        state[key] = chapter

    if not args.dry_run:
        save_state(state)
        write_readme(all_sites, state, failed, skipped)

    if sites and len(failed) == len(sites):
        sys.exit(1)


if __name__ == "__main__":
    main()
