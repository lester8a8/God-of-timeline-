#!/usr/bin/env python3
"""
Telegram Public Channel Aggregator & Deduplicator Bot
-----------------------------------------------------
1. Reads public Telegram channels via web preview (t.me/s/<channel>).
2. Filters out ads/spam (rule-based + optional Gemini AI check).
3. Deduplicates exact, near-duplicate, and paraphrased posts (Levels 1-3).
4. Replaces an earlier shorter duplicate with a significantly more complete one.
5. Guards against duplicate post_url sends with sent_post_keys in state.json.
6. Downloads and uploads photos/albums/videos directly (up to ~49 MB).
7. Formats posts cleanly: 📌 source at top -> text -> 🔗 link at bottom.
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
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "").strip()
_RESOLVED_GEMINI_MODELS: list[str] | None = None

SIMILARITY_THRESHOLD = float(os.environ.get("SIMILARITY_THRESHOLD", "0.78"))
DEDUP_WINDOW_HOURS = int(os.environ.get("DEDUP_WINDOW_HOURS", "72"))
MAX_RECENT_POSTS = int(os.environ.get("MAX_RECENT_POSTS", "500"))
MAX_SENT_KEYS = int(os.environ.get("MAX_SENT_KEYS", "2000"))
INITIAL_POSTS_PER_CHANNEL = int(os.environ.get("INITIAL_POSTS_PER_CHANNEL", "1"))
MIN_TEXT_LEN_FOR_FUZZY = int(os.environ.get("MIN_TEXT_LEN_FOR_FUZZY", "25"))
REQUEST_TIMEOUT = 20
MAX_UPLOAD_BYTES = 49 * 1024 * 1024  # Telegram Bot API upload limit (~50 MB)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

BOILERPLATE_PATTERNS = [
    r"عضویت در کانال.*",
    r"لینک عضویت.*",
    r"برای دیدن.*کلیک کنید.*",
    r"به ما بپیوندید.*",
    r"کانال رسمی.*",
    r"منبع\s*:\s*.*",
    r"فوروارد به دوستان.*",
]

# Explicit ad/spam hashtags and strong promotional/betting keywords
AD_HASHTAGS = ("#تبلیغ", "#تبلیغات", "#آگهی", "#رپورتاژ", "#اسپانسر", "#پارتنر")
AD_KEYWORDS = (
    "بونوس",
    "کازینو",
    "کش‌بک",
    "کش بک",
    "شارژ و برداشت",
    "لنز بت",
    "لنزبِت",
    "lenzbet",
    "شرط‌بندی",
    "شرطبندی",
    "وان‌ایکس",
    "مل‌بت",
    "کد هدیه",
    "امتیاز وفاداری",
    "ثبت نام آسان و سریع",
    "بدون فیلتر وارد سایت",
    "اپلیکیشن اندروید بدون فیلتر",
    "پیش‌بینی فوتبال",
    "کارت‌به‌کارت آنلاین و ارز دیجیتال",
)

PERSIAN_STOPWORDS = {
    "است", "بود", "شد", "شدند", "شده", "شود", "می", "های", "ها", "این", "آن",
    "که", "در", "به", "از", "با", "بر", "تا", "برای", "روی", "پس", "قبل",
    "بعد", "هم", "نیز", "اما", "ولی", "اگر", "یا", "نه", "خود", "او", "وی",
    "آنها", "ما", "شما", "من", "تو", "یکی", "یک", "دو", "سه", "چند", "همه",
    "تمام", "گفت", "کرد", "کرده", "کردند", "داد", "داده", "دارد", "دارند",
    "داشته", "باشد", "باشند", "نیست", "نبود", "خواهد", "اعلام", "گزارش",
    "خبر", "اخبار", "منبع", "کانال", "پست", "جدید", "امروز", "دیروز", "ساعت",
    "ساعاتی", "دقایقی", "سال", "ماه", "روز", "شب", "ایران", "تهران", "ای",
    "دیگر", "بسیار", "بیشتر", "صورت", "وارد", "بوده", "اینکه", "همچنین",
    "حتی", "فقط", "مانند", "مثل", "چون", "علت", "دلیل", "زمان", "مورد",
    "توسط", "طی", "قرار", "گرفت", "گرفته", "رفت", "آمد", "اکنون", "الان",
    "و", "the", "and", "for", "with", "that", "this", "from", "are",
    "was", "were", "has", "have", "had", "not", "but", "will", "been",
}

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
    def key(self) -> str:
        return f"{self.channel}/{self.msg_id}"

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
        return {"last_ids": {}, "recent_posts": [], "sent_post_keys": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("State must be a JSON object")
        data.setdefault("last_ids", {})
        data.setdefault("recent_posts", [])
        data.setdefault("sent_post_keys", [])
        return data
    except Exception as exc:
        logger.error("Failed to read state.json (%s); starting fresh.", exc)
        return {"last_ids": {}, "recent_posts": [], "sent_post_keys": []}


def save_state(state: dict[str, Any], path: Path = STATE_FILE) -> None:
    now_ts = time.time()
    cutoff = now_ts - (DEDUP_WINDOW_HOURS * 3600)
    recent = [
        item for item in state.get("recent_posts", []) if item.get("ts", 0) >= cutoff
    ]
    if len(recent) > MAX_RECENT_POSTS:
        recent = recent[-MAX_RECENT_POSTS:]
    state["recent_posts"] = recent

    sent_keys = state.get("sent_post_keys", [])
    if len(sent_keys) > MAX_SENT_KEYS:
        sent_keys = sent_keys[-MAX_SENT_KEYS:]
    state["sent_post_keys"] = sent_keys

    path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def is_ad_rule_based(raw_text: str) -> tuple[bool, str]:
    """Fast rule-based advertisement detector for obvious Persian/betting/promo ads."""
    if not raw_text:
        return False, ""
    lowered = raw_text.translate(ARABIC_TO_PERSIAN).lower()

    for tag in AD_HASHTAGS:
        if tag in lowered:
            return True, f"ad-hashtag({tag})"

    # Normalize ZWNJ spaces for keyword check as well
    hits = [kw for kw in AD_KEYWORDS if kw.translate(ARABIC_TO_PERSIAN).lower() in lowered]
    if len(hits) >= 2:
        return True, f"ad-keywords({len(hits)})"
    if len(hits) == 1 and any(k in hits[0] for k in ("لنز بت", "lenzbet", "کازینو", "بونوس", "کش بک")):
        return True, f"ad-keyword({hits[0]})"

    # Directory/cross-promo posts with many @channel mentions and "همین حالا عضو شوید"
    mentions = re.findall(r"@[A-Za-z0-9_]{4,}", raw_text)
    if len(mentions) >= 4 and ("عضو شوید" in lowered or "نوتیفیکیشن را فعال" in lowered):
        return True, "ad-directory"

    # Heavy obfuscated emoji-letter spam (common in betting ads: 🔤🔤🔤 / 🔠🔠)
    obfuscated_count = sum(raw_text.count(ch) for ch in ("🔤", "🔠", "🔣"))
    if obfuscated_count >= 4:
        return True, "ad-obfuscated-emoji"

    return False, ""


def normalize_text(text: str) -> str:
    if not text:
        return ""
    s = text.translate(ARABIC_TO_PERSIAN).lower()
    s = re.sub(r"[\u0610-\u061a\u064b-\u065f\u0670]", "", s)
    s = re.sub(r"https?://\S+|www\.\S+|t\.me/\S+", " ", s)
    s = re.sub(r"@[A-Za-z0-9_]+", " ", s)
    s = re.sub(r"#\S+", " ", s)

    cleaned_lines: list[str] = []
    for line in s.splitlines():
        ln = line.strip()
        if not ln:
            continue
        if any(re.match(pat, ln) for pat in BOILERPLATE_PATTERNS):
            continue
        cleaned_lines.append(ln)
    s = " ".join(cleaned_lines)

    s = re.sub(r"[^\w\s\u0600-\u06ff]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def meaningful_tokens(norm_text: str) -> set[str]:
    return {
        tok for tok in norm_text.split()
        if len(tok) >= 3 and tok not in PERSIAN_STOPWORDS and not tok.isdigit()
    }


def text_hash(norm_text: str) -> str:
    return hashlib.sha256(norm_text.encode("utf-8")).hexdigest()[:24]


def compute_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0

    tokens_a = set(a.split())
    tokens_b = set(b.split())
    if not tokens_a or not tokens_b:
        return 0.0
    jaccard = len(tokens_a & tokens_b) / len(tokens_a | tokens_b)

    len_ratio = min(len(a), len(b)) / max(len(a), len(b))
    if jaccard < 0.25 and len_ratio < 0.5:
        return jaccard

    overlap_ratio = len(tokens_a & tokens_b) / min(len(tokens_a), len(tokens_b))
    if min(len(tokens_a), len(tokens_b)) >= 6 and overlap_ratio >= 0.90:
        return max(0.85, overlap_ratio)

    seq_ratio = difflib.SequenceMatcher(None, a, b).ratio()
    return max(seq_ratio, (seq_ratio * 0.6 + jaccard * 0.4))


def is_ai_candidate(norm_a: str, tokens_a: set[str], norm_b: str) -> bool:
    """Trigger Level 3 Gemini check if similarity >= 0.12 OR >= 3 meaningful words overlap."""
    if compute_similarity(norm_a, norm_b) >= 0.12:
        return True
    return len(tokens_a & meaningful_tokens(norm_b)) >= 3


def get_gemini_models() -> list[str]:
    """Auto-discover available Flash models for this API key (cached once per run)."""
    global _RESOLVED_GEMINI_MODELS
    if _RESOLVED_GEMINI_MODELS is not None:
        return _RESOLVED_GEMINI_MODELS

    preferred = [
        "gemini-3.6-flash",
        "gemini-3.5-flash",
        "gemini-3.1-flash-lite",
        "gemini-3.1-flash",
        "gemini-3-flash",
        "gemini-2.5-flash-lite",
        "gemini-2.5-flash",
    ]
    candidates: list[str] = []
    if GEMINI_MODEL:
        candidates.append(GEMINI_MODEL)

    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
        resp = requests.get(url, timeout=15)
        if resp.status_code == 200:
            available = []
            for m in resp.json().get("models", []):
                methods = m.get("supportedGenerationMethods", [])
                name = m.get("name", "").removeprefix("models/")
                if "generateContent" in methods and "flash" in name and "image" not in name and "audio" not in name and "tts" not in name:
                    available.append(name)
            for p_name in preferred:
                for av in available:
                    if av == p_name or av.startswith(p_name + "-"):
                        if av not in candidates:
                            candidates.append(av)
            for av in sorted(available, reverse=True):
                if av not in candidates:
                    candidates.append(av)
            logger.info("Discovered Gemini models: %s", candidates[:5])
        else:
            logger.warning("Gemini list models returned HTTP %s: %s", resp.status_code, resp.text[:200])
    except Exception as exc:
        logger.warning("Failed to discover Gemini models: %s", exc)

    for p_name in preferred:
        if p_name not in candidates:
            candidates.append(p_name)

    _RESOLVED_GEMINI_MODELS = candidates
    return _RESOLVED_GEMINI_MODELS


def analyze_post_with_gemini(
    raw_text: str,
    candidates: list[tuple[int, str]],
) -> tuple[str, int | None]:
    """
    Single free-tier Gemini call that checks BOTH:
      - Is this post an advertisement/promo/betting spam? -> ("AD", None)
      - Is it the same news/event as one of the numbered previous posts? -> ("DUP", recent_idx)
      - Otherwise -> ("OK", None)
    """
    if not GEMINI_API_KEY or not raw_text.strip():
        return "OK", None

    picked = candidates[-15:] if candidates else []
    if picked:
        formatted = "\n\n".join(
            f"[{i + 1}] {txt[:400]}" for i, (_, txt) in enumerate(picked)
        )
        prompt = (
            "پست جدید زیر را بررسی کن:\n"
            "1) اگر تبلیغ، آگهی، سایت شرط‌بندی، کازینو، کد تخفیف یا معرفی کانال است: فقط بنویس AD\n"
            "2) وگرنه اگر دقیقاً همان خبر یا رویداد یکی از پست‌های شماره‌دار قبلی است "
            "(حتی با بازنویسی کامل، تیتر متفاوت یا خلاصه‌تر/مفصل‌تر): فقط شماره آن پست را بنویس (مثلاً 2)\n"
            "3) وگرنه اگر یک پست عادی و غیرتکراری است: فقط بنویس OK\n\n"
            f"پست جدید:\n{raw_text[:700]}\n\n"
            f"پست‌های قبلی:\n{formatted}"
        )
    else:
        prompt = (
            "آیا پست زیر تبلیغ، آگهی، سایت شرط‌بندی، کازینو، کد تخفیف یا معرفی گروهی کانال است؟\n"
            "فقط یک کلمه جواب بده: AD یا OK\n\n"
            f"پست:\n{raw_text[:700]}"
        )

    models_to_try = list(get_gemini_models())
    for model_name in list(models_to_try):
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model_name}:generateContent?key={GEMINI_API_KEY}"
        )
        try:
            resp = requests.post(
                url,
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.0, "maxOutputTokens": 64},
                },
                timeout=20,
            )
            if resp.status_code == 404:
                logger.warning("Gemini model %s returned 404; skipping it for this run.", model_name)
                if _RESOLVED_GEMINI_MODELS and model_name in _RESOLVED_GEMINI_MODELS:
                    _RESOLVED_GEMINI_MODELS.remove(model_name)
                continue
            if resp.status_code != 200:
                logger.warning(
                    "Gemini API (%s) returned HTTP %s: %s",
                    model_name,
                    resp.status_code,
                    resp.text[:200],
                )
                return "OK", None
            answer = (
                resp.json()
                .get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "")
                .strip()
                .upper()
            )
            if answer.startswith("AD"):
                return "AD", None
            if answer.startswith("OK"):
                return "OK", None
            if picked:
                match = re.search(r"\d+", answer)
                if match:
                    idx_1based = int(match.group(0))
                    if 1 <= idx_1based <= len(picked):
                        return "DUP", picked[idx_1based - 1][0]
            return "OK", None
        except Exception as exc:
            logger.warning("Gemini check failed (%s): %s", model_name, exc)
            return "OK", None
    return "OK", None


def check_post(
    post: Post,
    norm_text: str,
    recent_posts: list[dict[str, Any]],
) -> tuple[str, int | None, str]:
    """
    Returns (status, matched_index, detail_or_hash) where status is one of:
      - "SKIP": empty or advertisement
      - "DUP": duplicate of recent_posts[matched_index]
      - "OK": new unique post (detail_or_hash is content hash)
    """
    # 1. Fast rule-based ad filter
    is_ad, ad_reason = is_ad_rule_based(post.text)
    if is_ad:
        return "SKIP", None, ad_reason

    # 2. Media-only post without text
    if not norm_text:
        if not post.has_media:
            return "SKIP", None, "empty"
        media_sig = text_hash("|".join(sorted(post.photos + post.videos)))
        for idx, item in enumerate(recent_posts):
            if item.get("hash") == media_sig:
                return "DUP", idx, "exact-media"
        return "OK", None, media_sig

    digest = text_hash(norm_text)

    # 3. Level 1: exact normalized text match
    for idx, item in enumerate(recent_posts):
        if item.get("hash") == digest:
            return "DUP", idx, "level1-exact"

    # 4. Level 2: fuzzy similarity match + build candidates for Level 3
    candidates_for_ai: list[tuple[int, str]] = []
    if len(norm_text) >= MIN_TEXT_LEN_FOR_FUZZY:
        tokens_new = meaningful_tokens(norm_text)
        for idx, item in enumerate(recent_posts):
            prev_text = item.get("norm_text", "")
            if len(prev_text) < MIN_TEXT_LEN_FOR_FUZZY:
                continue
            sim = compute_similarity(norm_text, prev_text)
            if sim >= SIMILARITY_THRESHOLD:
                return "DUP", idx, f"level2-fuzzy({sim:.2f})"
            if is_ai_candidate(norm_text, tokens_new, prev_text):
                candidates_for_ai.append((idx, prev_text))

    # 5. Level 3 (Gemini AI): combined ad + paraphrased-duplicate check
    if GEMINI_API_KEY and (candidates_for_ai or len(norm_text) >= 40):
        ai_status, matched_idx = analyze_post_with_gemini(post.text, candidates_for_ai)
        if ai_status == "AD":
            return "SKIP", None, "ad-gemini"
        if ai_status == "DUP" and matched_idx is not None:
            return "DUP", matched_idx, "level3-semantic"

    return "OK", None, digest


def is_post_better(new_post: Post, new_norm: str, prev_item: dict[str, Any]) -> bool:
    prev_len = len(prev_item.get("norm_text", ""))
    prev_has_media = bool(prev_item.get("has_media", False))
    new_len = len(new_norm)

    if prev_len > 0 and new_len >= int(prev_len * 1.30) and (new_len - prev_len) >= 60:
        return True
    if new_post.has_media and not prev_has_media and new_len >= int(prev_len * 0.85):
        return True
    return False


def delete_sent_messages(session: requests.Session, chat_id: str, msg_ids: list[int]) -> None:
    for mid in msg_ids:
        res = tg_api_call(session, "deleteMessage", {"chat_id": chat_id, "message_id": mid})
        if res:
            logger.info("Deleted older shorter post msg_id=%d from %s", mid, chat_id)
        else:
            logger.warning("Could not delete older msg_id=%d from %s (likely >48h old).", mid, chat_id)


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

    text_el = el.select_one(".tgme_widget_message_text")
    text = ""
    if text_el:
        for br in text_el.find_all("br"):
            br.replace_with("\n")
        text = text_el.get_text().strip()

    photos: list[str] = []
    for photo_el in el.select(".tgme_widget_message_photo_wrap"):
        style = photo_el.get("style", "")
        url = _extract_bg_url(style)
        if url:
            photos.append(urljoin("https://t.me", url))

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


def download_media_bytes(session: requests.Session, url: str) -> bytes | None:
    try:
        resp = session.get(url, timeout=45, stream=True)
        if resp.status_code != 200:
            logger.warning("Media download HTTP %s for %s", resp.status_code, url[:80])
            return None
        content_len = resp.headers.get("Content-Length")
        if content_len and int(content_len) > MAX_UPLOAD_BYTES:
            logger.warning("Media too large (%s bytes) for Bot API upload.", content_len)
            return None
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_content(chunk_size=65536):
            total += len(chunk)
            if total > MAX_UPLOAD_BYTES:
                logger.warning("Media exceeded 49 MB limit during download.")
                return None
            chunks.append(chunk)
        return b"".join(chunks) if total > 0 else None
    except Exception as exc:
        logger.warning("Media download failed: %s", exc)
        return None


def tg_api_call(
    session: requests.Session,
    method: str,
    payload: dict[str, Any],
    files: dict[str, Any] | None = None,
    max_retries: int = 3,
) -> dict[str, Any] | None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    for attempt in range(max_retries):
        try:
            if files:
                resp = session.post(url, data=payload, files=files, timeout=90)
            else:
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


def format_post_text(post: Post) -> str:
    """Clean layout: 📌 source at top -> post text -> 🔗 link at bottom."""
    header = f"📌 منبع: @{post.channel}"
    footer = f"🔗 {post.post_url}"
    if post.text:
        return f"{header}\n\n{post.text}\n\n{footer}"
    return f"{header}\n\n{footer}"


def _extract_msg_ids(res: dict[str, Any] | None) -> list[int]:
    if not res:
        return []
    result = res.get("result")
    if isinstance(result, dict) and "message_id" in result:
        return [int(result["message_id"])]
    if isinstance(result, list):
        return [int(m["message_id"]) for m in result if isinstance(m, dict) and "message_id" in m]
    return []


def _send_text_chunks(session: requests.Session, target_chat_id: str, text: str) -> list[int]:
    limit = 4000
    chunks = [text[i : i + limit] for i in range(0, len(text), limit)] or [""]
    sent_ids: list[int] = []
    for chunk in chunks:
        res = tg_api_call(
            session,
            "sendMessage",
            {
                "chat_id": target_chat_id,
                "text": chunk,
                # Disable cramped Telegram link preview box
                "disable_web_page_preview": True,
            },
        )
        if res and isinstance(res.get("result"), dict) and "message_id" in res["result"]:
            sent_ids.append(int(res["result"]["message_id"]))
        time.sleep(0.4)
    return sent_ids


def send_post(session: requests.Session, post: Post, target_chat_id: str) -> list[int]:
    full_text = format_post_text(post)

    # Case 1: Multiple photos (album) — direct upload for full-size zoomable images
    if len(post.photos) >= 2:
        caption = full_text if len(full_text) <= 1024 else ""
        media = []
        files: dict[str, Any] = {}
        for idx, photo_url in enumerate(post.photos[:10]):
            raw = download_media_bytes(session, photo_url)
            if not raw:
                continue
            attach_name = f"photo{idx}"
            files[attach_name] = (f"{attach_name}.jpg", raw, "image/jpeg")
            item: dict[str, Any] = {"type": "photo", "media": f"attach://{attach_name}"}
            if len(media) == 0 and caption:
                item["caption"] = caption
            media.append(item)

        if len(media) >= 2:
            res = tg_api_call(
                session,
                "sendMediaGroup",
                {"chat_id": target_chat_id, "media": json.dumps(media, ensure_ascii=False)},
                files=files,
            )
            if res:
                return _extract_msg_ids(res) + (_send_text_chunks(session, target_chat_id, full_text) if not caption else [])
        elif len(media) == 1:
            only_key = next(iter(files))
            payload: dict[str, Any] = {"chat_id": target_chat_id}
            if caption:
                payload["caption"] = caption
            res = tg_api_call(session, "sendPhoto", payload, files={"photo": files[only_key]})
            if res:
                return _extract_msg_ids(res) + (_send_text_chunks(session, target_chat_id, full_text) if not caption else [])
        logger.warning("Album upload failed for @%s; falling back to text link.", post.key)
        return _send_text_chunks(session, target_chat_id, full_text)

    # Case 2: Single photo — direct upload for full-size zoomable image
    if len(post.photos) == 1:
        caption = full_text if len(full_text) <= 1024 else ""
        raw = download_media_bytes(session, post.photos[0])
        if raw:
            payload = {"chat_id": target_chat_id}
            if caption:
                payload["caption"] = caption
            res = tg_api_call(
                session,
                "sendPhoto",
                payload,
                files={"photo": ("photo.jpg", raw, "image/jpeg")},
            )
            if res:
                return _extract_msg_ids(res) + (_send_text_chunks(session, target_chat_id, full_text) if not caption else [])
        logger.warning("Photo upload failed for @%s; falling back to text link.", post.key)
        return _send_text_chunks(session, target_chat_id, full_text)

    # Case 3: Video — direct upload (up to ~49 MB Bot API limit)
    if post.videos:
        caption = full_text if len(full_text) <= 1024 else ""
        raw = download_media_bytes(session, post.videos[0])
        if raw:
            payload = {"chat_id": target_chat_id, "supports_streaming": "true"}
            if caption:
                payload["caption"] = caption
            res = tg_api_call(
                session,
                "sendVideo",
                payload,
                files={"video": ("video.mp4", raw, "video/mp4")},
            )
            if res:
                return _extract_msg_ids(res) + (_send_text_chunks(session, target_chat_id, full_text) if not caption else [])
        logger.warning("Video upload failed for @%s; falling back to text link.", post.key)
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
    sent_post_keys: list[str] = state["sent_post_keys"]
    sent_keys_set: set[str] = set(sent_post_keys)

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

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

        # Double safety guard: never queue a post_key already processed before
        candidates = [p for p in candidates if p.key not in sent_keys_set]

        if candidates:
            logger.info("Found %d new post(s) in @%s -> %s", len(candidates), channel, target_chat_id)
            for p in candidates:
                new_items.append((p, target_chat_id))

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

    new_items.sort(key=lambda item: (item[0].timestamp, item[0].channel, item[0].msg_id))

    sent_count = 0
    dup_count = 0
    ad_count = 0
    replaced_count = 0
    for post, target_chat_id in new_items:
        if post.key in sent_keys_set:
            dup_count += 1
            continue

        norm = normalize_text(post.text)
        status, match_idx, reason_or_hash = check_post(post, norm, recent_posts)

        if status == "SKIP":
            ad_count += 1
            sent_keys_set.add(post.key)
            sent_post_keys.append(post.key)
            logger.info("Skipped @%s (%s)", post.key, reason_or_hash)
            continue

        if status == "DUP" and match_idx is not None:
            prev_item = recent_posts[match_idx]
            if is_post_better(post, norm, prev_item):
                old_ids = prev_item.get("sent_msg_ids", [])
                old_target = prev_item.get("target", target_chat_id)
                new_ids = send_post(session, post, target_chat_id)
                if new_ids:
                    if old_ids:
                        delete_sent_messages(session, old_target, old_ids)
                    recent_posts[match_idx] = {
                        "ts": post.timestamp,
                        "hash": text_hash(norm) if norm else prev_item.get("hash", ""),
                        "norm_text": norm[:600],
                        "channel": post.channel,
                        "msg_id": post.msg_id,
                        "target": target_chat_id,
                        "sent_msg_ids": new_ids,
                        "has_media": post.has_media,
                    }
                    sent_keys_set.add(post.key)
                    sent_post_keys.append(post.key)
                    replaced_count += 1
                    logger.info(
                        "Replaced @%s/%d with more complete @%s (%s)",
                        prev_item.get("channel"),
                        prev_item.get("msg_id"),
                        post.key,
                        reason_or_hash,
                    )
                    time.sleep(1.0)
                    continue
            dup_count += 1
            sent_keys_set.add(post.key)
            sent_post_keys.append(post.key)
            logger.info("Skipped duplicate @%s (%s)", post.key, reason_or_hash)
            continue

        new_ids = send_post(session, post, target_chat_id)
        if new_ids:
            sent_count += 1
            sent_keys_set.add(post.key)
            sent_post_keys.append(post.key)
            recent_posts.append(
                {
                    "ts": post.timestamp,
                    "hash": reason_or_hash,
                    "norm_text": norm[:600],
                    "channel": post.channel,
                    "msg_id": post.msg_id,
                    "target": target_chat_id,
                    "sent_msg_ids": new_ids,
                    "has_media": post.has_media,
                }
            )
            logger.info("Sent @%s -> %s", post.key, target_chat_id)
            time.sleep(1.0)
        else:
            logger.error("Failed to send @%s -> %s", post.key, target_chat_id)

    save_state(state)
    logger.info(
        "Done. Sent: %d | Replaced: %d | Ads/Empty skipped: %d | Duplicates skipped: %d",
        sent_count,
        replaced_count,
        ad_count,
        dup_count,
    )


if __name__ == "__main__":
    main()
