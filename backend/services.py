"""External services: Telegram Bot, CLICK payment, matching, helpers.

Telegram: this module is the ONLY place that reads TELEGRAM_BOT_TOKEN and
talks to api.telegram.org. Every other module (core.py, admin_bot.py,
routers/telegram_r.py) imports the token/helpers from here instead of
re-reading the env var and hand-rolling its own httpx calls - previously
three separate modules each defined their own TG_BOT_TOKEN/TG_API, which is
exactly how config drift (e.g. an admin id silently pointing at the wrong
value) creeps in unnoticed.
"""
from __future__ import annotations
import asyncio
import hashlib
import logging
import os
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlencode

import httpx

log = logging.getLogger(__name__)

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
_TG_API = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"

# Second, separate bot (Fidemadminbot) used only to open the admin panel as
# a Telegram Mini App and to receive its /start. Deliberately a distinct
# token/webhook/secret from the user-facing bot above - the admin bot must
# never be reachable by a regular user, and a shared token would mean any
# webhook payload for one bot could be replayed against the other.
# .strip(): a copy-pasted token picking up a trailing newline/space (a
# common paste mistake when setting a Railway variable) would otherwise
# silently make every call fail while still LOOKING configured (a non-empty
# string) to any check that only tests truthiness.
ADMIN_BOT_TOKEN = os.environ.get("ADMIN_BOT_TOKEN", "").strip()

CLICK_MERCHANT_ID = os.environ.get("CLICK_MERCHANT_ID", "")
CLICK_SERVICE_ID = os.environ.get("CLICK_SERVICE_ID", "")
CLICK_SECRET_KEY = os.environ.get("CLICK_SECRET_KEY", "")
CLICK_RETURN_URL = os.environ.get("CLICK_RETURN_URL", "")

# One pooled client for every Telegram API call in the process, instead of
# opening a fresh TCP+TLS connection per send - matters a lot once bulk
# passes (lifecycle nudges, winback, admin digest) fire dozens of sends back
# to back. Created lazily so import order never depends on an event loop
# already running.
_http_client: Optional[httpx.AsyncClient] = None


def _client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None:
        _http_client = httpx.AsyncClient(timeout=20.0)
    return _http_client


PROTECT_CONTENT = os.environ.get("TELEGRAM_PROTECT_CONTENT", "1").strip().lower() not in ("0", "false", "off", "no")


async def _tg_call_as(token: str, method: str, **kwargs) -> Optional[httpx.Response]:
    """POST to a Telegram Bot API method for a given bot token, through the
    shared client, with a single capped-wait retry on HTTP 429 (Telegram's
    own rate-limit response, which carries the required backoff in
    `parameters.retry_after`)."""
    if not token:
        log.warning(f"bot token not set; skipping Telegram API call ({method})")
        return None
    url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        r = await _client().post(url, **kwargs)
        if r.status_code == 429:
            try:
                retry_after = int(r.json().get("parameters", {}).get("retry_after", 1))
            except Exception:
                retry_after = 1
            if retry_after > 30:
                # Long locks (setMyName allows only a few changes a day and
                # answers "retry after 15 hours") cannot be waited out here.
                log.info(f"Telegram {method} rate-limited for {retry_after}s; skipped")
                return r
            wait = max(retry_after, 1)
            log.warning(f"Telegram {method} rate-limited, retrying once after {wait}s")
            await asyncio.sleep(wait)
            r = await _client().post(url, **kwargs)
        return r
    except Exception as e:
        # The token is part of the request URL; some transport errors echo the
        # URL, and log lines end up in aggregators. Never log it.
        log.error(f"Telegram {method} failed: {str(e).replace(token, '<token>')}")
        return None


async def _tg_call(method: str, **kwargs) -> Optional[httpx.Response]:
    return await _tg_call_as(TELEGRAM_BOT_TOKEN, method, **kwargs)


def _is_permanent_telegram_failure(r) -> bool:
    """True when Telegram says this chat will never accept bot messages.

    403 covers "bot was blocked by the user", "user is deactivated" and
    "bot was kicked"; 400 "chat not found" means the id is dead. Retrying
    any of these on every notification only burns Telegram API calls (and
    log lines) - rate limits (429) and transient 5xx are NOT permanent.
    """
    if r.status_code == 403:
        return True
    if r.status_code == 400 and "chat not found" in (r.text or "").lower():
        return True
    return False


