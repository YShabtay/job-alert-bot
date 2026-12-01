"""
telegram_groups.py - reads new posts from Telegram groups you are a member of
(using your own Telegram account, read-only), keeps the ones that look like
student/junior jobs in your fields, and sends them to you through the job bot.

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


def post_key(text):
    """Same job reposted in another group = same start of the title line.
    Channels add the company differently ("X at Global-e", "X – Global-e"),
    so only the first 40 letters of the first line are compared."""
    first_line = text.strip().split("\n", 1)[0]
    return re.sub(r"\W", "", first_line.lower())[:40]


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
# Signs that a post without "student"/"junior" still suits a student.
STUDENT_FRIENDLY = [
    "משרה חלקית", "חצי משרה", "היקף חלקי", "50%", "ימים בשבוע",
    "ימי עבודה בשבוע", "גמישות", "גמיש", "ללא ניסיון", "ללא צורך בניסיון",
    "ניסיון לא חובה", "אין צורך בניסיון", "part time", "part-time",
    "no experience",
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


def is_relevant(text):
    """Job-post version of job_bot.matches_filters for free-text posts:
    the first line acts as the title, the whole post as the description.
    Looser than the bot: a post without "student"/"junior" is kept too if it
    is part-time or needs no experience, and doesn't ask for 2+ years."""
    lower = text.lower()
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
    if (any(p.search(first_line) for p in bot.LEVEL_PATTERNS)
            or any(p.search(lower) for p in bot.LEVEL_SNIPPET_PATTERNS)):
        return True
    # No "student"/"junior": keep only part-time or no-experience posts that
    # a student can actually take.
    if needs_experience(lower):
        return False
    if MANAGER_RE.search(first_line) and not MANAGER_OK_RE.search(first_line):
        return False
    return any(p.search(lower) for p in STUDENT_FRIENDLY_PATTERNS)


# Digest channels post several jobs in one message, each starting with one of
# these markers ("🔹 Junior BI Developer ..."). Each job is filtered on its own.
# Matched against the UTF-16 "surrogate" form of the text (see split_items).
ITEM_MARKERS = re.compile("|".join(re.escape(add_surrogate(m)) for m in ["🔹", "🆕", "💼"]))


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
    starts = [m.start() for m in ITEM_MARKERS.finditer(st)]
    spans = ([(a, b) for a, b in zip(starts, starts[1:] + [len(st)])]
             if len(starts) >= 2 else [(0, len(st))])
    items = []
    for a, b in spans:
        url = None
        for entity in msg.entities or []:
            if a <= entity.offset < b:
                url = _entity_url(entity, st)
                if url:
                    break
        items.append((del_surrogate(st[a:b]).strip(), url))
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


async def collect(client, links, state):
    posts = []
    sent = set(state.get("_sent", []))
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
                key_text = post_key(text)
                if key_text in sent:
                    continue
                sent.add(key_text)
                found += 1
                posts.append({
                    "group": getattr(chat, "title", "") or link,
                    "date": msg.date.astimezone().strftime("%d/%m %H:%M"),
                    "text": text,
                    "link": url or message_link(chat, msg.id),
                })
        state[key] = {"title": getattr(chat, "title", ""), "last_id": newest}
        print(f"{getattr(chat, 'title', link)}: {found} matching posts")
    state["_sent"] = list(sent)[-SENT_MEMORY:]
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
