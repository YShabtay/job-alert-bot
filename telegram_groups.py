"""
telegram_groups.py - reads new posts from Telegram groups you are a member of
(using your own Telegram account, read-only), keeps the ones that look like
student / part-time jobs in your fields, and sends them to you through the job bot.

Runs on this Mac only (the login session gives full access to your account,
so it must never be uploaded). Scheduled by launchd: at login and every 3 hours.

Setup (once):
    1. my.telegram.org -> API development tools -> put TELEGRAM_API_ID and
       TELEGRAM_API_HASH in .env
    2. TELEGRAM_GROUP_LINKS in .env: invite links, comma separated
    3. .venv/bin/python telegram_groups.py --login   (enter the code Telegram sends)

Usage:
    python telegram_groups.py            # read, filter, send, save
    python telegram_groups.py --dry-run  # print matches, don't send or save
"""

import argparse
import asyncio
import html
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telethon import TelegramClient
from telethon.helpers import add_surrogate, del_surrogate
from telethon.tl.functions.messages import CheckChatInviteRequest
from telethon.tl.types import MessageEntityTextUrl, MessageEntityUrl

import job_bot as bot

BASE_DIR = Path(__file__).resolve().parent
SESSION_FILE = BASE_DIR / "telegram_user"  # Telethon adds ".session"
STATE_FILE = BASE_DIR / "telegram_groups_state.json"

# On the first run of a group, look back this many days.
FIRST_RUN_DAYS = bot.MAX_JOB_AGE_DAYS
# Max messages read per group per run (safety limit).
MAX_MESSAGES = 500
# Characters of each post shown in the Telegram digest.
PREVIEW_CHARS = 350
# How many sent posts to remember for cross-group dedupe.
SENT_MEMORY = 1000
# Jobs the GitHub bot already sent (LinkedIn, Drushim, ...), so a group post
# of the same job isn't sent again. The repository is public.
BOT_SEEN_URL = ("https://raw.githubusercontent.com/YShabtay/job-alert-bot/"
                "main/state/seen_jobs.json")
# "Title at Company", "Title - Company", "Title | Company", "Title @ Company"
TITLE_COMPANY_SPLIT = re.compile(r"\s(?:at|@|[-–—|])\s", re.I)


def invite_hash(link):
    m = re.search(r"(?:t\.me|telegram\.me)/(?:\+|joinchat/)([\w-]+)", link)
    return m.group(1) if m else None


async def resolve_group(client, link):
    """Return the chat entity for an invite link (or public @username link)."""
    h = invite_hash(link)
    if h:
        info = await client(CheckChatInviteRequest(h))
        chat = getattr(info, "chat", None)
        if chat is None:
            raise RuntimeError(f"not a member of the group behind {link}")
        return chat
    return await client.get_entity(link)


def title_and_company(text):
    """Splits the first line of a post into (job title, company or "")."""
    first_line = text.strip().split("\n", 1)[0]
    parts = TITLE_COMPANY_SPLIT.split(first_line, maxsplit=1)
    return parts[0].strip(), (parts[1].strip() if len(parts) > 1 else "")


def same_title(a, b):
    """Equal title keys, or one cut short ("fraudanalyststudent" vs
    "fraudanalyststudentposition"), as long as the shorter isn't too generic."""
    short, long_ = sorted((a, b), key=len)
    return short == long_ or (len(short) >= 15 and long_.startswith(short))


def already_sent(title, company, sent):
    """sent: [{"title": key, "company": ..., "date": ISO}, ...]"""
    key = bot.title_key(title)
    now = datetime.now()
    for rec in sent:
        if not same_title(key, rec["title"]):
            continue
        days_ago = (now - datetime.fromisoformat(rec["date"])).days
        if days_ago <= bot.TITLE_DEDUPE_DAYS and bot.same_company(
                company, rec["company"], days_ago):
            return True
    return False