async def send_telegram_message_status(chat_id: int, text: str, reply_markup: Optional[dict] = None) -> str:
    """Send a message via Telegram Bot API.

    Returns "sent", "unreachable" (permanent: the user blocked the bot or the
    account is gone - callers should stop trying) or "failed" (anything
    transient worth retrying later).

    No parse_mode: every caller sends plain human-typed text (notification
    copy, admin-authored announcement titles/text) with no intentional HTML
    formatting anywhere in the codebase. parse_mode="HTML" used to be set
    regardless, so any stray '<', '>' or '&' in that text (trivially common
    in free-form admin-typed announcements) made Telegram reject the whole
    message as unparsable HTML - and the failure was silent (see below),
    so it looked like the bot just never sent anything.
    """
    payload = {"chat_id": chat_id, "text": text}
    # Protected messages: Telegram blocks forwarding, saving and screenshots
    # while they are on screen - the only screenshot block Telegram offers
    # (there is no Mini App API for it). Opening FIDEM from such a message's
    # button keeps the protection. TELEGRAM_PROTECT_CONTENT=0 turns it off.
    if PROTECT_CONTENT:
        payload["protect_content"] = True
    if reply_markup:
        payload["reply_markup"] = reply_markup
    r = await _tg_call("sendMessage", json=payload)
    if r is None:
        return "failed"
    if r.status_code == 200:
        return "sent"
    # Previously not logged at all - a non-exception failure (bad
    # chat_id, user blocked the bot, rate limit, malformed payload...)
    # was completely invisible; the caller went on to mark the
    # notification as delivered regardless.
    log.warning(f"Telegram sendMessage failed: {r.status_code} {r.text[:300]}")
    return "unreachable" if _is_permanent_telegram_failure(r) else "failed"


async def send_telegram_message(chat_id: int, text: str, reply_markup: Optional[dict] = None) -> bool:
    """Send a message via Telegram Bot API. Returns True on success, False otherwise."""
    return (await send_telegram_message_status(chat_id, text, reply_markup)) == "sent"


async def send_telegram_photo(chat_id: int, photo: bytes, caption: str, reply_markup: Optional[dict] = None) -> bool:
    import json as _json

    data = {"chat_id": str(chat_id), "caption": caption}
    if reply_markup:
        data["reply_markup"] = _json.dumps(reply_markup)
    r = await _tg_call("sendPhoto", data=data, files={"photo": ("receipt.jpg", photo)})
    if r is None:
        return False
    if r.status_code != 200:
        log.warning(f"Telegram sendPhoto failed: {r.status_code} {r.text[:200]}")
    return r.status_code == 200


async def answer_callback_query(callback_id: str, text: str) -> None:
    await _tg_call("answerCallbackQuery", json={"callback_query_id": callback_id, "text": text})


async def edit_message_caption(chat_id: int, message_id: int, caption: str) -> None:
    """Rewrite the alert caption after a decision so the buttons disappear
    and the thread shows what happened."""
    await _tg_call(
        "editMessageCaption",
        json={"chat_id": chat_id, "message_id": message_id, "caption": caption},
    )


async def telegram_set_webhook(url: str, secret_token: str) -> bool:
    """secret_token is delivered back by Telegram on every webhook call as
    the `X-Telegram-Bot-Api-Secret-Token` header (Bot API 6.0+) - the
    intended way to authenticate inbound webhook calls. The previous
    implementation instead appended the secret as a `?secret=` URL query
    parameter, which leaks into access logs/proxies and isn't what Telegram
    itself verifies or expects."""
    r = await _tg_call("setWebhook", json={
        "url": url,
        "secret_token": secret_token,
        "allowed_updates": ["message", "callback_query"],
    })
    ok = r is not None and r.status_code == 200
    log.info(f"Telegram webhook set: {r.status_code if r else 'no response'} {r.text[:200] if r else ''}")
    return ok


async def telegram_set_menu_button(webapp_url: str) -> bool:
    r = await _tg_call("setChatMenuButton", json={
        "menu_button": {"type": "web_app", "text": "💖 FIDEM", "web_app": {"url": webapp_url}},
    })
    ok = r is not None and r.status_code == 200
    log.info(f"Telegram menu button set: {r.status_code if r else 'no response'} {r.text[:200] if r else ''}")
    return ok


