"""
job_bot.py - finds new student / part-time jobs in Israel and sends a daily
digest to Telegram.

Sources:
  - LinkedIn public job search (no API key, no quota)
  - Drushim, AllJobs and JobMaster search pages (see ISRAELI_SITES)
  - Google search via SerpApi (optional, off by default - see USE_GOOGLE_SEARCH)

Usage:
    python job_bot.py              # search, send new jobs, update seen_jobs.json
    python job_bot.py --dry-run    # search and print only (no Telegram, no save)
    python job_bot.py --test       # send a test message to Telegram
    python job_bot.py --get-chat-id  # print chat IDs that messaged your bot
"""

import argparse
import html
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import requests
from dotenv import load_dotenv

# ============================================================
# Search settings - edit these
# ============================================================

# Only jobs posted in the last N days (all sources). 3 days covers days the
# bot didn't run; seen_jobs.json prevents getting the same job twice.
MAX_JOB_AGE_DAYS = 3

# ---- LinkedIn ----
# Each keyword is searched in LinkedIn's public job listings for Israel.
# Free and unlimited, so it can be a longer list.
LINKEDIN_KEYWORDS = [
    "Student Data Analyst",
    "Supply Chain Student",
    "Data Analyst Student",
    "BI Student",
    "Data Engineer Student",
    "Procurement Student",
    "Data Science Student",
    "Analyst Student Position",
    "Data Scientist Intern",
    "Industrial Engineering Student",
    "סטודנט תעשייה וניהול",
    "PMO Student",
    "Project Student",
    "Part Time Data Analyst",
    "Operations Student",
    "Quality Student",
    "Product Manager Student",
    "Logistics Student",
    "Product Student",
    "Information Systems Student",
    "סטודנט מערכות מידע",
    "סטודנט דאטה",
    # Defense companies: their own career sites block bots, so search their LinkedIn posts
    "Elbit Systems",
    "Israel Aerospace Industries",
    "Rafael Advanced Defense Systems",
]

# Result pages per keyword (10 jobs per page).
LINKEDIN_PAGES = 2

# ---- Israeli job sites ----
# Remove a site from this list to stop searching it.
ISRAELI_SITES = ["drushim", "alljobs", "jobmaster"]

# Each keyword is searched once on every site above (first results page).
ISRAELI_SITE_KEYWORDS = [
    "סטודנט תעשייה וניהול",
    "סטודנט דאטה",
    "סטודנט דאטה סיינס",
    "סטודנט מדעי הנתונים",
    "סטודנט אנליסט",
    "סטודנט מערכות מידע",
    "סטודנט ניהול פרויקטים",
    "סטודנט ניהול מוצר",
    "סטודנט רכש",
    "סטודנט איכות",
    "סטודנט תפעול",
    "סטודנט לוגיסטיקה",
    "סטודנט שרשרת אספקה",
    "סטודנט BI",
    "משרה חלקית אנליסט",
]

# ---- Google via SerpApi (optional) ----
# Off by default: Google returns very few job pages from the last 24h and
# each search takes ~80s. Set to True to also run SEARCH_QUERIES.
USE_GOOGLE_SEARCH = False

# Each query = 1 SerpApi search per run (free plan: 250 searches/month).
# 4 queries x 31 days = 124 searches, leaving plenty for manual tests.
# Results are limited to pages Google indexed in the last 24 hours (SEARCH_TIME).
SEARCH_QUERIES = [
    'site:il.linkedin.com/jobs/view/ ("student" OR "junior" OR "סטודנט") ("data analyst" OR "industrial engineering" OR "pmo")',
    'site:il.linkedin.com/jobs/view/ ("student" OR "junior") ("operations" OR "information systems" OR "project")',
    'site:drushim.co.il/job/ ("סטודנט" OR "ג\'וניור") ("תעשייה וניהול" OR "אנליסט" OR "מערכות מידע")',
    'site:alljobs.co.il/job/ ("סטודנט" OR "Junior") ("תעשייה וניהול" OR "Data Analyst" OR "PMO")',
]

# Google "tbs" time filter: qdr:d = last 24h, qdr:w = last week.
SEARCH_TIME = "qdr:d"

# Keyword matching (case-insensitive):
# - English keywords match whole words only, so "bi" won't match "mobile"
#   and "vp" won't match inside other words. List plurals explicitly.
# - Hebrew keywords match anywhere in the title, so prefixes like ו/ה/ב/ל
#   ("והנדסה", "בפרויקט") still match. "מחלק" covers both מחלקה and מחלקת.

# A result is kept only if it matches BOTH groups:
#   at least one ROLE keyword (checked in the title)
#   AND at least one LEVEL keyword (checked in the title or snippet)
#   AND no FULL_TIME keyword (title or snippet).