def load_bot_titles():
    """Title index of jobs the GitHub bot sent (empty if it can't be fetched)."""
    try:
        resp = bot.requests.get(BOT_SEEN_URL, timeout=20)
        resp.raise_for_status()
        return bot.build_title_index(resp.json())
    except Exception as ex:  # the groups still get checked, just without this
        print(f"Couldn't load the bot's sent jobs: {ex}")
        return {}


def message_link(chat, msg_id):
    username = getattr(chat, "username", None)
    if username:
        return f"https://t.me/{username}/{msg_id}"
    return f"https://t.me/c/{chat.id}/{msg_id}"  # works for group members


# Extra role words for job groups: industrial engineering roles that are a good
# first step into tech, on top of job_bot.ROLE_KEYWORDS.
EXTRA_ROLE_KEYWORDS = [
    "או\"ש", "או״ש", "ארגון ושיטות", "תהליכים", "הטמעה", "erp", "crm",
    "בקר/ית", "בקר/ת", "בקר.ית", "בקרת פרויקטים", "מהנדס/ת תעשייה",
    "מהנדס תעשייה", "מהנדסת תעשייה", "יעילות", "שיפור תהליכים", "lean",
]
EXTRA_ROLE_PATTERNS = [bot._keyword_pattern(k) for k in EXTRA_ROLE_KEYWORDS]

# Posts that ask for real experience are dropped even without a seniority word:
# "3 שנות ניסיון", "2-3 years", "ניסיון של 4 שנים", "מנוסה".
EXPERIENCE_RE = re.compile(
    r"(\d+)\s*\+?\s*(?:-\s*\d+\s*)?(?:שנות|שנים|שנ'|years|yrs)"
    r"|ניסיון של\s*(\d+)")
EXPERIENCED_WORDS = [bot._keyword_pattern(k) for k in
                     ["מנוסה", "מנוסים", "מנוסות", "experienced"]]
# Signs that a post without "student" still suits a student.
# Part-time signals. "No experience" / "flexible" alone aren't enough:
# those posts are usually full-time.
STUDENT_FRIENDLY = [
    "משרה חלקית", "חצי משרה", "היקף חלקי", "50%", "part time", "part-time",
    "מתאים לסטודנטים", "מתאימה לסטודנטים", "מתאים גם לסטודנטים",
    "גמישות בשעות", "בהתאם למערכת הלימודים", "בהתאם ללימודים",
]
STUDENT_FRIENDLY_PATTERNS = [bot._keyword_pattern(k) for k in STUDENT_FRIENDLY]
# Research positions for master's/PhD students, and office-manager roles.
NOT_A_JOB_PATTERNS = [bot._keyword_pattern(k) for k in
                      ["תואר שני", "תזה", "דוקטורט", "מלגה", "phd", "thesis",
                       "office manager", "office manger", "מנהל/ת משרד", "מנהלת משרד",
                       "מנהל משרד"]]
# Manager titles are kept only for project / product / PMO roles.
MANAGER_RE = re.compile(r"מנהל|לנהל|manager")
MANAGER_OK_RE = re.compile(r"פרויקט|מוצר|pmo|project|product")


def needs_experience(lower):
    for m in EXPERIENCE_RE.finditer(lower):
        years = int(m.group(1) or m.group(2))
        if years >= 2:
            return True
    return any(p.search(lower) for p in EXPERIENCED_WORDS)


# Channel boilerplate that would match a role word: "ציון איכות: 86/100" is the
# channel's own score for the post, not a quality job.
BOILERPLATE_RE = re.compile(r"ציון איכות[^\n]*")