# ---- Admin bot (Fidemadminbot) - same wire format, separate token/chat ----
async def send_admin_bot_message(chat_id: int, text: str, reply_markup: Optional[dict] = None) -> bool:
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    r = await _tg_call_as(ADMIN_BOT_TOKEN, "sendMessage", json=payload)
    if r is None:
        return False
    if r.status_code != 200:
        log.warning(f"Admin bot sendMessage failed: {r.status_code} {r.text[:300]}")
    return r.status_code == 200


async def send_admin_bot_photo(chat_id: int, photo: bytes, caption: str, reply_markup: Optional[dict] = None) -> bool:
    import json as _json

    data = {"chat_id": str(chat_id), "caption": caption}
    if reply_markup:
        data["reply_markup"] = _json.dumps(reply_markup)
    r = await _tg_call_as(ADMIN_BOT_TOKEN, "sendPhoto", data=data, files={"photo": ("receipt.jpg", photo)})
    if r is None:
        return False
    if r.status_code != 200:
        log.warning(f"Admin bot sendPhoto failed: {r.status_code} {r.text[:200]}")
    return r.status_code == 200


async def answer_admin_callback_query(callback_id: str, text: str) -> None:
    await _tg_call_as(ADMIN_BOT_TOKEN, "answerCallbackQuery", json={"callback_query_id": callback_id, "text": text})


async def edit_admin_message_caption(chat_id: int, message_id: int, caption: str) -> None:
    await _tg_call_as(
        ADMIN_BOT_TOKEN,
        "editMessageCaption",
        json={"chat_id": chat_id, "message_id": message_id, "caption": caption},
    )


async def admin_bot_set_webhook(url: str, secret_token: str) -> bool:
    r = await _tg_call_as(ADMIN_BOT_TOKEN, "setWebhook", json={
        "url": url,
        "secret_token": secret_token,
        # callback_query: the P2P approve/reject inline buttons, once alerts
        # are unified onto this bot (see admin_bot.py's send_admin_alert*).
        "allowed_updates": ["message", "callback_query"],
    })
    ok = r is not None and r.status_code == 200
    log.info(f"Admin bot webhook set: {r.status_code if r else 'no response'} {r.text[:200] if r else ''}")
    return ok


async def admin_bot_set_menu_button(webapp_url: str) -> bool:
    r = await _tg_call_as(ADMIN_BOT_TOKEN, "setChatMenuButton", json={
        "menu_button": {"type": "web_app", "text": "🛠 Admin panel", "web_app": {"url": webapp_url}},
    })
    ok = r is not None and r.status_code == 200
    log.info(f"Admin bot menu button set: {r.status_code if r else 'no response'} {r.text[:200] if r else ''}")
    return ok


async def _tg_set_profile_field(token: str, method: str, field: str, value, language_code: str = "") -> bool:
    """Shared body for the setMyName/setMyDescription/setMyShortDescription/
    setMyCommands family - all four take one payload field plus an optional
    language_code and are called identically for both bots."""
    payload = {field: value}
    if language_code:
        payload["language_code"] = language_code
    r = await _tg_call_as(token, method, json=payload)
    ok = r is not None and r.status_code == 200
    if not ok:
        log.warning(f"Telegram {method}({language_code or 'default'}) failed: {r.status_code if r else 'no response'} {r.text[:200] if r else ''}")
    return ok


# ---- Bot profile (BotFather-equivalent, settable via API): name shown in
# chat header, description shown in the empty chat before /start, short
# description shown on the bot's profile page and in shared-link previews,
# and the "/" command menu. Every field supports a per-language variant
# (falls back to the languageless default for any client language Telegram
# doesn't have an explicit override for) - unlike the profile PHOTO, which
# Telegram only allows BotFather to set (`/setuserpic`), there is no Bot API
# method for it.
async def telegram_set_my_name(name: str, language_code: str = "") -> bool:
    """Only changes the name when it differs: Telegram allows very few
    setMyName calls a day, so setting it on every deploy hit a 15-hour 429."""
    payload = {"language_code": language_code} if language_code else {}
    cur = await _tg_call_as(TELEGRAM_BOT_TOKEN, "getMyName", json=payload)
    try:
        if cur is not None and cur.status_code == 200 and cur.json().get("result", {}).get("name") == name:
            return True
    except Exception:  # noqa: BLE001 - fall through to setting it
        pass
    return await _tg_set_profile_field(TELEGRAM_BOT_TOKEN, "setMyName", "name", name, language_code)