# Group A - professional field
ROLE_KEYWORDS = [
    "data", "נתונים", "דאטה", "דאטה סיינס", "מדעי הנתונים", "analyst", "אנליסט", "אנליסטית", "bi",
    "industrial", "תעשייה וניהול", "תעשיה וניהול", "חקר ביצועים",
    "pmo", "project", "projects", "פרויקט", "פרויקטים",
    "information systems", "מערכות מידע", "operations", "אופרציה",
    # Hebrew/English equivalents and core תעשייה וניהול fields
    "תפעול", "business intelligence", "supply chain", "שרשרת אספקה",
    "logistics", "לוגיסטיקה", "procurement", "purchasing", "רכש",
    "quality", "איכות", "erp", "priority", "פריוריטי",
    # product management. Hebrew is phrase-only, since "מוצר" alone also
    # matches warehouse/retail jobs ("סטודנט למחסן מוצרים").
    "product", "products", "ניהול מוצר", "מנהל מוצר", "מנהלת מוצר",
    "מנהל/ת מוצר", "מנהל.ת מוצר", "צוות מוצר", "צוות המוצר", "מחלקת מוצר",
]

# Group B - jobs a student can take alongside studies. Junior / graduate /
# entry-level roles are NOT here: they are almost always full-time (Dec 2026).
LEVEL_KEYWORDS = [
    "student", "students", "סטודנט", "סטודנטית", "intern", "internship", "מתמחה",
    "part time", "part-time", "משרה חלקית", "חלקית", "חצי משרה", "היקף חלקי",
]

# LEVEL keywords that count only in the title (none at the moment).
LEVEL_TITLE_ONLY = []

# Drop a result if its title or snippet says it's full-time.
FULL_TIME_KEYWORDS = ["full time", "full-time", "fulltime", "משרה מלאה", "היקף מלא"]

# Drop a result if its title contains any of these.
# Note: "manager" alone is intentionally NOT here, so roles like
# "Project Manager" / "PMO Project Manager" are kept.
EXCLUDE_KEYWORDS = [
    # seniority
    "senior", "sr", "lead", "leader", "team lead", "principal", "staff",
    "architect", "director", "head of", "vp", "vice president", "chief",
    "cto", "cio", "coo", "general manager", "group manager", "soc",
    "engineering manager", "senior manager",
    "בכיר", "בכירה", "ראש צוות", "ראש תחום", "ראש מחלק", "מנהל מחלק",
    "מנהלת מחלק", "מנהל/ת מחלק", "סמנכ\"ל", "סמנכ״ל", "סמנכל",
    # production planning (תפ"י)
    "planner", "planning and control", "production planning",
    "פלנר", "פלנרית", "תפי", "תפ\"י", "תפ״י", "תכנון ופיקוח",
    "תכנון ובקרת ייצור", "תכנון ובקרה",
    # customer service / sales / support
    "שירות לקוחות", "נציג", "נציגת", "נציג/ת", "מוקד", "טלמרקטינג",
    "מכירות", "sales", "sdr", "bdr", "customer service", "help desk", "תמיכה טכנית",
    # "product" roles that aren't product management
    "designer", "product testing", "tester", "מעצב", "מעצבת",
    # master's / PhD student positions (e.g. "Data Analyst - Msc Student position")
    "msc", "m.sc", "master's", "masters student", "master student", "phd", "ph.d",
    "תואר שני", "תואר שלישי", "דוקטורט",
    # environmental roles, which would otherwise pass via "איכות"
    "איכות הסביבה", "איכות סביבה",
    # legal roles (for law students, e.g. "Legal Operations Intern")
    "legal", "law", "משפטי", "משפטית", "משפטים", "עורך דין", "עורכת דין",
    # "Data Entry" would otherwise pass via "data" + "entry"
    "data entry", "הקלדה", "הקלדת נתונים",
]

# STRICT whitelist: a result is kept only if its URL (without "https://"
# and "www.") starts with one of these job-page prefixes. Everything else
# (Instagram, Facebook, home pages, blogs, other LinkedIn countries) is dropped.
ALLOWED_URL_PREFIXES = [
    "linkedin.com/jobs/view/",
    "il.linkedin.com/jobs/view/",
    "drushim.co.il/job/",
    "alljobs.co.il/job/",
    "alljobs.co.il/search/uploadsingle.aspx",  # AllJobs single-job pages
    "jobmaster.co.il",
]

