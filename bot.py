import html
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from email.utils import format_datetime
from urllib.parse import urlparse

import feedparser
import requests

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "@thebriefingroom99").strip()

X_API_KEY = os.getenv("X_API_KEY", "").strip()
X_API_SECRET = os.getenv("X_API_SECRET", "").strip()
X_ACCESS_TOKEN = os.getenv("X_ACCESS_TOKEN", "").strip()
X_ACCESS_TOKEN_SECRET = os.getenv("X_ACCESS_TOKEN_SECRET", "").strip()

MANUAL_POST_PATH = "manual_post.json"
MANUAL_CATEGORIES = ("POLITICS", "MACRO", "STOCKS", "CRYPTO", "NEWS")

DB_PATH = "seen_items.db"
FEED_JSON_PATH = "public/feed.json"
RSS_XML_PATH = "public/rss.xml"
SITE_URL = "https://briefing-room-dtv.pages.dev"
MAX_FEED_ITEMS = 120
MAX_POSTS_PER_RUN = 8

FEEDS = [
    # CRYPTO
    ("CRYPTO", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("CRYPTO", "https://cointelegraph.com/rss"),
    ("CRYPTO", "https://www.theblock.co/rss.xml"),
    ("CRYPTO", "https://decrypt.co/feed"),
    # STOCKS & MARKETS
    ("STOCKS", "https://feeds.content.dowjones.io/public/rss/mw_marketpulse"),
    ("STOCKS", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
    ("STOCKS", "https://finance.yahoo.com/news/rssindex"),
    # MACRO & ECONOMY
    ("MACRO", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258"),
    ("MACRO", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664"),
    # POLITICS & TECH / AI
    ("POLITICS", "https://rss.politico.com/politics-news.xml"),
    ("POLITICS", "https://www.theverge.com/rss/index.xml"),
]

BLOCKED_PHRASES = (
    "should i ",
    "retirement",
    "annuity",
    "mortgage rates",
    "credit card",
    "how to save",
    "my husband",
    "my wife",
    "personal finance",
    "opinion:",
    "horoscope",
    "wordle",
    "sponsored",
)

HIGH_SIGNAL_KEYWORDS = (
    "just in", "breaking", "surges", "plunges", "crashes", "wiped out",
    "selloff", "rally", "odds", "polymarket", "kalshi", "liquidat",
    "bitcoin", "btc", "ethereum", "eth", "solana", "sol", "xrp",
    "fed", "powell", "fomc", "cpi", "inflation", "interest rate", "tariff",
    "treasury", "recession", "gdp", "jobs report", "unemployment",
    "sec", "etf", "blackrock", "goldman", "jpmorgan", "morgan stanley",
    "nvidia", "nvda", "apple", "aapl", "tesla", "tsla", "microsoft", "msft",
    "amazon", "amzn", "meta", "google", "alphabet", "openai", "anthropic",
    "neuralink", "spacex", "ai", "ipo", "earnings", "billion", "trillion",
    "white house", "congress", "senate", "trump", "sanctions", "oil", "gold"
)

URGENT_TRIGGERS = (
    "plunges", "crashes", "wiped out", "surges", "selloff",
    "warns", "odds", "sec ", "fed ", "tariff", "billion",
    "trillion", "liquidat", "emergency", "approved", "rejects"
)


def init_db() -> tuple[sqlite3.Connection, str]:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS seen (
            link TEXT PRIMARY KEY,
            title TEXT,
            category TEXT,
            created_at TEXT
        )
        """
    )

    cols = [row[1] for row in conn.execute("PRAGMA table_info(seen)").fetchall()]
    if "link" in cols:
        key_col = "link"
    elif cols:
        key_col = cols[0]
    else:
        key_col = "link"

    for col_name in ("title", "category", "created_at"):
        if col_name not in cols:
            conn.execute(f"ALTER TABLE seen ADD COLUMN {col_name} TEXT")

    conn.commit()
    return conn, key_col


def is_seen(conn: sqlite3.Connection, key_col: str, link: str) -> bool:
    cur = conn.execute(f"SELECT 1 FROM seen WHERE {key_col} = ?", (link,))
    return cur.fetchone() is not None


def mark_seen(conn: sqlite3.Connection, key_col: str, link: str, title: str, category: str) -> None:
    conn.execute(
        f"INSERT OR IGNORE INTO seen ({key_col}, title, category, created_at) VALUES (?, ?, ?, ?)",
        (link, title, category, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()


def clean_text(raw: str) -> str:
    text = html.unescape(raw or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(text.split()).strip()


def is_high_signal(title: str) -> bool:
    t = title.lower()
    if any(bad in t for bad in BLOCKED_PHRASES):
        return False
    return any(good in t for good in HIGH_SIGNAL_KEYWORDS)


def detect_category(title: str, default_cat: str) -> str:
    t = title.lower()
    if any(k in t for k in ("bitcoin", "btc", "ethereum", "eth", "solana", "sol", "xrp", "crypto", "polymarket", "stablecoin", "defi")):
        return "CRYPTO"
    if any(k in t for k in ("fed", "powell", "cpi", "inflation", "gdp", "treasury", "recession", "unemployment", "yield", "oil", "gold")):
        return "MACRO"
    if any(k in t for k in ("white house", "senate", "congress", "trump", "election", "tariff", "sanctions", "pentagon")):
        return "POLITICS"
    if any(k in t for k in ("stock", "nasdaq", "s&p", "dow", "nvda", "nvidia", "aapl", "apple", "tsla", "tesla", "ipo", "earnings", "goldman", "jpmorgan")):
        return "STOCKS"
    return default_cat


def format_headline(title: str) -> str:
    clean = clean_text(title)
    if not clean.upper().startswith(("JUST IN:", "BREAKING:")):
        if any(w in clean.lower() for w in URGENT_TRIGGERS):
            clean = f"JUST IN: {clean}"
    return clean


def extract_image(entry) -> str:
    media_content = entry.get("media_content") or []
    for m in media_content:
        url = (m.get("url") or "").strip()
        if url.startswith("http"):
            return url

    media_thumb = entry.get("media_thumbnail") or []
    for m in media_thumb:
        url = (m.get("url") or "").strip()
        if url.startswith("http"):
            return url

    for enc in entry.get("enclosures") or []:
        url = (enc.get("href") or enc.get("url") or "").strip()
        if url.startswith("http") and any(ext in url.lower() for ext in (".jpg", ".jpeg", ".png", ".webp")):
            return url

    summary_html = entry.get("summary") or entry.get("description") or ""
    match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', summary_html, re.IGNORECASE)
    if match and match.group(1).startswith("http"):
        return match.group(1).strip()

    return ""


def extract_source(link: str) -> str:
    try:
        host = urlparse(link).netloc.lower()
        return host.removeprefix("www.").upper() or "BRIEFING"
    except Exception:
        return "BRIEFING"


def send_telegram(headline: str, category: str, link: str, image_url: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return

    escaped_title = html.escape(headline)
    escaped_cat = html.escape(category)
    escaped_link = html.escape(link)

    caption = (
        f"<b>{escaped_title}</b>\n\n"
        f"#{escaped_cat} • <a href=\"{escaped_link}\">Source</a>\n"
        f"@thebriefingroom99"
    )

    if image_url:
        photo_resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto",
            data={
                "chat_id": TELEGRAM_CHAT_ID,
                "photo": image_url,
                "caption": caption,
                "parse_mode": "HTML",
            },
            timeout=15,
        )
        if photo_resp.ok:
            return

    requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
        data={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": caption,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        },
        timeout=15,
    )


def split_x_thread(text: str, limit: int = 280) -> list:
    """Split text into <=limit-char chunks, in order. Chunks are
    consecutive substrings, so joining them reproduces the text exactly."""
    chunks = []
    rest = text
    while rest:
        if len(rest) <= limit:
            chunks.append(rest)
            break
        cut = max(rest.rfind("\n", 0, limit), rest.rfind(" ", 0, limit))
        if cut <= 0:
            cut = limit
        else:
            cut += 1  # keep the break character with this chunk
        chunks.append(rest[:cut])
        rest = rest[cut:]
    return chunks


def send_x_thread(text: str) -> None:
    """Post text to X as a thread if it exceeds 280 chars.
    Best-effort: never raises, never truncates."""
    if not (X_API_KEY and X_API_SECRET and X_ACCESS_TOKEN and X_ACCESS_TOKEN_SECRET):
        print("X credentials missing, skipping X")
        return
    try:
        import tweepy
    except Exception as exc:
        print(f"X post error (tweepy import failed): {exc}")
        return
    try:
        client = tweepy.Client(
            consumer_key=X_API_KEY,
            consumer_secret=X_API_SECRET,
            access_token=X_ACCESS_TOKEN,
            access_token_secret=X_ACCESS_TOKEN_SECRET,
        )
        chunks = split_x_thread(text)
        reply_to = None
        for chunk in chunks:
            if reply_to is None:
                resp = client.create_tweet(text=chunk)
            else:
                resp = client.create_tweet(text=chunk, in_reply_to_tweet_id=reply_to)
            reply_to = resp.data.get("id") if getattr(resp, "data", None) else None
            if reply_to is None:
                print("X post error: no tweet id returned; stopping thread")
                return
        print(f"Posted to X ({len(chunks)} tweet(s)).")
    except Exception as exc:
        print(f"X post error: {exc}")


def send_telegram_manual(text: str, image_url: str) -> None:
    """Send a manual post to Telegram exactly as written: no category
    hashtag footer, no @handle footer, so it matches the X post.
    Raises if the send fails, so the manual file is kept, not dropped."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    if image_url:
        if len(text) <= 1024:
            resp = requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto",
                data={"chat_id": TELEGRAM_CHAT_ID, "photo": image_url, "caption": text},
                timeout=15,
            )
            if resp.ok:
                return
        else:
            requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto",
                data={"chat_id": TELEGRAM_CHAT_ID, "photo": image_url},
                timeout=15,
            )
    resp = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
        data={"chat_id": TELEGRAM_CHAT_ID, "text": text, "disable_web_page_preview": False},
        timeout=15,
    )
    if not resp.ok:
        raise RuntimeError(f"Telegram send failed: HTTP {resp.status_code}")


def handle_manual_post(conn, key_col, new_items, posted_count):
    """Post manual_post.json once to Telegram (+ X thread, best-effort).
    Returns the updated posted_count. Deletes the file only after the
    Telegram send succeeds; a malformed file or missing credentials
    leaves it in place."""
    if not os.path.exists(MANUAL_POST_PATH):
        return posted_count
    try:
        with open(MANUAL_POST_PATH, "r", encoding="utf-8") as f:
            manual = json.load(f)
    except Exception as exc:
        print(f"Manual post error: could not read {MANUAL_POST_PATH}: {exc}")
        return posted_count
    if not isinstance(manual, dict):
        print(f"Manual post error: {MANUAL_POST_PATH} is not a JSON object; leaving file in place")
        return posted_count
    raw_title = manual.get("title")
    if not isinstance(raw_title, str) or not raw_title.strip():
        print(f"Manual post error: {MANUAL_POST_PATH} has no non-empty title; leaving file in place")
        return posted_count
    # Preserve newlines as written; strip only blank lines at the ends.
    title_lines = raw_title.split("\n")
    while title_lines and not title_lines[0].strip():
        title_lines.pop(0)
    while title_lines and not title_lines[-1].strip():
        title_lines.pop()
    headline = "\n".join(title_lines)
    if not headline.strip():
        print(f"Manual post error: {MANUAL_POST_PATH} title is blank; leaving file in place")
        return posted_count
    category = str(manual.get("category") or "NEWS").strip().upper()
    if category not in MANUAL_CATEGORIES:
        category = "NEWS"
    link = str(manual.get("link") or SITE_URL).strip() or SITE_URL
    image_url = str(manual.get("image") or "").strip()
    source = extract_source(link) if link != SITE_URL else "The Briefing Room"
    # One shared text for both destinations: same wording, same link.
    shared_text = headline if link == SITE_URL else f"{headline}\n\n{link}"
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Manual post error: Telegram credentials missing; leaving manual_post.json in place")
        return posted_count
    try:
        send_telegram_manual(shared_text, image_url)
    except Exception as exc:
        print(f"Manual post Telegram error: {exc}")
        return posted_count
    posted_count += 1
    send_x_thread(shared_text)
    new_items.append({
        "title": headline,
        "category": category,
        "source": source,
        "link": link,
        "image": image_url,
        "published": datetime.now(timezone.utc).isoformat(),
    })
    if link != SITE_URL:
        mark_seen(conn, key_col, link, headline, category)
    try:
        os.remove(MANUAL_POST_PATH)
        print("Manual post sent to Telegram; manual_post.json removed.")
    except Exception as exc:
        print(f"Manual post warning: sent but could not delete {MANUAL_POST_PATH}: {exc}")
    return posted_count


def load_existing_feed() -> list:
    if not os.path.exists(FEED_JSON_PATH):
        return []
    try:
        with open(FEED_JSON_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else data.get("items", [])
    except Exception:
        return []


def save_rss(items: list) -> None:
    os.makedirs(os.path.dirname(RSS_XML_PATH), exist_ok=True)
    now_rfc = format_datetime(datetime.now(timezone.utc))
    xml_items = []

    for item in items[:30]:
        raw_title = item.get("title") or ""
        raw_link = (item.get("link") or SITE_URL).strip() or SITE_URL
        raw_cat = item.get("category") or "NEWS"
        raw_source = item.get("source") or "The Briefing Room"

        title = html.escape(raw_title)
        link = html.escape(raw_link)
        cat = html.escape(raw_cat)
        source = html.escape(raw_source)
        description = html.escape(f"{raw_title} — {raw_link} (via {raw_source} | #{raw_cat})")

        raw_pub = item.get("published") or ""
        try:
            pub_dt = datetime.fromisoformat(raw_pub.replace("Z", "+00:00"))
            pub_rfc = format_datetime(pub_dt)
        except Exception:
            pub_rfc = now_rfc

        xml_items.append(
            f"    <item>\n"
            f"      <title>{title}</title>\n"
            f"      <link>{link}</link>\n"
            f"      <guid isPermaLink=\"true\">{link}</guid>\n"
            f"      <category>{cat}</category>\n"
            f"      <description>{description}</description>\n"
            f"      <pubDate>{pub_rfc}</pubDate>\n"
            f"    </item>"
        )

    rss_content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        "  <channel>\n"
        "    <title>The Briefing Room</title>\n"
        f"    <link>{SITE_URL}</link>\n"
        "    <description>Live Politics, Macro, Stocks &amp; Crypto Dispatches</description>\n"
        f"    <lastBuildDate>{now_rfc}</lastBuildDate>\n"
        + "\n".join(xml_items)
        + "\n  </channel>\n</rss>\n"
    )

    with open(RSS_XML_PATH, "w", encoding="utf-8") as f:
        f.write(rss_content)


def save_feed(items: list) -> None:
    os.makedirs(os.path.dirname(FEED_JSON_PATH), exist_ok=True)
    trimmed = items[:MAX_FEED_ITEMS]
    with open(FEED_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(trimmed, f, ensure_ascii=False, indent=2)
    save_rss(trimmed)


def main() -> None:
    conn, key_col = init_db()
    existing_items = load_existing_feed()
    new_items = []
    posted_count = 0
    posted_count = handle_manual_post(conn, key_col, new_items, posted_count)

    headers = {"User-Agent": "Mozilla/5.0 (compatible; TheBriefingRoomBot/1.0)"}

    for default_cat, feed_url in FEEDS:
        try:
            resp = requests.get(feed_url, headers=headers, timeout=15)
            parsed = feedparser.parse(resp.content)
        except Exception as exc:
            print(f"Feed error ({feed_url}): {exc}")
            continue

        for entry in parsed.entries[:15]:
            link = (entry.get("link") or "").strip()
            raw_title = clean_text(entry.get("title") or "")
            if not link or not raw_title:
                continue

            if is_seen(conn, key_col, link):
                continue

            if not is_high_signal(raw_title):
                mark_seen(conn, key_col, link, raw_title, default_cat)
                continue

            category = detect_category(raw_title, default_cat)
            headline = format_headline(raw_title)
            image_url = extract_image(entry)
            source = extract_source(link)
            published_iso = datetime.now(timezone.utc).isoformat()

            mark_seen(conn, key_col, link, headline, category)

            item = {
                "title": headline,
                "category": category,
                "source": source,
                "link": link,
                "image": image_url,
                "published": published_iso,
            }
            new_items.append(item)

            if posted_count < MAX_POSTS_PER_RUN:
                try:
                    send_telegram(headline, category, link, image_url)
                    posted_count += 1
                    time.sleep(1.5)
                except Exception as exc:
                    print(f"Telegram send error: {exc}")

    if new_items:
        merged = new_items + existing_items
        save_feed(merged)
        print(f"Added {len(new_items)} new items ({posted_count} sent to Telegram).")
    else:
        save_rss(existing_items)
        print("No new high-signal items found (rss.xml synced).")

    conn.close()


if __name__ == "__main__":
    main()
    