def is_relevant(text):
    """Job-post version of job_bot.matches_filters for free-text posts:
    the first line acts as the title, the whole post as the description.
    Looser than the bot: a post without "student" is kept too if it says it
    is part-time / fits students and doesn't ask for 2+ years."""
    lower = BOILERPLATE_RE.sub("", text).lower()
    first_line = lower.strip().split("\n", 1)[0]
    if any(p.search(first_line) for p in bot.EXCLUDE_PATTERNS):
        return False
    if any(p.search(lower) for p in bot.EXCLUDE_COMPANY_PATTERNS):
        return False
    if any(p.search(lower) for p in bot.FOREIGN_PATTERNS):
        return False
    if any(p.search(lower) for p in NOT_A_JOB_PATTERNS):
        return False
    if not any(p.search(lower) for p in bot.ROLE_PATTERNS + EXTRA_ROLE_PATTERNS):
        return False
    if any(p.search(lower) for p in bot.FULL_TIME_PATTERNS):
        return False
    if (any(p.search(first_line) for p in bot.LEVEL_PATTERNS)
            or any(p.search(lower) for p in bot.LEVEL_SNIPPET_PATTERNS)):
        return True
    # No "student": keep only part-time posts a student can actually take.
    if needs_experience(lower):
        return False
    if MANAGER_RE.search(first_line) and not MANAGER_OK_RE.search(first_line):
        return False
    return any(p.search(lower) for p in STUDENT_FRIENDLY_PATTERNS)


# Digest channels post several jobs in one message, each starting with one of
# these markers ("🔹 Junior BI Developer ..."). Each job is filtered on its own.
# Matched against the UTF-16 "surrogate" form of the text (see split_items).
ITEM_MARKERS = re.compile("|".join(re.escape(add_surrogate(m)) for m in ["🔹", "🆕", "💼"]))

# Another digest format: lettered jobs, each with a company line below it
# ("ב. Data Analyst Student" / "🏢 Elbit · 📍 חיפה"), grouped by area ("▪️ מרכז (3)").
BIDI = "\u200e\u200f\u202a-\u202e\u2066-\u2069"
LETTERED_ITEM = re.compile(
    rf"^[{BIDI}\s]*[א-ת]{{1,2}}\.[ \t{BIDI}]+(?=[^\n]+\n[{BIDI}\s]*{add_surrogate('🏢')})", re.M)
AREA_HEADER = re.compile(rf"^[{BIDI}\s]*▪[^\n]*$", re.M)
BIDI_RE = re.compile(f"[{BIDI}]")


def _entity_url(entity, surrogate_text):
    if isinstance(entity, MessageEntityTextUrl):
        return entity.url
    if isinstance(entity, MessageEntityUrl):
        return del_surrogate(surrogate_text[entity.offset:entity.offset + entity.length])
    return None


def split_items(msg):
    """Return [(text, url)] for a message: one entry per job in digest
    posts, otherwise the whole post. url is the first link inside that job."""
    text = msg.message or ""
    if not text:
        return []
    # Entity offsets count UTF-16 units, so work on the surrogate form.
    st = add_surrogate(text)
    lettered = [m.end() for m in LETTERED_ITEM.finditer(st)]
    starts = lettered or [m.start() for m in ITEM_MARKERS.finditer(st)]
    spans = (list(zip(starts, starts[1:] + [len(st)]))
             if lettered or len(starts) >= 2 else [(0, len(st))])
    items = []
    for a, b in spans:
        url = None
        for entity in msg.entities or []:
            if a <= entity.offset < b:
                url = _entity_url(entity, st)
                if url:
                    break
        item = st[a:b]
        if lettered:
            # drop the next area's header and the next job's letter ("ג.")
            item = AREA_HEADER.split(item, maxsplit=1)[0]
            item = re.sub(rf"\n[{BIDI}\s]*[א-ת]{{1,2}}\.[\s{BIDI}]*$", "", item)
            item = BIDI_RE.sub("", item)
        items.append((del_surrogate(item).strip(), url))
    return items


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def build_messages(posts):
    e = html.escape
    header = f"💬 <b>קבוצות טלגרם · {len(posts)} משרות</b> · {datetime.now():%d/%m/%Y}\n\n"
    messages, current = [], header
    for i, post in enumerate(posts, 1):
        preview = post["text"].strip()
        if len(preview) > PREVIEW_CHARS:
            preview = preview[:PREVIEW_CHARS].rstrip() + "…"
        block = (f"<b>{i}. {e(post['group'])}</b> · {post['date']}\n{e(preview)}\n"
                 f'🔗 <a href="{e(post["link"], quote=True)}">לצפייה במשרה</a>\n\n')
        if len(current) + len(block) > bot.TELEGRAM_MAX_LEN:
            messages.append(current)
            current = ""
        current += block
    if current.strip():
        messages.append(current)
    return messages