# Drop a result if its title or URL mentions any of these (outside Israel).
# English entries match whole words only.
FOREIGN_LOCATIONS = [
    "singapore", "luxembourg", "calgary", "canada", "usa", "uk",
    "united states", "germany", "france", "australia", "remote worldwide",
    "india", "london",
    # extra coverage
    "united kingdom", "england", "toronto", "vancouver", "berlin", "munich",
    "paris", "netherlands", "amsterdam", "spain", "poland", "ireland",
    "dublin", "new york", "san francisco", "california", "texas",
    "bangalore", "bengaluru", "hyderabad", "remote us", "bangkok", "dubai",
    "ארה\"ב", "ארה״ב", "ארצות הברית", "בריטניה", "לונדון", "קנדה",
    "גרמניה", "הודו", "צרפת", "סינגפור",
]

# Drop a result if the company is one of these (training courses advertised
# as jobs, e.g. "הפכו ל-Data Analyst - לא נדרש ניסיון").
EXCLUDE_COMPANIES = [
    "experis academy", "john bryce", "ג'ון ברייס", "hackeru", "infinitylabs",
    "infinity labs", "naya",
]

# Drop a result if its title contains any of these (non-job pages).
JUNK_TITLE_KEYWORDS = ["דף הבית", "archives", "קרן", "סקר", "פורום", "קבוצה"]

# Forget jobs in seen_jobs.json after this many days (keeps the file small).
SEEN_RETENTION_DAYS = 90

# ============================================================

BASE_DIR = Path(__file__).resolve().parent
SEEN_FILE = BASE_DIR / "seen_jobs.json"
SERPAPI_URL = "https://serpapi.com/search.json"
TELEGRAM_MAX_LEN = 4000  # Telegram limit is 4096; keep some margin

load_dotenv(BASE_DIR / ".env")


def env(name):
    value = os.getenv(name, "").strip()
    if not value:
        sys.exit(f"Missing {name} in .env (see .env.example)")
    return value


# ---------- Fetching ----------

# Query-string params that only track clicks; dropped so the same job
# always maps to the same URL. Other params (e.g. AllJobs' JobID) are kept.
TRACKING_PARAMS = {"trk", "trackingid", "refid", "position", "pagenum",
                   "originalsubdomain", "src", "ref", "fbclid", "gclid"}

# Suffixes Google appends to page titles, e.g. "... | LinkedIn"
TITLE_SUFFIX = re.compile(r"\s*[|\-–]\s*(linkedin|drushim|דרושים|alljobs|אולג'ובס)[^|\-–]*$", re.I)


LINKEDIN_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
    "Accept-Language": "he-IL,he;q=0.9,en;q=0.8",
}


def _card_field_raw(card, pattern):
    match = re.search(pattern, card, re.S)
    return match.group(1) if match else ""


def _card_field(card, pattern):
    text = re.sub(r"<[^>]+>", " ", _card_field_raw(card, pattern))
    return html.unescape(" ".join(text.split()))


def linkedin_app_link(url):
    """il.linkedin.com/jobs/view/<slug>-<id> -> www.linkedin.com/jobs/view/<id>.
    The LinkedIn iOS/Android app opens www.linkedin.com job links directly,
    so tapping the link on a phone lands in the app instead of the browser."""
    match = re.search(r"/jobs/view/(?:[^/]*-)?(\d+)/?$", urlsplit(url).path)
    return f"https://www.linkedin.com/jobs/view/{match.group(1)}/" if match else url


def parse_linkedin_cards(page_html):
    jobs = []
    for card in page_html.split("<li")[1:]:
        link = re.search(r'class="base-card__full-link[^"]*"\s+href="([^"]+)"', card)
        if not link:
            continue
        jobs.append({
            "title": _card_field(card, r'base-search-card__title">(.*?)</h3>'),
            "company": _card_field(card, r'base-search-card__subtitle">(.*?)</h4>'),
            "location": _card_field(card, r'job-search-card__location">(.*?)</span>'),
            "date": _card_field(card, r'<time[^>]*datetime="([^"]+)"'),
            "link": linkedin_app_link(clean_url(html.unescape(link.group(1)))),
            "snippet": "",
            "source": "LinkedIn",
            "people_link": linkedin_people_link(card),
        })
    return jobs


def linkedin_people_link(card):
    """The company's LinkedIn "People" tab (its current employees), taken
    from the company link on the job card."""
    match = re.search(r'linkedin\.com/company/([^/?"]+)', card)
    if not match:
        return ""
    return f"https://www.linkedin.com/company/{match.group(1)}/people/"


# LinkedIn rate-limits (HTTP 429) quickly, especially from GitHub's servers.
# Spacing requests out avoids most 429s; retries back off progressively.
LINKEDIN_DELAY = (4, 7)          # random pause between requests, seconds
LINKEDIN_RETRY_WAITS = [15, 45]  # waits before each retry after a 429


