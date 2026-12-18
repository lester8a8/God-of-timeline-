#!/usr/bin/env python3
"""
Telegram Public Channel Aggregator & Deduplicator Bot
-----------------------------------------------------
Reads public Telegram channels via web preview (t.me/s/<channel>),
deduplicates exact and near-duplicate posts (Levels 1 & 2, with optional
Level 3 Gemini semantic check), sorts new posts chronologically, and sends
them to a private Telegram channel via the Bot API.
"""

from __future__ import annotations

import difflib
import hashlib
import html
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, Tag

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("tg-dedup-bot")

BASE_DIR = Path(__file__).resolve().parent
CHANNELS_FILE = BASE_DIR / "channels.txt"
STATE_FILE = BASE_DIR / "state.json"

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TARGET_CHAT_ID = os.environ.get("TELEGRAM_TARGET_CHAT_ID", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

SIMILARITY_THRESHOLD = float(os.environ.get("SIMILARITY_THRESHOLD", "0.78"))
DEDUP_WINDOW_HOURS = int(os.environ.get("DEDUP_WINDOW_HOURS", "72"))
MAX_RECENT_POSTS = int(os.environ.get("MAX_RECENT_POSTS", "500"))
INITIAL_POSTS_PER_CHANNEL = int(os.environ.get("INITIAL_POSTS_PER_CHANNEL", "2"))
MIN_TEXT_LEN_FOR_FUZZY = int(os.environ.get("MIN_TEXT_LEN_FOR_FUZZY", "25"))
REQUEST_TIMEOUT = 20

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Common boilerplate phrases frequently appended by Persian Telegram channels
BOILERPLATE_PATTERNS = [
    r"عضویت در کانال.*",
    r"لینک عضویت.*",
    r"برای دیدن.*کلیک کنید.*",
    r"به ما بپیوندید.*",
    r"کانال رسمی.*",
    r"منبع\s*:\s*.*",
    r"فوروارد به دوستان.*",
]

ARABIC_TO_PERSIAN = str.maketrans(
    {
        "ي": "ی",
        "ى": "ی",
        "ئ": "ی",
        "ك": "ک",
        "ة": "ه",
        "ؤ": "و",
        "أ": "ا",
        "إ": "ا",
        "ٱ": "ا",
        "۰": "0",
        "۱": "1",
        "۲": "2",
        "۳": "3",
        "۴": "4",
        "۵": "5",
        "۶": "6",
        "۷": "7",
        "۸": "8",
        "۹": "9",
        "٠": "0",
        "١": "1",
        "٢": "2",
        "٣": "3",
        "٤": "4",
        "٥": "5",
        "٦": "6",
        "٧": "7",
        "٨": "8",
        "٩": "9",
        "\u200c": " ",  # ZWNJ
        "\u200f": "",
        "\u200e": "",
        "\u0640": "",   # Tatweel
    }
)


@dataclass
class Post:
    channel: str
    msg_id: int
    timestamp: float
    post_url: str
    text: str = ""
    photos: list[str] = field(default_factory=list)
    videos: list[str] = field(default_factory=list)

    @property
    def has_media(self) -> bool:
        return bool(self.photos or self.videos)


def normalize_channel_name(raw: str) -> str:
    """Convert @name, t.me/name, t.me/s/name into clean channel username."""
    s = raw.strip()
    if not s or s.startswith("#"):
        return ""
    s = re.sub(r"^https?://", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^(www\.)?t\.me/(s/)?", "", s, flags=re.IGNORECASE)
    s = s.split("?")[0].split("/")[0].lstrip("@").strip()
    return s.lower() if re.fullmatch(r"[A-Za-z0-9_]{4,64}", s) else ""


def load_channel_routes(
    path: Path = CHANNELS_FILE,
    default_chat_id: str = TARGET_CHAT_ID,
) -> list[tuple[str, str]]:
    """
    Parse channels.txt into a list of (channel_username, target_chat_id).
    Supports optional section headers like [-1001234567890] to route
    different channels to separate private Telegram channels.
    """
    if not path.exists():
        logger.warning("Channels file not found: %s", path)
        return []
    routes: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    current_target = default_chat_id.strip()

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        header_match = re.fullmatch(r"\[\s*(-?\d+|@[A-Za-z0-9_]{4,64})\s*\]", line)
        if header_match:
            current_target = header_match.group(1).strip()
            continue
        name = normalize_channel_name(line)
        if name and current_target:
            key = (name, current_target)
            if key not in seen:
                seen.add(key)
                routes.append(key)
    return routes


def load_state(path: Path = STATE_FILE) -> dict[str, Any]:
    if not path.exists():
        return {"last_ids": {}, "recent_posts": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("State must be a JSON object")
        data.setdefault("last_ids", {})
        data.setdefault("recent_posts", [])
        return data
    except Exception as exc:
        logger.error("Failed to read state.json (%s); starting fresh.", exc)
        return {"last_ids": {}, "recent_posts": []}


def save_state(state: dict[str, Any], path: Path = STATE_FILE) -> None:
    now_ts = time.time()
    cutoff = now_ts - (DEDUP_WINDOW_HOURS * 3600)
    recent = [
        item for item in state.get("recent_posts", []) if item.get("ts", 0) >= cutoff
    ]
    if len(recent) > MAX_RECENT_POSTS:
        recent = recent[-MAX_RECENT_POSTS:]
    state["recent_posts"] = recent
    path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def normalize_text(text: str) -> str:
    """Clean text for Level 1 (exact) & Level 2 (fuzzy) deduplication."""
    if not text:
        return ""
    s = text.translate(ARABIC_TO_PERSIAN).lower()

    # Remove Arabic diacritics
    s = re.sub(r"[\u0610-\u061a\u064b-\u065f\u0670]", "", s)

    # Remove URLs, @usernames, #hashtags
    s = re.sub(r"https?://\S+|www\.\S+|t\.me/\S+", " ", s)
    s = re.sub(r"@[A-Za-z0-9_]+", " ", s)
    s = re.sub(r"#\S+", " ", s)

    # Drop common channel boilerplate lines
    cleaned_lines: list[str] = []
    for line in s.splitlines():
        ln = line.strip()
        if not ln:
            continue
        if any(re.match(pat, ln) for pat in BOILERPLATE_PATTERNS):
            continue
        cleaned_lines.append(ln)
    s = " ".join(cleaned_lines)

    # Keep only Persian/Arabic/Latin letters, digits, and spaces (strips emojis & punctuation)
    s = re.sub(r"[^\w\s\u0600-\u06ff]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def text_hash(norm_text: str) -> str:
    return hashlib.sha256(norm_text.encode("utf-8")).hexdigest()[:24]


def compute_similarity(a: str, b: str) -> float:
    """Blend SequenceMatcher ratio and token Jaccard similarity."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0

    tokens_a = set(a.split())
    tokens_b = set(b.split())
    if not tokens_a or not tokens_b:
        return 0.0
    jaccard = len(tokens_a & tokens_b) / len(tokens_a | tokens_b)

    # Fast pre-filter: if very few tokens overlap and lengths differ hugely, skip expensive ratio
    len_ratio = min(len(a), len(b)) / max(len(a), len(b))
    if jaccard < 0.25 and len_ratio < 0.5:
        return jaccard

    # Catch copy-pasted posts where another channel appends an extra sentence/footer
    overlap_ratio = len(tokens_a & tokens_b) / min(len(tokens_a), len(tokens_b))
    if min(len(tokens_a), len(tokens_b)) >= 6 and overlap_ratio >= 0.90:
        return max(0.85, overlap_ratio)

    seq_ratio = difflib.SequenceMatcher(None, a, b).ratio()
    return max(seq_ratio, (seq_ratio * 0.6 + jaccard * 0.4))


def is_semantic_duplicate_gemini(new_text: str, candidates: list[str]) -> bool:
    """
    Optional Level 3 deduplication using Gemini free tier REST API.
    Only runs when GEMINI_API_KEY is configured and recent candidates exist.
    """
    if not GEMINI_API_KEY or not new_text or not candidates:
        return False

    recent_sample = "\n---\n".join(c[:350] for c in candidates[-12:])
    prompt = (
        "آیا خبر/پست جدید زیر دقیقاً همان خبر یا موضوع یکی از پست‌های قبلی است "
        "(حتی با بازنویسی یا جملات متفاوت)؟ فقط یک کلمه جواب بده: YES یا NO.\n\n"
        f"پست جدید:\n{new_text[:500]}\n\n"
        f"پست‌های قبلی:\n{recent_sample}"
    )
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-2.0-flash:generateContent?key={GEMINI_API_KEY}"
    )
    try:
        resp = requests.post(
            url,
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.0, "maxOutputTokens": 5},
            },
            timeout=15,
        )
        if resp.status_code != 200:
            logger.warning("Gemini API returned %s; skipping Level 3 check.", resp.status_code)
            return False
        answer = (
            resp.json()
            .get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
            .strip()
            .upper()
        )
        return answer.startswith("YES")
    except Exception as exc:
        logger.warning("Gemini Level 3 check failed: %s", exc)
        return False


def check_duplicate(
    post: Post,
    norm_text: str,
    recent_posts: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Return (is_dup, reason)."""
    # Media-only post without text: deduplicate by media URL signature
    if not norm_text:
        if not post.has_media:
            return True, "empty"
        media_sig = text_hash("|".join(sorted(post.photos + post.videos)))
        for item in recent_posts:
            if item.get("hash") == media_sig:
                return True, "exact-media"
        return False, media_sig

    digest = text_hash(norm_text)

    # Level 1: exact normalized text match
    for item in recent_posts:
        if item.get("hash") == digest:
            return True, "level1-exact"

    # Level 2: fuzzy similarity match (skip very short texts)
    if len(norm_text) >= MIN_TEXT_LEN_FOR_FUZZY:
        candidates_for_ai: list[str] = []
        for item in recent_posts:
            prev_text = item.get("norm_text", "")
            if len(prev_text) < MIN_TEXT_LEN_FOR_FUZZY:
                continue
            sim = compute_similarity(norm_text, prev_text)
            if sim >= SIMILARITY_THRESHOLD:
                return True, f"level2-fuzzy({sim:.2f})"
            if sim >= 0.25:
                candidates_for_ai.append(prev_text)

        # Optional Level 3: AI semantic check when GEMINI_API_KEY is provided
        if GEMINI_API_KEY and candidates_for_ai:
            if is_semantic_duplicate_gemini(norm_text, candidates_for_ai):
                return True, "level3-semantic"

    return False, digest


def _extract_bg_url(style: str) -> str:
    match = re.search(r"url\(['\"]?(.*?)['\"]?\)", style)
    return html.unescape(match.group(1)) if match else ""


def _parse_message_element(channel: str, el: Tag) -> Post | None:
    data_post = el.get("data-post", "")
    if "/" not in data_post:
        return None
    try:
        msg_id = int(data_post.split("/")[-1])
    except ValueError:
        return None

    time_tag = el.select_one(".tgme_widget_message_date time")
    if not time_tag or not time_tag.get("datetime"):
        return None
    dt_str = time_tag["datetime"].replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(dt_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ts = dt.timestamp()
    except ValueError:
        return None

    post_url = f"https://t.me/{channel}/{msg_id}"

    # Extract text with clean line breaks
    text_el = el.select_one(".tgme_widget_message_text")
    text = ""
    if text_el:
        for br in text_el.find_all("br"):
            br.replace_with("\n")
        text = text_el.get_text().strip()

    # Extract photos
    photos: list[str] = []
    for photo_el in el.select(".tgme_widget_message_photo_wrap"):
        style = photo_el.get("style", "")
        url = _extract_bg_url(style)
        if url:
            photos.append(urljoin("https://t.me", url))

    # Extract videos
    videos: list[str] = []
    for vid_el in el.select("video[src]"):
        src = vid_el.get("src", "").strip()
        if src:
            videos.append(urljoin("https://t.me", src))

    return Post(
        channel=channel,
        msg_id=msg_id,
        timestamp=ts,
        post_url=post_url,
        text=text,
        photos=photos,
        videos=videos,
    )


def parse_channel_html(channel: str, page_html: str) -> list[Post]:
    soup = BeautifulSoup(page_html, "html.parser")
    posts: list[Post] = []
    for el in soup.select(".tgme_widget_message"):
        post = _parse_message_element(channel, el)
        if post:
            posts.append(post)
    posts.sort(key=lambda p: (p.timestamp, p.msg_id))
    return posts


def fetch_channel_posts(channel: str, session: requests.Session) -> list[Post]:
    url = f"https://t.me/s/{channel}"
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            logger.warning("Channel @%s returned HTTP %s", channel, resp.status_code)
            return []
        return parse_channel_html(channel, resp.text)
    except Exception as exc:
        logger.warning("Failed to fetch @%s: %s", channel, exc)
        return []


def tg_api_call(
    session: requests.Session,
    method: str,
    payload: dict[str, Any],
    max_retries: int = 3,
) -> dict[str, Any] | None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    for attempt in range(max_retries):
        try:
            resp = session.post(url, json=payload, timeout=REQUEST_TIMEOUT)
            data = resp.json()
            if data.get("ok"):
                return data
            if resp.status_code == 429:
                retry_after = int(data.get("parameters", {}).get("retry_after", 5))
                logger.warning("Rate limited by Telegram; sleeping %ss.", retry_after)
                time.sleep(retry_after + 1)
                continue
            logger.warning("Telegram API %s failed: %s", method, data.get("description"))
            return None
        except Exception as exc:
            logger.warning("Telegram API %s error (attempt %d): %s", method, attempt + 1, exc)
            time.sleep(2)
    return None


def _build_footer(post: Post) -> str:
    return f"\n\n📌 منبع: @{post.channel}\n🔗 {post.post_url}"


def _send_text_chunks(session: requests.Session, target_chat_id: str, text: str) -> bool:
    limit = 4000
    chunks = [text[i : i + limit] for i in range(0, len(text), limit)] or [""]
    ok = True
    for chunk in chunks:
        res = tg_api_call(
            session,
            "sendMessage",
            {
                "chat_id": target_chat_id,
                "text": chunk,
                "disable_web_page_preview": False,
            },
        )
        if not res:
            ok = False
        time.sleep(0.4)
    return ok


def send_post(session: requests.Session, post: Post, target_chat_id: str) -> bool:
    footer = _build_footer(post)
    full_text = f"{post.text}{footer}" if post.text else f"📌 منبع: @{post.channel}\n🔗 {post.post_url}"

    # Case 1: Multiple photos (album)
    if len(post.photos) >= 2:
        caption = full_text if len(full_text) <= 1024 else ""
        media = []
        for idx, photo_url in enumerate(post.photos[:10]):
            item: dict[str, Any] = {"type": "photo", "media": photo_url}
            if idx == 0 and caption:
                item["caption"] = caption
            media.append(item)
        res = tg_api_call(session, "sendMediaGroup", {"chat_id": target_chat_id, "media": media})
        if res:
            if not caption:
                return _send_text_chunks(session, target_chat_id, full_text)
            return True
        # Fallback to text message if Telegram rejects media URLs
        return _send_text_chunks(session, target_chat_id, full_text)

    # Case 2: Single photo
    if len(post.photos) == 1:
        caption = full_text if len(full_text) <= 1024 else ""
        payload: dict[str, Any] = {"chat_id": target_chat_id, "photo": post.photos[0]}
        if caption:
            payload["caption"] = caption
        res = tg_api_call(session, "sendPhoto", payload)
        if res:
            if not caption:
                return _send_text_chunks(session, target_chat_id, full_text)
            return True
        return _send_text_chunks(session, target_chat_id, full_text)

    # Case 3: Video
    if post.videos:
        caption = full_text if len(full_text) <= 1024 else ""
        payload = {"chat_id": target_chat_id, "video": post.videos[0]}
        if caption:
            payload["caption"] = caption
        res = tg_api_call(session, "sendVideo", payload)
        if res:
            if not caption:
                return _send_text_chunks(session, target_chat_id, full_text)
            return True
        return _send_text_chunks(session, target_chat_id, full_text)

    # Case 4: Text only
    return _send_text_chunks(session, target_chat_id, full_text)


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("Missing TELEGRAM_BOT_TOKEN environment variable.")

    routes = load_channel_routes(default_chat_id=TARGET_CHAT_ID)
    if not routes:
        logger.info("No channels with target chat IDs configured in channels.txt. Exiting.")
        return

    state = load_state()
    last_ids: dict[str, int] = state["last_ids"]
    recent_posts: list[dict[str, Any]] = state["recent_posts"]

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    # Fetch each unique source channel once, even if routed to multiple targets
    cache: dict[str, list[Post]] = {}
    new_items: list[tuple[Post, str]] = []
    for channel, target_chat_id in routes:
        if channel not in cache:
            cache[channel] = fetch_channel_posts(channel, session)
        posts = cache[channel]
        if not posts:
            continue

        last_id = int(last_ids.get(channel, 0))
        if last_id == 0:
            candidates = posts[-INITIAL_POSTS_PER_CHANNEL:] if INITIAL_POSTS_PER_CHANNEL > 0 else []
            if not candidates:
                continue
        else:
            candidates = [p for p in posts if p.msg_id > last_id]

        if candidates:
            logger.info("Found %d new post(s) in @%s -> %s", len(candidates), channel, target_chat_id)
            for p in candidates:
                new_items.append((p, target_chat_id))

    # Update last seen ID for every fetched channel
    for channel, posts in cache.items():
        if not posts:
            continue
        max_seen = max(p.msg_id for p in posts)
        last_id = int(last_ids.get(channel, 0))
        if max_seen > last_id:
            last_ids[channel] = max_seen

    if not new_items:
        logger.info("No new posts across %d route(s).", len(routes))
        save_state(state)
        return

    # Sort all new posts strictly by publication time
    new_items.sort(key=lambda item: (item[0].timestamp, item[0].channel, item[0].msg_id))

    sent_count = 0
    dup_count = 0
    for post, target_chat_id in new_items:
        norm = normalize_text(post.text)
        is_dup, reason_or_hash = check_duplicate(post, norm, recent_posts)
        if is_dup:
            dup_count += 1
            logger.info("Skipped duplicate @%s/%d (%s)", post.channel, post.msg_id, reason_or_hash)
            continue

        ok = send_post(session, post, target_chat_id)
        if ok:
            sent_count += 1
            recent_posts.append(
                {
                    "ts": post.timestamp,
                    "hash": reason_or_hash,
                    "norm_text": norm[:600],
                    "channel": post.channel,
                    "msg_id": post.msg_id,
                    "target": target_chat_id,
                }
            )
            logger.info("Sent @%s/%d -> %s", post.channel, post.msg_id, target_chat_id)
            time.sleep(1.0)  # Gentle pacing to avoid Telegram flood limits
        else:
            logger.error("Failed to send @%s/%d -> %s", post.channel, post.msg_id, target_chat_id)

    save_state(state)
    logger.info("Done. Sent: %d | Duplicates skipped: %d", sent_count, dup_count)


if __name__ == "__main__":
    main()
