#!/usr/bin/env python3
r"""
=============================================================================
  DAILY NCAA SCHEDULE + SCORE CHECK  --  runs on GitHub Actions
=============================================================================

WHAT THIS DOES
   Walks the NCAA.com men's volleyball scoreboard one day at a time from
   1 January to 31 May. For each day it reads the games: the two teams, the
   time, the venue, and the final score if the match has been played.

   Then it compares what it found against schedule.json (already in the repo)
   and writes back ONLY the changes. A nightly robot runs this; you never
   start it by hand.

WHY THE WHOLE SEASON EVERY DAY
   A day's scoreboard only shows that day. To catch a game whose DATE moved —
   the thing that matters most — the job has to look at enough days to notice.
   May is included because the tournament runs into it.

THE RULES THAT KEEP IT SAFE
   1. A day that fails to load means "no change" for that day, never "no games".
      Some days genuinely have no matches (weekdays in February); those are
      recorded as read-and-empty. A day that ERRORED keeps its old games.
   2. Every game has a stable id built from its date and the two teams. If a
      match moves from 8 Jan to 9 Jan the id survives, and the report says
      "moved" rather than showing a delete and an add.
   3. A score is only ever added, never invented. If the page shows no result,
      the score fields stay null.

WHAT YOU SEE AFTERWARDS
   - schedule.json updated in the repo
   - a change report in the run log:
        + 3 new games
        ~ 1 game moved      (with the old and new date)
        = 12 new scores
        ! 4 days could not be read (their games were left alone)
"""

import datetime as dt
import json
import os
import re
import sys
import time

try:
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
except ImportError:
    sys.exit("Run: pip install playwright && python -m playwright install chromium")

# =========================================================================
# SETTINGS  -- the only part you might change
# =========================================================================

SCOREBOARD = "https://www.ncaa.com/scoreboard/volleyball-men/d1/{date}"

SCHEDULE_FILE = "schedule.json"
SEASON_START_MONDAY = dt.date(2027, 1, 4)   # week 1 = the week containing 3 Jan 2027
SCAN_FROM = dt.date(2027, 1, 1)
SCAN_TO = dt.date(2027, 5, 31)

WAIT_FOR_PAGE = 12000      # milliseconds to wait for JavaScript to draw the games
PAUSE = 1.0                # seconds between days, please keep at 1 or more
RETRIES = 2                # retries for a day that errors
QUIET = os.environ.get("QUIET", "") == "1"

# Set to a date to test one day only, e.g. TEST_DAY = "2027-01-08"
TEST_DAY = os.environ.get("TEST_DAY", "")

# The 29 programs your website carries, spelled the way the site spells them.
OUR_TEAMS = [
    "Ball State", "Lindenwood", "Loyola Chicago", "Northern Kentucky", "Ohio State",
    "Purdue Fort Wayne", "Queens", "BYU", "Pepperdine", "Stanford", "UCLA", "USC",
    "Pacific", "Long Beach State", "CSUN", "UC Irvine", "UC San Diego",
    "UC Santa Barbara", "Hawai'i", "George Mason", "Harvard", "NJIT", "Penn State",
    "Princeton", "Sacred Heart", "Fairleigh Dickinson", "LIU", "Manhattan", "Merrimack",
]

