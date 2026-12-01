#!/usr/bin/env python3
r"""
=============================================================================
  DAILY SCHEDULE CHECK  --  runs on GitHub Actions, not on your computer
=============================================================================

WHAT THIS DOES
   Opens every school's men's volleyball schedule page in a headless browser,
   reads the games, compares them against schedule.json (the file already in
   the repo), and writes back ONLY what changed.

   Run by a robot every morning. You do not run it by hand.

THE TWO RULES THAT KEEP IT SAFE
   1. A failed fetch means "no change", never "no games". If a school's page
      times out, its games are left exactly as they were. Without this, one
      bad morning would delete a third of your season.
   2. Every game has a stable id, made from the date and the two teams. If a
      game moves from 8 Jan to 9 Jan, the id stays the same and the report
      says "moved" instead of delete + add.

WHAT YOU SEE AFTERWARDS
   - schedule.json is updated in the repo
   - the run's log prints a change report:
        + 3 new games
        ~ 1 game moved
        ! 2 schools could not be read (left unchanged)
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
    sys.exit("Run: python -m pip install playwright && python -m playwright install chromium")

# =========================================================================
# SETTINGS
# =========================================================================
SCHEDULE_FILE = "schedule.json"       # the file this script maintains
SEASON_START_MONDAY = dt.date(2027, 1, 4)   # week 1 = the week containing 3 Jan 2027
SEASON_END = dt.date(2027, 5, 31)
WAIT_FOR_PAGE = 12000                 # ms to wait for JavaScript to draw the table
PAUSE = 1.0                           # seconds between schools, be polite
QUIET = os.environ.get("QUIET", "") == "1"   # set by the workflow

# The 29 programs, spelled the way your website spells them.
# BYU's path is mens-volleyball, NOT m-volleyball (that one 404s).
SCHOOLS = [
    ("Ball State",        "https://ballstatesports.com/sports/mens-volleyball/schedule"),
    ("Lindenwood",        "https://lindenwoodlions.com/sports/mens-volleyball/schedule"),
    ("Loyola Chicago",    "https://loyolaramblers.com/sports/mens-volleyball/schedule"),
    ("Northern Kentucky", "https://nkunorse.com/sports/mens-volleyball/schedule"),
    ("Ohio State",        "https://ohiostatebuckeyes.com/sports/mens-volleyball/schedule"),
    ("Purdue Fort Wayne", "https://gomastodons.com/sports/mens-volleyball/schedule"),
    ("Queens",            "https://queensathletics.com/sports/mens-volleyball/schedule"),
    ("BYU",               "https://byucougars.com/sports/mens-volleyball/schedule"),
    ("Pepperdine",        "https://pepperdinewaves.com/sports/mens-volleyball/schedule"),
    ("Stanford",          "https://gostanford.com/sports/mens-volleyball/schedule"),
    ("UCLA",              "https://uclabruins.com/sports/mens-volleyball/schedule"),
    ("USC",               "https://usctrojans.com/sports/mens-volleyball/schedule"),
    ("Pacific",           "https://pacifictigers.com/sports/mens-volleyball/schedule"),
    ("Long Beach State",  "https://longbeachstate.com/sports/mens-volleyball/schedule"),
    ("CSUN",              "https://gomatadors.com/sports/mens-volleyball/schedule"),
    ("UC Irvine",         "https://ucirvinesports.com/sports/mens-volleyball/schedule"),
    ("UC San Diego",      "https://ucsdtritons.com/sports/mens-volleyball/schedule"),
    ("UC Santa Barbara",  "https://ucsbgauchos.com/sports/mens-volleyball/schedule"),
    ("Hawai'i",           "https://hawaiiathletics.com/sports/mens-volleyball/schedule"),
    ("George Mason",      "https://gomason.com/sports/mens-volleyball/schedule"),
    ("Harvard",           "https://gocrimson.com/sports/mens-volleyball/schedule"),
    ("NJIT",              "https://njithighlanders.com/sports/mens-volleyball/schedule"),
    ("Penn State",        "https://gopsusports.com/sports/mens-volleyball/schedule"),
    ("Princeton",         "https://goprincetontigers.com/sports/mens-volleyball/schedule"),
    ("Sacred Heart",      "https://sacredheartpioneers.com/sports/mens-volleyball/schedule"),
    ("Fairleigh Dickinson", "https://fduknights.com/sports/mens-volleyball/schedule"),
    ("LIU",               "https://liuathletics.com/sports/mens-volleyball/schedule"),
    ("Manhattan",         "https://gojaspers.com/sports/mens-volleyball/schedule"),
    ("Merrimack",         "https://merrimackathletics.com/sports/mens-volleyball/schedule"),
]

# Names a page might use -> the name your website uses.
ALIASES = {
    "brigham young": "BYU", "cal state northridge": "CSUN", "csu northridge": "CSUN",
    "northridge": "CSUN", "hawaii": "Hawai'i", "university of hawaii": "Hawai'i",
    "long beach st": "Long Beach State", "long island university": "LIU",
    "liu brooklyn": "LIU", "new jersey institute of technology": "NJIT",
    "fort wayne": "Purdue Fort Wayne", "ipfw": "Purdue Fort Wayne",
    "fdu": "Fairleigh Dickinson", "loyola (il)": "Loyola Chicago",
    "queens (nc)": "Queens", "queens university": "Queens", "ucsd": "UC San Diego",
    "ucsb": "UC Santa Barbara", "penn st": "Penn State", "ohio st": "Ohio State",
    "nku": "Northern Kentucky", "ball st": "Ball State",
    "southern california": "USC",
}
OUR_TEAMS = [s for s, _ in SCHOOLS]

NOISE = {"final", "live", "w", "l", "t", "tbd", "postponed", "canceled", "cancelled",
         "vs", "at", "neutral", "box score", "recap", "highlights", "watch", "stats"}

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


# =========================================================================
# PARSING HELPERS
# =========================================================================
def tidy(t):
    if not t:
        return ""
    t = (t.replace("\xa0", " ").replace("\u2019", "'").replace("\u2018", "'")
           .replace("\u2013", "-").replace("\u2014", "-"))
    return re.sub(r"\s+", " ", str(t)).strip()


def parse_date(text, guess_year=None):
    """'Feb 12' / '2/12/2027' / 'Fri, February 12, 2027' -> a date, or None."""
    if not text:
        return None
    if guess_year is None:
        guess_year = SEASON_START_MONDAY.year
    t = tidy(text).lower().rstrip(".")
    t = re.sub(r"^(mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*,?\s+", "", t)
    m = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", t)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        year = int(m.group(3)) if m.group(3) else guess_year
        if year < 100:
            year += 2000
        try:
            return dt.date(year, month, day)
        except ValueError:
            return None
    m = re.search(r"\b([a-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(\d{4}))?", t)
    if m and m.group(1)[:3] in MONTHS:
        try:
            return dt.date(int(m.group(3)) if m.group(3) else guess_year,
                           MONTHS[m.group(1)[:3]], int(m.group(2)))
        except ValueError:
            return None
    return None


def season_week(d):
    if d is None or not (SEASON_START_MONDAY <= d <= SEASON_END):
        return None
    return ((d - SEASON_START_MONDAY).days // 7) + 1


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


def canonical(name):
    """Map a page's team name onto your website's name."""
    if not name:
        return "", False
    key = tidy(name).lower()
    key = re.sub(r"\s*\(\d+\)\s*$", "", key)
    key = re.sub(r"^#\s*\d+\s*", "", key).strip(" .-|")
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


def split_teams(text):
    """Return (team_a, team_b, venue) from a row of schedule text."""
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


def game_id(date, home, away):
    """A stable id: same two teams on the same date is always the same game."""
    slug = lambda s: re.sub(r"[^a-z0-9]+", "", (s or "").lower())[:14]
    return f"{date}_{slug(home)}_{slug(away)}"


# =========================================================================
# READING A SCHOOL'S PAGE
# =========================================================================
def rows_on_page(page):
    rows = []
    try:
        tables = page.query_selector_all("table")
    except Exception:
        tables = []
    for table in tables:
        try:
            head = tidy(table.inner_text() or "")[:400].lower()
        except Exception:
            continue
        if "date" in head or "opponent" in head:
            for tr in table.query_selector_all("tr"):
                try:
                    txt = tidy(tr.inner_text() or "")
                except Exception:
                    continue
                if len(txt) >= 6:
                    rows.append(txt)
            if len(rows) >= 3:
                return rows
    try:
        body = page.inner_text("body") or ""
    except Exception:
        body = ""
    return [x for x in (tidy(l) for l in body.split("\n"))
            if x and looks_like_team(x) and len(x) < 120][:400]


def read_school(page, school, url):
    """
    Returns (games, ok).
    ok=False means the page could not be read at all - the caller MUST NOT
    treat that as "this school has no games".
    """
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    try:
        page.wait_for_load_state("networkidle", timeout=WAIT_FOR_PAGE)
    except PWTimeout:
        pass
    page.wait_for_timeout(2500)

    rows = rows_on_page(page)
    if not rows:
        return [], False            # nothing readable -> leave the old data alone

    games, saw_any_date = [], False
    for row in rows:
        date = None
        for chunk in re.split(r"\s{2,}|\t", row):
            date = parse_date(chunk)
            if date:
                break
        if date is None:
            date = parse_date(row)
        if date:
            saw_any_date = True
        a, b, venue = split_teams(row)
        if not a and not b:
            continue
        A, _ = canonical(a)
        B, _ = canonical(b)
        if not A:
            A, B = school, B          # a one-team row: this school hosted
        if not A or not B or A == B:
            continue
        home, away = (A, B) if re.search(r"\bvs\b", row, re.I) else (B, A)
        games.append({
            "id": game_id(date.isoformat() if date else "", home, away),
            "date": date.isoformat() if date else "",
            "week": season_week(date) if date else None,
            "home": home, "away": away,
            "neutral": bool(venue),
            "venue": venue,
            "source": school,
        })

    if not saw_any_date:
        return [], False            # no dates anywhere -> do not trust this page
    return games, True


# =========================================================================
# DIFFING AND WRITING
# =========================================================================
def load_previous():
    if os.path.exists(SCHEDULE_FILE):
        with open(SCHEDULE_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    return []


def merge(previous, fresh, schools_ok):
    """
    Combine the old file with what was just read.

    A school that could not be read keeps every game it already had.
    A school that read cleanly has its games replaced.
    """
    keep = [g for g in previous if g.get("source") not in schools_ok]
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
    return added, moved, removed


def main():
    previous = load_previous()
    print(f"Previous schedule: {len(previous)} games")

    fresh, schools_ok, failed = [], set(), []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"))
        for school, url in SCHOOLS:
            try:
                games, ok = read_school(page, school, url)
            except Exception as exc:
                games, ok = [], False
                failed.append(f"{school}: {type(exc).__name__}")
                if not QUIET:
                    print(f"  {school:<20} ERROR {exc}")
            if ok:
                schools_ok.add(school)
                fresh.extend(games)
                if not QUIET:
                    print(f"  {school:<20} {len(games):>3} games")
            elif school not in [f.split(":")[0] for f in failed]:
                failed.append(f"{school}: page not readable")
                if not QUIET:
                    print(f"  {school:<20}   - not readable, keeping old data")
            time.sleep(PAUSE)
        browser.close()

    after = merge(previous, fresh, schools_ok)
    added, moved, removed = report(previous, after)

    with open(SCHEDULE_FILE, "w", encoding="utf-8") as fh:
        json.dump(after, fh, ensure_ascii=False, indent=1)

    print("\n" + "=" * 60)
    print(f"  read cleanly:      {len(schools_ok)} of {len(SCHOOLS)} schools")
    print(f"  games in file:     {len(previous)} -> {len(after)}")
    print(f"  added:             {len(added)}")
    print(f"  moved or changed:  {len(moved)}")
    print(f"  removed:           {len(removed)}")
    for g in added[:10]:
        print(f"    + {g['date']}  {g['away']} @ {g['home']}")
    for old, new in moved[:10]:
        print(f"    ~ {old['away']} @ {old['home']}:  {old['date']} -> {new['date']}")
    for g in removed[:10]:
        print(f"    - {g['date']}  {g['away']} @ {g['home']}")
    if failed:
        print(f"\n  {len(failed)} school(s) could not be read (their games were left alone):")
        for f in failed[:15]:
            print(f"    ! {f}")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