def load_sent(state):
    """Sent posts of the last TITLE_DEDUPE_DAYS. Older state kept a plain list
    of 40-letter keys; those are kept for two more weeks as titles with no company."""
    sent = state.get("_sent", [])
    legacy_date = (datetime.now() - timedelta(days=bot.TITLE_DEDUPE_DAYS - 14)
                   ).isoformat(timespec="seconds")
    sent = [r if isinstance(r, dict) else {"title": r, "company": "", "date": legacy_date}
            for r in sent]
    cutoff = (datetime.now() - timedelta(days=bot.TITLE_DEDUPE_DAYS)).isoformat()
    return [r for r in sent if r["date"] >= cutoff]


async def collect(client, links, state):
    posts = []
    sent = load_sent(state)
    bot_titles = load_bot_titles()
    now = datetime.now().isoformat(timespec="seconds")
    since = datetime.now(timezone.utc) - timedelta(days=FIRST_RUN_DAYS)
    for link in links:
        try:
            chat = await resolve_group(client, link)
        except Exception as ex:  # keep going with the other groups
            print(f"{link}: {ex}")
            continue
        key = str(chat.id)
        last_id = state.get(key, {}).get("last_id")
        newest = last_id or 0
        kwargs = {"min_id": last_id} if last_id else {}
        found = 0
        async for msg in client.iter_messages(chat, limit=MAX_MESSAGES, **kwargs):
            if not last_id and msg.date < since:
                break
            newest = max(newest, msg.id)
            for text, url in split_items(msg):
                if not is_relevant(text):
                    continue
                title, company = title_and_company(text)
                if (already_sent(title, company, sent) or bot.is_title_duplicate(
                        {"title": title, "company": company}, bot_titles)):
                    continue
                sent.append({"title": bot.title_key(title), "company": company,
                             "date": now})
                found += 1
                posts.append({
                    "group": getattr(chat, "title", "") or link,
                    "date": msg.date.astimezone().strftime("%d/%m %H:%M"),
                    "text": text,
                    "link": url or message_link(chat, msg.id),
                })
        state[key] = {"title": getattr(chat, "title", ""), "last_id": newest}
        print(f"{getattr(chat, 'title', link)}: {found} matching posts")
    state["_sent"] = sent[-SENT_MEMORY:]
    posts.reverse()  # oldest first
    return posts


async def run(args):
    client = TelegramClient(str(SESSION_FILE), int(bot.env("TELEGRAM_API_ID")),
                            bot.env("TELEGRAM_API_HASH"))
    if args.login:
        await client.start()  # asks for phone number and login code
        me = await client.get_me()
        print(f"Logged in as {me.first_name}. The script can now run on its own.")
        await client.disconnect()
        os.chmod(f"{SESSION_FILE}.session", 0o600)
        return

    await client.connect()
    if not await client.is_user_authorized():
        raise SystemExit("Not logged in. Run: .venv/bin/python telegram_groups.py --login")
    links = [l.strip() for l in os.getenv("TELEGRAM_GROUP_LINKS", "").split(",") if l.strip()]
    if not links:
        raise SystemExit("TELEGRAM_GROUP_LINKS is empty in .env")

    state = load_state()
    posts = await collect(client, links, state)
    await client.disconnect()

    if args.dry_run:
        for post in posts:
            print(f"\n--- {post['group']} {post['date']}\n{post['text'][:300]}")
        return
    if posts:
        token, chat_id = bot.env("TELEGRAM_BOT_TOKEN"), bot.env("TELEGRAM_CHAT_ID")
        for message in build_messages(posts):
            bot.send_telegram(message, token, chat_id)
    save_state(state)  # only after sending, so a failed send is retried next run
    print(f"Sent {len(posts)} posts")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--login", action="store_true", help="log in once (interactive)")
    parser.add_argument("--dry-run", action="store_true", help="print only, don't send or save")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