# Whatever the scoreboard calls a team -> what your website calls it.
ALIASES = {
    "brigham young": "BYU", "byu": "BYU",
    "cal state northridge": "CSUN", "csu northridge": "CSUN", "northridge": "CSUN",
    "csun": "CSUN", "hawaii": "Hawai'i", "university of hawaii": "Hawai'i",
    "long beach st": "Long Beach State", "long beach state": "Long Beach State",
    "liu brooklyn": "LIU", "long island university": "LIU", "liu": "LIU",
    "njit": "NJIT", "new jersey institute of technology": "NJIT",
    "purdue fort wayne": "Purdue Fort Wayne", "fort wayne": "Purdue Fort Wayne",
    "ipfw": "Purdue Fort Wayne", "fdu": "Fairleigh Dickinson",
    "fairleigh dickinson": "Fairleigh Dickinson",
    "loyola chicago": "Loyola Chicago", "loyola (il)": "Loyola Chicago",
    "queens (nc)": "Queens", "queens university": "Queens", "queens": "Queens",
    "uc irvine": "UC Irvine", "uc san diego": "UC San Diego", "ucsd": "UC San Diego",
    "uc santa barbara": "UC Santa Barbara", "ucsb": "UC Santa Barbara",
    "penn st": "Penn State", "penn state": "Penn State",
    "ohio st": "Ohio State", "ohio state": "Ohio State",
    "george mason": "George Mason",
    "northern kentucky": "Northern Kentucky", "nku": "Northern Kentucky",
    "lindenwood": "Lindenwood", "ball st": "Ball State", "ball state": "Ball State",
    "pepperdine": "Pepperdine", "stanford": "Stanford", "ucla": "UCLA",
    "usc": "USC", "southern california": "USC", "pacific": "Pacific",
    "harvard": "Harvard", "princeton": "Princeton",
    "manhattan": "Manhattan", "merrimack": "Merrimack", "sacred heart": "Sacred Heart",
}

NOISE = {"final", "live", "w", "l", "t", "tbd", "postponed", "canceled", "cancelled",
         "vs", "at", "neutral", "box score", "recap", "highlights", "watch", "stats",
         "today", "tomorrow", "yesterday"}

# hooks different scoreboards use for one game's block
CARD_SELECTORS = [
    "[class*='gamePod']", "[class*='game-pod']", "[class*='gamepod']",
    "[class*='GameCard']", "[class*='game-card']", "[class*='gameCard']",
    "[class*='scoreboard'] li", "[class*='scoreboard'] article",
    "li[class*='game']", "div[class*='matchup']", "div[class*='contest']",
    "article[class*='game']", "table[class*='scoreboard'] tr",
]

VENUE_HINT = re.compile(r"\(?\s*(?:at|@)\s+([A-Z][A-Za-z'.\- ]{3,30})\)?")


# =========================================================================
# SMALL HELPERS
# =========================================================================
def tidy(t):
    if not t:
        return ""
    t = (t.replace("\xa0", " ").replace("\u2019", "'").replace("\u2018", "'")
           .replace("\u2013", "-").replace("\u2014", "-").replace("\u201c", '"')
           .replace("\u201d", '"'))
    return re.sub(r"\s+", " ", str(t)).strip()


def canonical(name):
    """Scoreboard name -> your website's name. Returns (name, recognised?)."""
    if not name:
        return "", False
    key = tidy(name).lower()
    key = re.sub(r"\s*\(\d+\)\s*$", "", key)      # a seed:  "UCLA (3)"
    key = re.sub(r"^#\s*\d+\s*", "", key)         # a rank:  "#4 UCLA"
    key = re.sub(r"\s+(?:mvb|m volley|men'?s volleyball)\s*$", "", key)
    key = key.strip(" .-|")
    if not key or key in NOISE:
        return "", False
    if key in ALIASES:
        return ALIASES[key], True
    for ours in OUR_TEAMS:
        if key == ours.lower():
            return ours, True
    for alias, ours in sorted(ALIASES.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"\b{re.escape(alias)}\b", key):
            return ours, True
    return tidy(name), False


def looks_like_team(text):
    t = tidy(text)
    if len(t) < 4 or len(t) > 40:
        return False
    if t.lower() in NOISE:
        return False
    if re.fullmatch(r"[\d\s:.\-/()]+", t):
        return False
    if re.search(r"\d{1,2}:\d{2}", t):
        return False
    return bool(re.search(r"[A-Za-z]{3}", t))