def _linkedin_get(params):
    for wait in LINKEDIN_RETRY_WAITS + [None]:
        resp = requests.get(LINKEDIN_URL, params=params,
                            headers=BROWSER_HEADERS, timeout=30)
        if resp.status_code != 429 or wait is None:
            return resp
        print(f"  LinkedIn rate limit - waiting {wait}s")
        time.sleep(wait)


def fetch_linkedin(keyword):
    jobs = []
    for page in range(LINKEDIN_PAGES):
        params = {
            "keywords": keyword,
            "location": "Israel",
            "f_TPR": f"r{MAX_JOB_AGE_DAYS * 24 * 3600}",
            "start": page * 10,
        }
        resp = _linkedin_get(params)
        resp.raise_for_status()
        cards = parse_linkedin_cards(resp.text)
        jobs.extend(cards)
        time.sleep(random.uniform(*LINKEDIN_DELAY))
        if len(cards) < 10:
            break
    return jobs


# ---- Israeli job sites ----

AGE_UNITS = [("דק", 60), ("שע", 3600), ("ימים", 86400), ("יום", 86400),
             ("שבוע", 7 * 86400), ("חודש", 30 * 86400)]


def age_in_seconds(text):
    """Parse posting age like 'לפני 19 שעות', 'פורסם לפני 31 דקות',
    'לפני יום', 'אתמול' or '05/10/2026'. Returns None if unknown."""
    if "אתמול" in text:
        return 86400
    for unit, seconds in AGE_UNITS:
        # "לפני 3 ימים" anywhere, or a bare "3 ימים" (AllJobs' format)
        match = (re.search(rf"לפני\s*(\d+)?\s*{unit}", text)
                 or re.fullmatch(rf"\s*(\d+)\s*{unit}\S*\s*", text))
        if match:
            return int(match.group(1) or 1) * seconds
    match = re.search(r"(\d{1,2})[./](\d{1,2})[./](\d{4})", text)
    if match:
        day, month, year = map(int, match.groups())
        try:
            return (datetime.now() - datetime(year, month, day)).total_seconds()
        except ValueError:
            return None
    return None


def _texts(fragment):
    """All non-empty text nodes in an HTML fragment, in order."""
    fragment = re.sub(r"<(svg|script|style)\b.*?</\1>", "", fragment, flags=re.S)
    return [html.unescape(" ".join(t.split()))
            for t in re.findall(r">([^<>]+)<", fragment) if t.strip()]


def _get_page(url, params=None):
    resp = requests.get(url, params=params, headers=BROWSER_HEADERS, timeout=30)
    resp.raise_for_status()
    return resp.text


def fetch_drushim(keyword):
    page = _get_page(f"https://www.drushim.co.il/jobs/search/{quote(keyword)}/")
    jobs = []
    for card in page.split('data-nagish="job-card-item"')[1:]:
        link = re.search(r'job-card-details-link"[^>]*href="(/job/[^"]+)"', card)
        if not link:
            continue
        # Text order: title, company, location(s), experience, job type, age
        desc_start = re.search(r"<p\b", card)  # \b so "<path" (svg) doesn't match
        header = _texts(card[card.find("job-card-title"):
                             desc_start.start() if desc_start else len(card)])
        if len(header) < 3:
            continue
        age = next((t for t in reversed(header) if age_in_seconds(t) is not None), "")
        description = _card_field(card, r"<p\b[^>]*>(.*?)</p>")
        jobs.append({
            "title": header[0],
            "company": header[1],
            "location": header[2],
            "date": age,
            "age": age_in_seconds(age),
            "link": clean_url("https://www.drushim.co.il" + link.group(1)),
            "snippet": " ".join(header[3:]) + " " + description,
            "source": "דרושים",
        })
    return jobs


def fetch_alljobs(keyword):
    page = _get_page("https://www.alljobs.co.il/SearchResultsGuest.aspx",
                     {"page": 1, "position": "", "type": "", "freetxt": keyword})
    jobs = []
    for box in re.split(r'<div id="job-box-container\d+', page)[1:]:
        link = re.search(r'href="(/Search/UploadSingle\.aspx\?JobID=\d+)"', box)
        if not link:
            continue
        age = _card_field(box, r'job-content-top-date">(.*?)</div>')
        jobs.append({
            "title": _card_field(box, r"<h2[^>]*>(.*?)</h2>"),
            "company": _card_field(box, r'</h2>.*?<div class="T14">(.*?)</div>'),
            "location": ", ".join(_texts(_card_field_raw(
                box, r'job-content-top-location">(.*?)</div>'))[1:]),
            "date": age,
            "age": age_in_seconds(age),
            "link": clean_url("https://www.alljobs.co.il" + html.unescape(link.group(1))),
            "snippet": (_card_field(box, r'job-content-top-type">(.*?)</div>') + " "
                        + _card_field(box, r'job-content-top-desc[^"]*">(.*?)</div>')),
            "source": "AllJobs",
        })
    return jobs