async def telegram_set_my_description(description: str, language_code: str = "") -> bool:
    return await _tg_set_profile_field(TELEGRAM_BOT_TOKEN, "setMyDescription", "description", description, language_code)


async def telegram_set_my_short_description(short_description: str, language_code: str = "") -> bool:
    return await _tg_set_profile_field(TELEGRAM_BOT_TOKEN, "setMyShortDescription", "short_description", short_description, language_code)


async def telegram_set_my_commands(commands: list[dict], language_code: str = "") -> bool:
    return await _tg_set_profile_field(TELEGRAM_BOT_TOKEN, "setMyCommands", "commands", commands, language_code)


async def admin_bot_set_my_short_description(short_description: str) -> bool:
    return await _tg_set_profile_field(ADMIN_BOT_TOKEN, "setMyShortDescription", "short_description", short_description)


async def admin_bot_set_my_description(description: str) -> bool:
    return await _tg_set_profile_field(ADMIN_BOT_TOKEN, "setMyDescription", "description", description)


async def admin_bot_set_my_commands(commands: list[dict]) -> bool:
    return await _tg_set_profile_field(ADMIN_BOT_TOKEN, "setMyCommands", "commands", commands)


async def get_bot_info(token: str) -> Optional[dict]:
    """Live validity check via Telegram's getMe - a non-empty token string
    proves nothing on its own (a typo'd or truncated token still passes any
    check that only tests truthiness, then fails silently on every real
    call). Returns the bot's own profile (id, username, ...) on success,
    None if the token is invalid or Telegram is unreachable."""
    if not token:
        return None
    r = await _tg_call_as(token, "getMe")
    if r is None or r.status_code != 200:
        return None
    try:
        data = r.json()
    except Exception:
        return None
    return data.get("result") if data.get("ok") else None


# ---- CLICK Shop pay-link (Merchant API checkout link) ----
def click_pay_link(amount_uzs: int, transaction_param: str, return_url: Optional[str] = None) -> str:
    base = "https://my.click.uz/services/pay"
    q = {
        "service_id": CLICK_SERVICE_ID,
        "merchant_id": CLICK_MERCHANT_ID,
        "amount": amount_uzs,
        "transaction_param": transaction_param,
        "return_url": return_url or CLICK_RETURN_URL,
    }
    return f"{base}?{urlencode(q)}"


def click_md5(*parts) -> str:
    raw = "".join(str(p) for p in parts)
    return hashlib.md5(raw.encode()).hexdigest()


def verify_click_sign(form: dict, action: str) -> bool:
    """Validate CLICK Merchant API callback signature.
    Prepare sign: click_trans_id + service_id + SECRET_KEY + merchant_trans_id + amount + action + sign_time
    Complete sign: click_trans_id + service_id + SECRET_KEY + merchant_trans_id + merchant_prepare_id + amount + action + sign_time
    """
    sign = form.get("sign_string", "")
    sign_time = form.get("sign_time", "")
    click_trans_id = form.get("click_trans_id", "")
    merchant_trans_id = form.get("merchant_trans_id", "")
    amount = form.get("amount", "")
    if action == "0":  # PREPARE
        expected = click_md5(click_trans_id, CLICK_SERVICE_ID, CLICK_SECRET_KEY, merchant_trans_id, amount, action, sign_time)
    else:  # COMPLETE
        merchant_prepare_id = form.get("merchant_prepare_id", "")
        expected = click_md5(click_trans_id, CLICK_SERVICE_ID, CLICK_SECRET_KEY, merchant_trans_id, merchant_prepare_id, amount, action, sign_time)
    return expected == sign


# ---- Matching ----
def age_from_birth(birth_date_iso: str) -> int:
    try:
        bd = datetime.fromisoformat(birth_date_iso).date()
        today = datetime.now(timezone.utc).date()
        years = today.year - bd.year - ((today.month, today.day) < (bd.month, bd.day))
        return max(0, years)
    except Exception:
        return 0