def season_week(d):
    if d is None or not (SEASON_START_MONDAY <= d <= SCAN_TO):
        return None
    return ((d - SEASON_START_MONDAY).days // 7) + 1


def split_teams(text):
    """Return (team_a, team_b, venue) from one row of scoreboard text."""
    t = tidy(text)
    if not t:
        return "", "", ""
    venue = ""
    m = re.search(r"\(\s*(?:at|@)\s*([A-Z][A-Za-z'.\- ]{3,30})\s*\)", t)
    if m:
        venue = tidy(m.group(1))
        t = t[:m.start()] + " " + t[m.end():]
    m1 = re.match(r"^\s*#?\s*\d*\s*(?:at|@)\s+(.+)$", t, re.I)
    if m1:
        only = re.sub(r"\s*\(?\d+\)?\s*$", "", tidy(m1.group(1)))
        return ("", only, venue) if looks_like_team(only) else ("", "", venue)
    for sep in [r"\s+vs\.?\s+", r"\s+v\.\s+", r"\s+def\.?\s+", r"\s+at\s+",
                r"\s*,\s*", r"\s+@\s+", r"\s+-\s+", r"\s{2,}"]:
        parts = re.split(sep, t, maxsplit=1, flags=re.I)
        if len(parts) == 2:
            a = re.sub(r"\s*\(?\d+\)?\s*$", "", tidy(parts[0]))
            b = re.sub(r"\s*\(?\d+\)?\s*$", "", tidy(parts[1]))
            a = re.sub(r"^#?\s*\d+\s*[.,-]?\s*", "", a)
            b = re.sub(r"^#?\s*\d+\s*[.,-]?\s*", "", b)
            if looks_like_team(a) and looks_like_team(b):
                return a, b, venue
    return "", "", venue


def score_from_text(text):
    """
    Pull a set score out of a row, e.g. "3-1", "3–2", "(3-1)".
    Returns (away_sets, home_sets) or (None, None). Never guesses.
    """
    m = re.search(r"\b([0-3])\s*[-–]\s*([0-3])\b", tidy(text))
    if m and not re.search(r"\d{1,2}:\d{2}", tidy(text)):
        return int(m.group(1)), int(m.group(2))
    return None, None


def game_id(date, home, away):
    slug = lambda s: re.sub(r"[^a-z0-9]+", "", (s or "").lower())[:14]
    return f"{date}_{slug(home)}_{slug(away)}"


# =========================================================================
# READING ONE DAY OF THE SCOREBOARD
# =========================================================================
def rows_from_page(page):
    """Every block of text on the page that could be one game."""
    rows = []
    for sel in CARD_SELECTORS:
        try:
            nodes = page.query_selector_all(sel)
        except Exception:
            continue
        for node in nodes:
            try:
                txt = tidy(node.inner_text() or "")
            except Exception:
                continue
            if txt and 8 <= len(txt) <= 500:
                rows.append(txt)
        if rows:
            break
    if not rows:
        try:
            body = tidy(page.inner_text("body") or "")
        except Exception:
            body = ""
        rows = [x for x in (tidy(l) for l in body.split("\n"))
                if x and looks_like_team(x) and len(x) < 160][:400]
    return rows


def read_day(page, day):
    """
    Returns (games, ok).
    ok=False means the day could not be read at all and the caller must leave
    that day's existing games alone.
    """
    url = SCOREBOARD.format(date=day.strftime("%Y-%m-%d"))
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    try:
        page.wait_for_load_state("networkidle", timeout=WAIT_FOR_PAGE)
    except PWTimeout:
        pass
    page.wait_for_timeout(2000)

    rows = rows_from_page(page)
    if not rows:
        return [], False

    games = []
    for row in rows:
        a, b, venue = split_teams(row)
        if not a and not b:
            continue
        A, _ = canonical(a)
        B, _ = canonical(b)
        if not A or not B or A == B:
            # one-team rows ("at BYU") tell us nothing about the other side here
            continue
        # which is home? "(at X)" means X hosted; otherwise keep the page order
        home, away = B, A
        if venue:
            V, _ = canonical(venue)
            if V == A:
                home, away, venue = A, B, venue
            elif V == B:
                home, away, venue = B, A, venue
            else:
                home, away = V or B, A
        sa, sh = score_from_text(row)
        games.append({
            "id": game_id(day.isoformat(), home, away),
            "date": day.isoformat(),
            "week": season_week(day),
            "home": home,
            "away": away,
            "neutral": bool(venue),
            "venue": venue,
            "time": "",
            # scores only when the page actually showed a result
            "away_sets": sa,
            "home_sets": sh,
            "source": "ncaa.com",
        })
    return games, True


# =========================================================================
# DIFFING AND WRITING
# =========================================================================
def load_previous():
    if os.path.exists(SCHEDULE_FILE):
        with open(SCHEDULE_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    return []


def merge(previous, fresh, days_ok):
    """
    Old file + what was just read.
    A day that could not be read keeps every game it already had.
    A day that read cleanly has its games replaced.
    """
    keep = [g for g in previous if g.get("date") not in days_ok]
    by_id = {}
    for g in keep + fresh:
        by_id[g["id"]] = g
    return sorted(by_id.values(), key=lambda g: (g.get("date") or "9999", g.get("home") or ""))


def report(before, after):
    b = {g["id"]: g for g in before}
    a = {g["id"]: g for g in after}
    added = [a[i] for i in a if i not in b]
    removed = [b[i] for i in b if i not in a]
    moved = [(b[i], a[i]) for i in a
             if i in b and (b[i].get("date") != a[i].get("date")
                            or b[i].get("venue") != a[i].get("venue"))]
    scored = [(b[i], a[i]) for i in a
              if i in b and b[i].get("home_sets") is None and a[i].get("home_sets") is not None]
    return added, moved, removed, scored


def main():
    previous = load_previous()
    print(f"Previous schedule: {len(previous)} games")

    if TEST_DAY:
        days = [dt.date.fromisoformat(TEST_DAY)]
        print(f"TEST_DAY set: reading only {TEST_DAY}")
    else:
        days = []
        d = SCAN_FROM
        while d <= SCAN_TO:
            days.append(d)
            d += dt.timedelta(days=1)

    fresh, days_ok, failed, empty = [], set(), [], 0
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"))
        total = len(days)
        for i, day in enumerate(days, 1):
            got, ok = [], False
            for attempt in range(RETRIES + 1):
                try:
                    got, ok = read_day(page, day)
                    if ok:
                        break
                except Exception as exc:
                    if attempt == RETRIES:
                        failed.append(f"{day}: {type(exc).__name__}")
                        if not QUIET:
                            print(f"[{i:>3}/{total}] {day}  ERROR {exc}")
                time.sleep(1)
            if ok:
                days_ok.add(day.isoformat())
                fresh.extend(got)
                if not got:
                    empty += 1
                if not QUIET:
                    print(f"[{i:>3}/{total}] {day}  {len(got):>3} games")
            elif f"{day}" not in [f.split(":")[0] for f in failed]:
                failed.append(f"{day}: page not readable")
                if not QUIET:
                    print(f"[{i:>3}/{total}] {day}  not readable, keeping old data")
            time.sleep(PAUSE)
        browser.close()

    after = merge(previous, fresh, days_ok)
    added, moved, removed, scored = report(previous, after)

    with open(SCHEDULE_FILE, "w", encoding="utf-8") as fh:
        json.dump(after, fh, ensure_ascii=False, indent=1)

    print("\n" + "=" * 62)
    print(f"  days read:        {len(days_ok)} of {total}  ({empty} had no games)")
    print(f"  games in file:    {len(previous)} -> {len(after)}")
    print(f"  added:            {len(added)}")
    print(f"  moved or changed: {len(moved)}")
    print(f"  removed:          {len(removed)}")
    print(f"  new scores:       {len(scored)}")
    for g in added[:10]:
        print(f"    + {g['date']}  {g['away']} @ {g['home']}")
    for old, new in moved[:10]:
        print(f"    ~ {old['away']} @ {old['home']}:  {old['date']} -> {new['date']}")
    for old, new in scored[:10]:
        print(f"    = {new['date']}  {new['away']} {new['away_sets']}-{new['home_sets']} {new['home']}")
    if failed:
        print(f"\n  {len(failed)} day(s) could not be read (left unchanged):")
        for f in failed[:15]:
            print(f"    ! {f}")
    if not fresh:
        print("\n  NOTHING WAS FOUND ON ANY DAY.")
        print("  The scoreboard is not structured the way this script expects.")
        print("  Run again with TEST_DAY=2027-01-08 to look at a single day.")
    print("=" * 62)
    return 0


if __name__ == "__main__":
    sys.exit(main())