def fetch_jobmaster(keyword):
    page = _get_page("https://www.jobmaster.co.il/jobs/", {"q": keyword})
    jobs = []
    for card in page.split('class="CardStyle JobItem')[1:]:
        link = re.search(r"href='(/jobs/checknum\.asp\?key=\d+)'", card)
        if not link:
            continue
        age = _card_field(card, r'<span class="Gray">(.*?)</span>')
        jobs.append({
            "title": _card_field(card, r'class="CardHeader[^"]*"[^>]*>(.*?)</a>'),
            "company": _card_field(card, r'CompanyNameLink"[^>]*>(.*?)</a>'),
            "location": _card_field(card, r'class="jobLocation">(.*?)</li>'),
            "date": age.replace("פורסם", "").strip(),
            "age": age_in_seconds(age),
            "link": clean_url("https://www.jobmaster.co.il" + link.group(1)),
            "snippet": " ".join([
                _card_field(card, r'class="jobType">(.*?)</li>'),
                _card_field(card, r'class="jobSuitableFor">(.*?)</li>'),
                _card_field(card, r'jobShortDescription[^"]*"[^>]*>(.*?)</div>'),
            ]),
            "source": "JobMaster",
        })
    return jobs


# site key -> (display name, fetcher)
ISRAELI_FETCHERS = {
    "drushim": ("דרושים", fetch_drushim),
    "alljobs": ("AllJobs", fetch_alljobs),
    "jobmaster": ("JobMaster", fetch_jobmaster),
}


def fetch_results(query, api_key):
    params = {
        "engine": "google",
        "q": query,
        "location": "Israel",
        "google_domain": "google.co.il",
        "gl": "il",
        "hl": "iw",
        "tbs": SEARCH_TIME,
        "api_key": api_key,
    }
    resp = requests.get(SERPAPI_URL, params=params, timeout=(10, 150))
    data = resp.json()
    if "error" in data:
        # "Google hasn't returned any results" is normal with a 24h filter
        print(f"  {data['error']}")
        return []
    resp.raise_for_status()
    return data.get("organic_results", [])


def clean_url(url):
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query)
             if k.lower() not in TRACKING_PARAMS and not k.lower().startswith("utm_")]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme, parts.netloc.lower(), path, urlencode(query), ""))


def source_name(result, url):
    domain = urlsplit(url).netloc.lower()
    if domain.startswith("www."):
        domain = domain[4:]
    return result.get("source") or domain


def normalize(result):
    url = clean_url(result.get("link", ""))
    return {
        "title": TITLE_SUFFIX.sub("", result.get("title", "")).strip(),
        "snippet": result.get("snippet", "").strip(),
        "source": source_name(result, url),
        "company": "",
        "location": "",
        "link": url,
        "date": result.get("date", ""),
    }


def _keyword_pattern(keyword):
    """Whole-word regex for Latin keywords, plain substring for Hebrew."""
    escaped = re.escape(keyword.lower())
    if re.search(r"[a-z]", keyword.lower()):
        return re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])")
    return re.compile(escaped)


FOREIGN_PATTERNS = [_keyword_pattern(k) for k in FOREIGN_LOCATIONS]
JUNK_PATTERNS = [_keyword_pattern(k) for k in JUNK_TITLE_KEYWORDS]
ROLE_PATTERNS = [_keyword_pattern(k) for k in ROLE_KEYWORDS]
LEVEL_PATTERNS = [_keyword_pattern(k) for k in LEVEL_KEYWORDS]
LEVEL_SNIPPET_PATTERNS = [_keyword_pattern(k) for k in LEVEL_KEYWORDS
                          if k not in LEVEL_TITLE_ONLY]
EXCLUDE_PATTERNS = [_keyword_pattern(k) for k in EXCLUDE_KEYWORDS]
EXCLUDE_COMPANY_PATTERNS = [_keyword_pattern(k) for k in EXCLUDE_COMPANIES]
FULL_TIME_PATTERNS = [_keyword_pattern(k) for k in FULL_TIME_KEYWORDS]


def is_allowed_url(url):
    parts = urlsplit(url.lower())
    host = parts.netloc[4:] if parts.netloc.startswith("www.") else parts.netloc
    path = f"{host}{parts.path}"
    if parts.query:
        path += f"?{parts.query}"
    return any(path.startswith(prefix) for prefix in ALLOWED_URL_PREFIXES)