def compute_match(viewer: dict, candidate: dict, lang: str = "uz") -> tuple[int, list[str]]:
    """Compute match% (0-100) and list of human-readable reasons."""
    if lang not in ("uz", "ru", "en"):
        lang = "uz"

    def reason(key: str, **kwargs) -> str:
        templates = {
            "age_in_range": {
                "uz": "Yosh oralig'i ({age})",
                "ru": "Возраст в диапазоне ({age})",
                "en": "Age in range ({age})",
            },
            "marital": {
                "uz": "Oilaviy holat mos",
                "ru": "Семейное положение совпадает",
                "en": "Marital status matches",
            },
            "no_children": {
                "uz": "Farzandsiz",
                "ru": "Без детей",
                "en": "No children",
            },
            "has_children": {
                "uz": "Farzandli",
                "ru": "С детьми",
                "en": "Has children",
            },
            "height": {
                "uz": "Bo'y mos",
                "ru": "Рост подходит",
                "en": "Height compatible",
            },
            "religion": {
                "uz": "Din: {religion}",
                "ru": "Религия: {religion}",
                "en": "Religion: {religion}",
            },
            "goals_close": {
                "uz": "Maqsadlar yaqin",
                "ru": "Цели близки",
                "en": "Goals align well",
            },
            "goals_partial": {
                "uz": "Maqsadlar qisman mos",
                "ru": "Цели частично совпадают",
                "en": "Goals partially align",
            },
            "family_goal": {
                "uz": "Oila qurish maqsadi",
                "ru": "Цель — создание семьи",
                "en": "Family-building goal",
            },
            "interests": {
                "uz": "Qiziqishlar yaqin",
                "ru": "Интересы близки",
                "en": "Shared interests",
            },
        }
        tmpl = templates.get(key, {}).get(lang) or templates.get(key, {}).get("uz", key)
        return tmpl.format(**kwargs)

    # Each part gives a share (0..1) of its weight, so two different people
    # almost never land on the same number - the old all-or-nothing buckets
    # put most pairs on the same 70-something score.
    parts: dict[str, float] = {}
    reasons: list[str] = []

    v_age = age_from_birth(viewer.get("birth_date", "2000-01-01"))
    c_age = age_from_birth(candidate.get("birth_date", "2000-01-01"))

    def age_fit(age: int, lo, hi) -> float:
        lo, hi = int(lo or 18), int(hi or 60)
        if lo > hi:
            lo, hi = hi, lo
        mid, half = (lo + hi) / 2, max(1.0, (hi - lo) / 2)
        if lo <= age <= hi:
            return 1.0 - 0.4 * abs(age - mid) / half      # 0.6 at the edge, 1.0 in the middle
        return max(0.0, 0.5 - 0.12 * min(abs(age - lo), abs(age - hi)))

    # 1. Age, both ways: is she in my range, am I in hers (25)
    mine = age_fit(c_age, viewer.get("search_age_min", 18), viewer.get("search_age_max", 60))
    theirs = age_fit(v_age, candidate.get("search_age_min", 18), candidate.get("search_age_max", 60))
    parts["age"] = 15 * mine + 10 * theirs
    if mine >= 0.6:
        reasons.append(reason("age_in_range", age=c_age))

    # 2. Looking for each other's gender (gate, not points)
    gender_ok = (not viewer.get("search_gender") or viewer.get("search_gender") == candidate.get("gender")) and \
                (not candidate.get("search_gender") or candidate.get("search_gender") == viewer.get("gender"))

    # 3. Location (15)
    vr, cr = viewer.get("region") or "", candidate.get("region") or ""
    loc = 0.0
    if vr and cr and vr == cr:
        loc = 12.0
        if viewer.get("district") and viewer.get("district") == candidate.get("district"):
            loc += 3.0
        reasons.append(cr)
    elif vr and cr:
        loc = 6.0 if (viewer.get("relocation") or candidate.get("relocation")) else 2.0
        if viewer.get("search_region") in (cr,):
            loc += 4.0
    else:
        loc = 5.0
    parts["location"] = loc

    # 4. Family situation (15)
    vm, cm = viewer.get("marital_status"), candidate.get("marital_status")
    if vm and cm:
        fam = 8.0 if vm == cm else (6.0 if {vm, cm} <= {"divorced", "widowed"} else 3.0)
        if vm == cm:
            reasons.append(reason("marital"))
    else:
        fam = 4.0
    vk, ck = bool(viewer.get("has_children")), bool(candidate.get("has_children"))
    if vk == ck:
        fam += 7.0 if not vk else 6.0
        reasons.append(reason("has_children") if ck else reason("no_children"))
    else:
        fam += 3.0
    parts["family"] = fam

    # 5. Values and habits (15)
    vals = 0.0
    if viewer.get("religion") and candidate.get("religion"):
        if viewer["religion"].strip().lower() == candidate["religion"].strip().lower():
            vals += 10.0
            reasons.append(reason("religion", religion=candidate.get("religion")))
    else:
        vals += 5.0
    order = {"no": 0, "sometimes": 1, "yes": 2}
    for habit in ("smoking", "alcohol"):
        a, b = order.get(viewer.get(habit) or ""), order.get(candidate.get(habit) or "")
        vals += 1.25 if a is None or b is None else 2.5 * (1 - abs(a - b) / 2)
    parts["values"] = vals

    # 6. Education (5)
    levels = {"o'rta": 0, "o'rta maxsus": 1, "talaba": 2, "bakalavr": 2, "oliy": 3, "magistr": 4, "phd": 5}
    norm = lambda v: str(v or "").strip().lower().replace("‘", "'").replace("’", "'").replace("ʻ", "'")
    ea, eb = levels.get(norm(viewer.get("education"))), levels.get(norm(candidate.get("education")))
    parts["education"] = 2.5 if ea is None or eb is None else max(0.0, 5.0 - 1.5 * abs(ea - eb))

    # 7. Height (5): for a man and a woman, the man a bit taller fits best;
    # unknown (0) is neutral.
    vh, ch = viewer.get("height_cm") or 0, candidate.get("height_cm") or 0
    if not vh or not ch or viewer.get("gender") == candidate.get("gender"):
        hfit = 0.5
    else:
        man, woman = (vh, ch) if viewer.get("gender") == "male" else (ch, vh)
        d = man - woman
        hfit = 1.0 if 2 <= d <= 25 else (0.5 if -2 < d < 2 else max(0.0, 0.5 - abs(d) / 40) if d < 0 else 0.6)
    parts["height"] = 5 * hfit
    if hfit >= 1.0:
        reasons.append(reason("height"))

    # 8. Goals, about-me and job words (10)
    def words(u: dict) -> set:
        txt = " ".join(str(u.get(k) or "") for k in ("looking_for", "bio", "profession")).lower()
        return {w.strip(".,!?;:()\"'") for w in txt.split() if len(w) >= 4}
    wa, wb = words(viewer), words(candidate)
    if wa and wb:
        j = len(wa & wb) / max(1, len(wa | wb))
        parts["goals"] = 10 * min(1.0, j * 3.0) if j else 1.0   # a third of the words shared = full
        if j >= 0.25:
            reasons.append(reason("goals_close"))
        elif j > 0.08:
            reasons.append(reason("interests"))
    else:
        parts["goals"] = 3.0

    total = sum(parts.values()) / 90.0 * 100.0
    if not gender_ok:
        total *= 0.5
    score = int(round(max(0.0, min(100.0, total))))
    return score, reasons[:6]