def matches_filters(job):
    title = job["title"].lower()
    title_and_url = f"{title} {job['link'].lower()}"
    if not is_allowed_url(job["link"]):
        return False
    if any(p.search(title_and_url) for p in FOREIGN_PATTERNS):
        return False
    if any(p.search(title) for p in JUNK_PATTERNS):
        return False
    if any(p.search(title) for p in EXCLUDE_PATTERNS):
        return False
    if any(p.search(job["company"].lower()) for p in EXCLUDE_COMPANY_PATTERNS):
        return False
    if not any(p.search(title) for p in ROLE_PATTERNS):
        return False
    snippet = job["snippet"].lower()
    if not (any(p.search(title) for p in LEVEL_PATTERNS)
            or any(p.search(snippet) for p in LEVEL_SNIPPET_PATTERNS)):
        return False
    if any(p.search(f"{title} {snippet}") for p in FULL_TIME_PATTERNS):
        return False
    return True


# Company suffixes that one site shows and another drops
# ("תומר חברה ממשלתית" vs "תומר חברה ממשלתית בע\"מ").
COMPANY_SUFFIXES = re.compile(r'בע["״\']?מ|\b(?:ltd|limited|inc|llc|corp)\b\.?|\(il\)', re.I)


def fingerprint(job):
    """Same title + company = same job, even when found on two sites."""
    company = COMPANY_SUFFIXES.sub("", job["company"] or "")
    return "fp:" + re.sub(r"\W", "", f"{job['title']}|{company}".lower())


def legacy_fingerprint(job):
    """Fingerprint format used before company suffixes were stripped (Oct 2026).
    Still checked so jobs sent under the old format aren't sent again."""
    return "fp:" + re.sub(r"\W", "", f"{job['title']}|{job['company']}".lower())


# A job with the same title seen within this many days counts as the same job
# when the two company names can't be told apart (see same_company).
TITLE_DEDUPE_DAYS = 30
# Hebrew vs English company names only count as a match within this many days
# (cross-site copies show up together; later on it's likely another company).
CROSS_LANGUAGE_DAYS = 7
HEBREW_LETTER = re.compile(r"[\u0590-\u05ff]")


def title_key(title):
    return re.sub(r"\W", "", (title or "").lower())


def _company_key(company):
    return re.sub(r"\W", "", COMPANY_SUFFIXES.sub("", company or "").lower())


def same_company(a, b, days_apart=0):
    """True unless the two names clearly belong to different companies.
    Sites often leave the company empty (AllJobs) or write it in another
    language ("אלביט מערכות" vs "Elbit Systems Israel"), so those count as a match."""
    a, b = _company_key(a), _company_key(b)
    if not a or not b or a in b or b in a:
        return True
    cross_language = bool(HEBREW_LETTER.search(a)) != bool(HEBREW_LETTER.search(b))
    return cross_language and days_apart <= CROSS_LANGUAGE_DAYS


def build_title_index(seen):
    """{title key: [(company, days ago), ...]} of jobs sent in the last
    TITLE_DEDUPE_DAYS."""
    now = datetime.now()
    index = {}
    for key, rec in seen.items():
        # Records from before Oct 2026 have no company field: skip them
        if key.startswith("fp:") or "company" not in rec:
            continue
        try:
            days_ago = (now - datetime.fromisoformat(rec["seen_at"])).days
        except (KeyError, ValueError):
            continue
        if days_ago <= TITLE_DEDUPE_DAYS:
            index.setdefault(title_key(rec.get("title")), []).append(
                (rec.get("company"), days_ago))
    return index


def is_title_duplicate(job, index):
    return any(same_company(job["company"], company, days_ago)
               for company, days_ago in index.get(title_key(job["title"]), []))


def _add_jobs(jobs, candidates):
    kept = 0
    max_age = MAX_JOB_AGE_DAYS * 86400
    fingerprints = {fingerprint(j) for j in jobs.values()}
    titles = {}
    for j in jobs.values():
        titles.setdefault(title_key(j["title"]), []).append((j["company"], 0))
    for job in candidates:
        if (not job["link"] or job["link"] in jobs or fingerprint(job) in fingerprints
                or is_title_duplicate(job, titles)):
            continue
        if job.get("age") is not None and job["age"] > max_age:
            continue
        if matches_filters(job):
            jobs[job["link"]] = job
            fingerprints.add(fingerprint(job))
            titles.setdefault(title_key(job["title"]), []).append((job["company"], 0))
            kept += 1
    print(f"  {len(candidates)} results, {kept} kept")
    return len(candidates)


def collect_jobs(api_key):
    """Returns (matching jobs, {source name: number of raw results})."""
    jobs = {}
    counts = {}

    def run(source, label, fetch):
        print(f"{source}: {label}")
        try:
            counts[source] = counts.get(source, 0) + _add_jobs(jobs, fetch())
        except requests.RequestException as e:
            counts.setdefault(source, 0)
            print(f"  request failed: {e}")

    for keyword in LINKEDIN_KEYWORDS:
        run("LinkedIn", keyword, lambda: fetch_linkedin(keyword))

    for site in ISRAELI_SITES:
        name, fetch_site = ISRAELI_FETCHERS[site]
        for keyword in ISRAELI_SITE_KEYWORDS:
            run(name, keyword, lambda: fetch_site(keyword))
            time.sleep(1.5)

    if USE_GOOGLE_SEARCH:
        for query in SEARCH_QUERIES:
            run("Google", query,
                lambda: [normalize(r) for r in fetch_results(query, api_key)])
            time.sleep(1)
    return list(jobs.values()), counts


# ---------- Seen jobs ----------

def load_seen():
    if not SEEN_FILE.exists():
        return {}
    try:
        return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        print("seen_jobs.json is corrupted - starting fresh")
        return {}


def save_seen(seen):
    cutoff = (datetime.now() - timedelta(days=SEEN_RETENTION_DAYS)).isoformat()
    seen = {k: v for k, v in seen.items() if v.get("seen_at", "") >= cutoff}
    tmp = SEEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(seen, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SEEN_FILE)


# ---------- Telegram ----------

# Waits (seconds) before each retry when Telegram doesn't answer.
TELEGRAM_RETRY_WAITS = [5, 20]


def send_telegram(text, token, chat_id):
    """Retries network errors and Telegram outages (429/5xx). After a read
    timeout the message may already have arrived, so a retry can repeat one
    message; crashing is worse, since the next run would resend all the jobs."""
    for wait in TELEGRAM_RETRY_WAITS + [None]:
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "link_preview_options": {"is_disabled": True},
                },
                timeout=30,
            )
        except (requests.ConnectionError, requests.Timeout) as ex:
            if wait is None:
                raise
            problem = type(ex).__name__  # the full error can contain the token
        else:
            if resp.ok:
                return
            if wait is None or not (resp.status_code == 429 or resp.status_code >= 500):
                raise RuntimeError(f"Telegram error {resp.status_code}: {resp.text}")
            problem = f"error {resp.status_code}"
        print(f"Telegram {problem} - retrying in {wait}s")
        time.sleep(wait)


def format_job(i, job):
    e = html.escape
    lines = [f"<b>{i}. {e(job['title'] or 'ללא כותרת')}</b>"]
    if job["company"]:
        lines.append(f"🏢 {e(job['company'])}")
    if job["location"]:
        lines.append(f"📍 {e(job['location'])}")
    source = job["source"] + (f" · {job['date']}" if job["date"] else "")
    lines.append(f"🌐 {e(source)}")
    lines.append(f'🔗 <a href="{e(job["link"], quote=True)}">לצפייה והגשה</a>')
    if job.get("people_link"):
        lines.append(f'👥 <a href="{e(job["people_link"], quote=True)}">'
                     f'עובדים ב-{e(job["company"] or "החברה")}</a>')
    elif job["company"]:
        # Other sites don't link to LinkedIn: search the company there, then
        # open its "People" tab. (A people search by name also matches
        # unrelated profiles that just contain the word.)
        search = ("https://www.linkedin.com/search/results/companies/?keywords="
                  + quote(COMPANY_SUFFIXES.sub("", job["company"]).strip()))
        lines.append(f'👥 <a href="{e(search, quote=True)}">{e(job["company"])} ב-LinkedIn</a>'
                     " ← לשונית People")
    return "\n".join(lines)


# Note asking an employee to pass the CV on. One text for every job, so it can
# be copied once and reused. LinkedIn allows 200 characters in a connection
# note on a free account.
REFERRAL_NOTE = ("שלום, שמי יוגב, סטודנט שנה ג' להנדסת תעשייה וניהול. ראיתי שיש "
                 "משרה פתוחה בחברה שבה אתה עובד, ואשמח לדעת אם אפשר להגיש דרכך "
                 "את קורות החיים שלי, כדי להגדיל את הסיכויים שלי להתקבל. תודה רבה!")