def match_label(score: int) -> str:
    if score >= 80:
        return "Juda mos"
    if score >= 60:
        return "Mos"
    if score >= 40:
        return "Qisman mos"
    return "Mos emas"


# ---- Completeness ----
PROFILE_FIELDS = [
    "gender", "birth_date", "country", "region", "district",
    "marital_status", "has_children", "height_cm", "weight_kg",
    "education", "profession", "religion", "looking_for",
    "search_region", "photo_url", "bio", "name",
]


def compute_completeness(user: dict) -> int:
    filled = 0
    for f in PROFILE_FIELDS:
        v = user.get(f)
        if v not in (None, "", 0) or (isinstance(v, bool)):
            filled += 1
    return int(filled / len(PROFILE_FIELDS) * 100)


# ---- Last-active formatting ----
def last_active_minutes(dt: Optional[datetime]) -> int:
    """Return total minutes since `dt`. -1 if unknown/null. 0 if < 1 min."""
    if not dt:
        return -1
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except Exception:
            return -1
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    diff = (datetime.now(timezone.utc) - dt).total_seconds()
    return max(0, int(diff / 60))


def last_active_label(dt: Optional[datetime]) -> str:
    """Legacy label, retained for backward compatibility. Frontend should use last_active_minutes."""
    mins = last_active_minutes(dt)
    if mins < 0:
        return "—"
    if mins < 5:
        return "Online"
    if mins < 60:
        return f"{mins}m"
    if mins < 1440:
        return f"{mins // 60}h"
    return f"{mins // 1440}d"


def is_online(dt: Optional[datetime]) -> bool:
    if not dt:
        return False
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except Exception:
            return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() < 300