def build_messages(jobs):
    """Split the digest into chunks that fit Telegram's message limit."""
    header = f"📋 <b>{len(jobs)} משרות חדשות</b> · {datetime.now():%d/%m/%Y}\n\n"
    if any(job["company"] or job.get("people_link") for job in jobs):
        header += ("✉️ הודעה לעובדים (לחיצה מעתיקה, מדביקים בבקשת חיבור לעובד מ-👥):\n"
                   f"<code>{html.escape(REFERRAL_NOTE)}</code>\n\n")
    messages, current = [], header
    for i, job in enumerate(jobs, 1):
        block = format_job(i, job) + "\n\n"
        if len(current) + len(block) > TELEGRAM_MAX_LEN:
            messages.append(current)
            current = ""
        current += block
    if current.strip():
        messages.append(current)
    return messages


def print_chat_ids(token):
    resp = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=30)
    updates = resp.json().get("result", [])
    if not updates:
        print("No messages found. Send any message to your bot in Telegram, then retry.")
        return
    chats = {}
    for u in updates:
        msg = u.get("message") or u.get("channel_post") or {}
        chat = msg.get("chat")
        if chat:
            chats[chat["id"]] = chat.get("username") or chat.get("title") or chat.get("first_name")
    for chat_id, name in chats.items():
        print(f"Chat ID: {chat_id}  ({name})")


# ---------- Main ----------

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="print only, don't send or save")
    parser.add_argument("--test", action="store_true", help="send a test Telegram message")
    parser.add_argument("--get-chat-id", action="store_true", help="show your Telegram chat ID")
    args = parser.parse_args()

    if args.get_chat_id:
        print_chat_ids(env("TELEGRAM_BOT_TOKEN"))
        return

    if args.test:
        send_telegram("✅ הבוט מחובר! סיכום המשרות היומי יגיע לכאן.",
                      env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID"))
        print("Test message sent.")
        return

    api_key = env("SERPAPI_KEY") if USE_GOOGLE_SEARCH else None
    if not args.dry_run:
        token, chat_id = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")

    seen = load_seen()
    jobs, counts = collect_jobs(api_key)
    title_index = build_title_index(seen)
    new_jobs = [j for j in jobs
                if j["link"] not in seen and fingerprint(j) not in seen
                and legacy_fingerprint(j) not in seen
                and not is_title_duplicate(j, title_index)]
    sources_line = " · ".join(f"{name}: {n}" + (" ⚠️" if n == 0 else "")
                              for name, n in counts.items())
    print(f"Results per source: {sources_line}")
    print(f"Found {len(jobs)} matching jobs, {len(new_jobs)} new.")

    if args.dry_run:
        for i, job in enumerate(new_jobs, 1):
            where = " | ".join(x for x in (job["company"], job["location"]) if x)
            print(f"{i}. [{job['source']}] {job['title']} | {where}\n   {job['link']}")
        return

    if not new_jobs:
        # The "no new jobs" status arrives at most once a day: the first empty
        # run of the day sends it, later ones stay silent. (GitHub often starts
        # scheduled runs hours late, so which cron fired says little about the
        # time of day.)
        today = datetime.now(ZoneInfo("Asia/Jerusalem")).strftime("%Y-%m-%d")
        if seen.get("_status", {}).get("date") == today and sum(counts.values()) > 0:
            print("Nothing new - status already sent today, staying quiet.")
            return
        # Send a short status so a quiet day is distinguishable from a broken run
        if sum(counts.values()) == 0:
            status = ("⚠️ <b>לא התקבלו תוצאות מהחיפוש היום</b>\n"
                      "ייתכן שהאתרים חסמו את הבקשות. כדאי לבדוק את הלוג ב-GitHub Actions.")
        else:
            status = (f"✅ נבדק היום ({datetime.now():%d/%m/%Y}): אין משרות חדשות.\n"
                      f"תוצאות שנסרקו: {html.escape(sources_line)}")
        send_telegram(status, token, chat_id)
        # No "link"/"company" fields, so readers of the job records skip it
        seen["_status"] = {"date": today, "seen_at": datetime.now().isoformat()}
        save_seen(seen)
        print("Nothing new - status message sent.")
        return

    for message in build_messages(new_jobs):
        send_telegram(message, token, chat_id)
        time.sleep(1)

    # Mark as seen only after a successful send
    now = datetime.now().isoformat()
    for job in new_jobs:
        # company/location/link are read by the local "apply" Claude task
        record = {"title": job["title"], "source": job["source"], "seen_at": now,
                  "company": job["company"], "location": job["location"],
                  "link": job["link"]}
        seen[job["link"]] = record
        seen[fingerprint(job)] = record
    save_seen(seen)
    print(f"Sent {len(new_jobs)} jobs to Telegram.")


if __name__ == "__main__":
    main()
