"""Auth, profile, file upload routes."""
from __future__ import annotations

import asyncio
import os
import re
import time
from datetime import timedelta
from typing import Optional

from fastapi import APIRouter, Body, Depends, File, Header, HTTPException, Query, Request, UploadFile
from starlette.responses import Response

from auth import (
    check_account,
    create_token,
    decode_token,
    get_current_user_id,
    validate_telegram_init_data,
)
from core import (
    _client_ip,
    MAX_EXTRA_PHOTOS,
    ADMIN_BOT_TOKEN,
    ADMIN_EMAIL,
    TELEGRAM_BOT_TOKEN,
    check_pw,
    db,
    get_user,
    get_webapp_url,
    hash_pw,
    iso,
    log,
    now_utc,
    own_photo_url,
    own_photos,
    parse_dt,
    photo_is_public,
    push_notif,
    rate_limit_auth,
    user_public,
)
from models import (
    AuthResponse,
    LoginRequest,
    MessageFilters,
    OnboardingProfile,
    RegisterRequest,
    TelegramAuthRequest,
    UpdateProfileRequest,
    new_id,
)
from services import compute_completeness, age_from_birth, send_telegram_message
from storage import MIME, get_object, put_object

router = APIRouter(tags=["auth"])


# owner_id -> (expires_at, photo_is_public, {storage paths of the profile photos}).
# Image requests come in bursts (a whole feed page), so the owner lookup is kept
# for a short while instead of costing a DB round trip per picture.
_OWNER_PHOTO_CACHE: dict = {}
_OWNER_PHOTO_TTL = 20.0


async def _owner_photo_info(owner_id: str):
    now = time.monotonic()
    hit = _OWNER_PHOTO_CACHE.get(owner_id)
    if hit and hit[0] > now:
        return hit[1], hit[2]
    u = await db.users.find_one({"id": owner_id}, {"_id": 0, "photo_public": 1, "photo_url": 1, "photos": 1}) or {}
    paths = set()
    for url in [own_photo_url(u)] + own_photos(u):
        if url:
            paths.add(url.split("/api/files/", 1)[1].split("?", 1)[0])
    info = (photo_is_public(u), paths)
    if len(_OWNER_PHOTO_CACHE) > 5000:
        _OWNER_PHOTO_CACHE.clear()
    _OWNER_PHOTO_CACHE[owner_id] = (now + _OWNER_PHOTO_TTL, info[0], info[1])
    return info


async def _may_access_file(uid: str, is_admin: bool, rec: dict) -> bool:
    owner_id = rec.get("owner_id")
    if not owner_id:
        return bool(is_admin)
    # Admin can access all files
    if is_admin:
        return True
    # Owner can always access their own files
    if uid == owner_id:
        return True
    # Guests (profile not finished) see only a few profiles' photos.
    from guest import guest_scope
    scope = await guest_scope(uid)
    if scope is not None and owner_id not in scope:
        return False
    path = rec.get("storage_path") or ""
    unlocked = None  # looked up lazily, at most once

    async def has_unlock() -> bool:
        nonlocal unlocked
        if unlocked is None:
            unlocked = bool(await db.photo_unlocks.find_one(
                {"requester_id": uid, "target_id": owner_id, "approved": True}, {"_id": 1}))
        return unlocked

    if rec.get("is_public", True):
        # Profile photos are open unless their owner closed them: then only
        # people the owner approved can fetch the file itself (not just the
        # feed, which already hides it).
        public, photo_paths = await _owner_photo_info(owner_id)
        if public or path not in photo_paths:
            return True
        return await has_unlock()
    # Private files (verification proofs, receipts, ...): owner/admin only - a
    # photo unlock does NOT open them - plus voice notes shared inside a chat.
    if path:
        shared = await db.messages.find_one(
            {
                "$or": [
                    {"from_user_id": uid, "to_user_id": owner_id},
                    {"from_user_id": owner_id, "to_user_id": uid},
                ],
                "meta.voice_url": {"$regex": re.escape(path)},
            },
            {"_id": 1},
        )
        if shared:
            return True
    return False


async def notify_new_profile_to_relevant_users(new_user: dict) -> None:
    uid = new_user.get("id")
    if not uid:
        return

    gender = new_user.get("gender")
    region = new_user.get("region")
    district = new_user.get("district")
    name = new_user.get("name") or "Yangi foydalanuvchi"
    age = age_from_birth(new_user.get("birth_date", "2000-01-01"))

    if gender == "female":
        target_gender = "male"
    elif gender == "male":
        target_gender = "female"
    else:
        return

    if not region:
        return

    webapp_url = get_webapp_url()
    profile_url = f"{webapp_url}/candidate/{uid}"

    location_line = region
    if district:
        location_line = f"{region} · {district}"

    text = (
        "💌 Sizga mos yangi anketa qo‘shildi\n\n"
        f"{name}, {age} yosh\n"
        f"{location_line}\n\n"
        "🟢 Yaqinda ro‘yxatdan o‘tgan\n\n"
        "👇 Anketani ko‘rish uchun bosing"
    )

    keyboard = {
        "inline_keyboard": [
            [
                {
                    "text": "👀 Anketani ko‘rish",
                    "web_app": {"url": profile_url},
                }
            ]
        ]
    }

    # Only people the newcomer actually fits: opposite gender (a man never
    # gets a male anketa), the recipient is searching for the newcomer's
    # gender, the newcomer's age is inside the recipient's range, same
    # region, not blocked, and match-notifications not muted.
    query = {
        "onboarded": True,
        "gender": target_gender,
        "search_gender": gender,
        "search_age_min": {"$lte": age},
        "search_age_max": {"$gte": age},
        "region": region,
        "blocked": {"$ne": True},
        "notification_prefs.disable_match": {"$ne": True},
        "telegram_id": {"$exists": True, "$ne": None},
        "id": {"$ne": uid},
    }

    cursor = db.users.find(query, {"_id": 0, "id": 1, "telegram_id": 1}).limit(50)

    async for target in cursor:
        tg_id = target.get("telegram_id")
        if not tg_id:
            continue

        try:
            await send_telegram_message(
                int(tg_id),
                text,
                reply_markup=keyboard,
            )
        except Exception as e:
            log.warning(f"new profile telegram notification failed: {e}")


@router.get("/")
async def health():
    return {"status": "ok", "service": "fidem"}


def _build_me_payload(user: dict) -> dict:
    """Full profile shape returned by GET /auth/me. Shared so login/register/
    telegram-auth can embed it directly and skip a follow-up /auth/me call."""
    pub = user_public(user, include_private=True)
    pub["email"] = user.get("email")
    pub["email_verified"] = bool(user.get("email_verified"))
    pub["has_password"] = bool(user.get("password_hash"))
    pub["telegram_id"] = user.get("telegram_id")
    pub["telegram_username"] = user.get("telegram_username")
    pub["onboarded"] = user.get("onboarded", False)
    pub["is_admin"] = user.get("is_admin", False)
    pub["message_filters"] = user.get("message_filters", {})
    pub["birth_date"] = user.get("birth_date")
    pub["country"] = user.get("country")
    pub["search_country"] = user.get("search_country")
    pub["search_region"] = user.get("search_region")
    pub["search_age_min"] = user.get("search_age_min", 18)
    pub["search_age_max"] = user.get("search_age_max", 60)
    pub["search_gender"] = user.get("search_gender")
    pub["looking_for"] = user.get("looking_for")
    pub["language"] = user.get("language", "uz")
    # Owner-only shareable contacts (Sozlamalar) - never in user_public.
    pub["contact_phone"] = user.get("contact_phone", "")
    pub["contact_telegram"] = user.get("contact_telegram", "")
    pub["contact_instagram"] = user.get("contact_instagram", "")
    # Paid-plan period end (None for grandfathered/legacy purchases).
    pub["plan_until"] = user.get("plan_until")
    # "women_free" while the launch promo gives this account Premium.
    pub["plan_source"] = user.get("plan_source") or ("paid" if user.get("plan") in ("standard", "premium", "vip") else None)
    # "needs_selfie": a woman who gets Premium free as soon as she verifies.
    pub["women_promo"] = "active" if user.get("plan_source") == "women_free" else user.get("women_promo")
    pub["verified_selfie"] = bool(user.get("verified_selfie"))
    return pub


async def _is_banned(kind: str, value: str) -> bool:
    """Was this email / Telegram id banned before its account was deleted? (account.py)"""
    import account
    return await db.banned_identities.find_one({"hash": account.identity_hash(kind, value)}, {"_id": 1}) is not None


@router.post("/auth/register", response_model=AuthResponse)
async def register(req: RegisterRequest, request: Request):
    rate_limit_auth(request, req.email)
    import account
    account.check_password(req.password)
    existing = await db.users.find_one({"email": req.email.lower()})
    if existing:
        raise HTTPException(400, "Email already registered")
    if await _is_banned("email", req.email):
        raise HTTPException(403, "account_blocked")
    
    # Get client IP and user agent for analytics
    client_ip = _client_ip(request)
    user_agent = request.headers.get("user-agent", "unknown")
    
    uid = new_id()
    doc = {
        "id": uid,
        "email": req.email.lower(),
        "email_verified": False,
        # bcrypt takes ~0.2 s of CPU: off the event loop so one sign-up
        # doesn't stall every other request in this single worker.
        "password_hash": await asyncio.to_thread(hash_pw, req.password),
        "name": req.name or req.email.split("@")[0],
        "created_at": iso(now_utc()),
        "last_active": iso(now_utc()),
        "onboarded": False,
        "verified_identity": False,
        "verified_selfie": False,
        "verified_financial": False,
        "plan": "free",
        "balance": 0,
        "blocked": False,
        "ip_address": client_ip,
        "user_agent": user_agent,
        "fraud_score": 0,
        "fraud_reasons": [],
        "flagged_as_bot": False,
    }
    
    # Check for multiple accounts from same IP (potential fraud)
    ip_count = await db.users.count_documents({"ip_address": client_ip, "created_at": {"$gte": iso(now_utc() - timedelta(hours=24))}})
    if ip_count >= 3:
        doc["fraud_score"] = 30
        doc["fraud_reasons"] = ["multiple_accounts_same_ip"]
        doc["flagged_as_bot"] = True
    
    await db.users.insert_one(doc)
    return AuthResponse(token=create_token(uid), user_id=uid, onboarded=False, user=_build_me_payload(doc))


@router.post("/auth/login", response_model=AuthResponse)
async def login(req: LoginRequest, request: Request):
    rate_limit_auth(request, req.email)
    user = await db.users.find_one({"email": req.email.lower()})
    if not user or not await asyncio.to_thread(check_pw, req.password, user.get("password_hash", "")):
        raise HTTPException(401, "Invalid credentials")
    is_admin = bool(user.get("is_admin", False))
    return AuthResponse(
        token=create_token(user["id"], is_admin=is_admin),
        user_id=user["id"],
        is_admin=is_admin,
        onboarded=user.get("onboarded", False),
        user=_build_me_payload(user),
    )


@router.post("/auth/telegram", response_model=AuthResponse)
async def auth_telegram(req: TelegramAuthRequest, request: Request):
    if not TELEGRAM_BOT_TOKEN:
        raise HTTPException(503, "Bot token not configured")
    tg_user = validate_telegram_init_data(req.init_data, TELEGRAM_BOT_TOKEN)
    tg_id = str(tg_user.get("id") or "")
    if not tg_id:
        raise HTTPException(400, "No telegram user id")

    # Get client IP and user agent for analytics
    client_ip = _client_ip(request)
    user_agent = request.headers.get("user-agent", "unknown")

    existing = await db.users.find_one({"telegram_id": tg_id})
    if existing:
        await db.users.update_one(
            {"id": existing["id"]},
            {"$set": {"last_active": iso(now_utc()), "ip_address": client_ip, "user_agent": user_agent}},
        )
        existing.update({"last_active": iso(now_utc()), "ip_address": client_ip, "user_agent": user_agent})
        return AuthResponse(
            token=create_token(existing["id"], is_admin=existing.get("is_admin", False)),
            user_id=existing["id"],
            is_admin=existing.get("is_admin", False),
            onboarded=existing.get("onboarded", False),
            user=_build_me_payload(existing),
        )

    if await _is_banned("tg", tg_id):
        raise HTTPException(403, "account_blocked")
    uid = new_id()
    name = (tg_user.get("first_name", "") + " " + tg_user.get("last_name", "")).strip() or f"User{tg_id[-4:]}"
    
    # Check for multiple accounts from same IP (potential fraud)
    ip_count = await db.users.count_documents({"ip_address": client_ip, "created_at": {"$gte": iso(now_utc() - timedelta(hours=24))}})
    fraud_score = 0
    fraud_reasons = []
    flagged_as_bot = False
    if ip_count >= 3:
        fraud_score = 30
        fraud_reasons = ["multiple_accounts_same_ip"]
        flagged_as_bot = True
    
    doc = {
        "id": uid,
        "telegram_id": tg_id,
        "telegram_username": tg_user.get("username"),
        "telegram_language": tg_user.get("language_code", "uz"),
        "name": name,
        "created_at": iso(now_utc()),
        "last_active": iso(now_utc()),
        "onboarded": False,
        "verified_identity": True,
        "verified_selfie": False,
        "verified_financial": False,
        "plan": "free",
        "balance": 0,
        "blocked": False,
        "ip_address": client_ip,
        "user_agent": user_agent,
        "fraud_score": fraud_score,
        "fraud_reasons": fraud_reasons,
        "flagged_as_bot": flagged_as_bot,
        "referral_id": uid[:8],
    }
    await db.users.insert_one(doc)

    pend = await db.pending_refs.find_one({"telegram_id": tg_id})
    # Which ad link brought this person (ad_links.py): the bot /start link, or
    # a Mini App link opened directly (start_param in the signed initData).
    try:
        import ad_links
        from urllib.parse import parse_qsl
        start_param = dict(parse_qsl(req.init_data or "")).get("start_param")
        ad_code = await ad_links.source_for_new_user(tg_id, start_param, pend)
        if ad_code:
            await db.users.update_one({"id": uid}, {"$set": {"ad_source": ad_code}})
            doc["ad_source"] = ad_code
    except Exception:
        log.warning("ad source attribution failed", exc_info=True)
    if pend:
        # Sofsavdo click token - independent of the Fidem-internal referral
        # attribution below (a pending_refs doc carries exactly one of the two,
        # never both - see routers/telegram_r.py's _handle_start).
        if pend.get("sofsavdo_click_token"):
            await db.users.update_one({"id": uid}, {"$set": {"sofsavdo_click_token": pend["sofsavdo_click_token"]}})

        if pend.get("ref_code"):
            # Phase 1.6: Anti-fraud - self-referral prevention
            ref_code = pend["ref_code"]
            ref_owner = await db.users.find_one({"referral_id": ref_code})
            if not ref_owner:
                ref_owner = await db.users.find_one({"referral_username_lower": ref_code.lower()})

            # Block self-referral (same telegram_id)
            if not (ref_owner and ref_owner.get("telegram_id") == tg_id):
                # Attribution only - no reward here. A bare "/start CODE" text
                # message costs the sender nothing and proves nothing (no
                # WebApp session, no real account yet) - the actual referral
                # economy only pays out once real signals exist: the tier-capped
                # 50% cash cut of the invitee's first paid subscription
                # (payments_r.py), or the 100 so'm internal-balance bonus below
                # once they complete full onboarding (AI-verified photo + 80%+
                # profile). An earlier, separate instant-balance click-bonus
                # used to fire right here; it was never surfaced in any UI/i18n
                # string and duplicated the real reward system, so it has been
                # removed rather than kept as an invisible, undocumented perk.
                await db.users.update_one({"id": uid}, {"$set": {"referred_by": ref_code}})

        await db.pending_refs.delete_one({"telegram_id": tg_id})

    return AuthResponse(token=create_token(uid), user_id=uid, onboarded=False, user=_build_me_payload(doc))


@router.post("/auth/admin/telegram", response_model=AuthResponse)
async def auth_admin_telegram(req: TelegramAuthRequest):
    """Login for the Fidemadminbot Mini App only - verified against
    ADMIN_BOT_TOKEN (a different bot/secret than the user-facing app), and
    gated on the same admin allowlist the Telegram alert bot uses
    (ADMIN_TELEGRAM_IDS, or an is_admin user with a matching telegram_id).
    Nothing else can reach this: a regular user's initData is signed by the
    OTHER bot's token and fails validation here outright."""
    if not ADMIN_BOT_TOKEN:
        raise HTTPException(503, "Admin bot token not configured")
    tg_user = validate_telegram_init_data(req.init_data, ADMIN_BOT_TOKEN)
    tg_id = str(tg_user.get("id") or "")
    if not tg_id:
        raise HTTPException(400, "No telegram user id")

    from admin_bot import is_admin_tg

    if not await is_admin_tg(int(tg_id)):
        raise HTTPException(403, "Bu Telegram hisobi admin sifatida sozlanmagan")

    existing = await db.users.find_one({"telegram_id": tg_id, "is_admin": True})
    if not existing:
        # First bot login for this Telegram id: link it to the canonical
        # admin account (seeded from ADMIN_EMAIL/ADMIN_PASSWORD at startup)
        # so the browser login and the bot login share one identity/audit
        # trail instead of the frontend having to render a bare, profile-
        # less session. Safe to do without extra confirmation: is_admin_tg()
        # above already proved this id is in ADMIN_TELEGRAM_IDS, which only
        # the deployer controls.
        canonical = await db.users.find_one({"email": ADMIN_EMAIL.lower(), "is_admin": True})
        if canonical:
            await db.users.update_one({"id": canonical["id"]}, {"$set": {"telegram_id": tg_id}})
            existing = await db.users.find_one({"id": canonical["id"]})

    admin_sub = existing["id"] if existing else f"tg:{tg_id}"
    return AuthResponse(
        token=create_token(admin_sub, is_admin=True),
        user_id=admin_sub,
        is_admin=True,
        onboarded=True,
        user=_build_me_payload(existing) if existing else None,
    )


@router.get("/auth/me")
async def me(uid: str = Depends(get_current_user_id)):
    user = await get_user(uid)
    # Photos became open-by-default. Accounts that never chose (no explicit
    # photo_public) are told once, with the way to hide theirs. The atomic
    # flag makes concurrent /auth/me calls send it a single time.
    if user.get("onboarded") and "photo_public" not in user and not user.get("photo_notice_sent"):
        res = await db.users.update_one({"id": uid, "photo_notice_sent": {"$ne": True}}, {"$set": {"photo_notice_sent": True}})
        if res.modified_count == 1:
            lang = user.get("language", "uz")
            text = _PHOTO_NOTICE.get(lang, _PHOTO_NOTICE["uz"])
            asyncio.create_task(push_notif(uid, "privacy", text, link="/me"))
    return _build_me_payload(user)


# The short signup (name, birth date, place, family status, photo) completes
# ~47% of the profile; the referral signup bonus keeps its "real profile" bar
# (verified photo + terms + core facts) at 40%.
REFERRAL_MIN_COMPLETENESS = 40
REFERRAL_MIN_INVITER_AGE_DAYS = int(os.environ.get("REFERRAL_MIN_INVITER_AGE_DAYS", "3"))

_PHOTO_NOTICE = {
    "uz": "📸 Endi profil rasmlari hammaga ochiq ko'rinadi. Rasmingizni yopmoqchi bo'lsangiz: «Men» bo'limida «Rasm hammaga ochiq» ni o'chiring.",
    "ru": "📸 Теперь фото профилей видны всем. Чтобы скрыть своё фото, выключите «Фото открыто для всех» в разделе «Я».",
    "en": "📸 Profile photos are now visible to everyone. To hide yours, turn off “Photo visible to everyone” under Me.",
}

_OWN_FILE_RE = re.compile(r"/api/files/([0-9a-fA-F]{24})/?(?:\?.*)?$")


async def _require_own_photo(uid: str, photo_url: str) -> None:
    """A profile photo must be a file this user uploaded through /files/upload.

    Anything else (an arbitrary external URL) would bypass the face check,
    hotlink third-party content into other people's browsers, and - when it
    is fetched for verification - turn the server into a fetch-any-URL proxy.
    """
    m = _OWN_FILE_RE.search(photo_url or "")
    rec = await db.files.find_one({"storage_path": m.group(1), "owner_id": uid, "is_deleted": False}) if m else None
    if not rec:
        raise HTTPException(400, "photo_invalid:not_own_file")


async def _verify_profile_photo(uid: str, photo_url: str) -> None:
    """Run the face check for a photo and record the outcome on the user.

    Genuine rejections raise HTTP 400 `photo_invalid:<code>`; an unavailable
    AI backend lets the user through unverified (see onboard()).
    """
    from ai_service import verify_face_photo

    result = await verify_face_photo(image_url=photo_url)
    code = result.get("code") or "other"
    if not result.get("valid"):
        await db.users.update_one({"id": uid}, {"$set": {"photo_verified": False, "photo_verification_code": code}})
        if code != "verification_unavailable":
            raise HTTPException(400, f"photo_invalid:{code}")
    else:
        await db.users.update_one(
            {"id": uid},
            {"$set": {"photo_verified": True, "photo_verified_at": iso(now_utc()), "photo_verification_code": "ok"}},
        )


@router.post("/profile/guest")
async def guest_start(search_gender: str = Body(..., embed=True), uid: str = Depends(get_current_user_id)):
    """Guest mode: the one question before looking around - who they look
    for, so the feed shows the right people. Nothing else is asked yet."""
    if search_gender not in ("male", "female"):
        raise HTTPException(400, "search_gender")
    user = await get_user(uid)
    if user.get("onboarded"):
        return {"ok": True}
    await db.users.update_one(
        {"id": uid},
        {"$set": {"search_gender": search_gender, "guest_started_at": user.get("guest_started_at") or iso(now_utc())}},
    )
    return {"ok": True}


@router.post("/profile/onboard")
async def onboard(req: OnboardingProfile, uid: str = Depends(get_current_user_id)):
    update = req.model_dump()

    photo_url = (update.get("photo_url") or "").strip()
    if not photo_url:
        raise HTTPException(400, "photo_required")

    user = await get_user(uid)
    was_onboarded = bool(user.get("onboarded"))

    # Adults only (the signup wheel already stops at 18; the server must too).
    # (Existing accounts re-sending their stored date while completing the
    # profile are not re-judged.)
    if not was_onboarded or update.get("birth_date") != user.get("birth_date"):
        birth_age = age_from_birth(update.get("birth_date") or "")
        if birth_age < 18 or birth_age > 100:
            raise HTTPException(400, "age_restricted")

    # Legal consent gate: the first onboarding is the platform's "signature
    # moment" - terms of use, privacy policy and the serious-intent pledge
    # must be explicitly accepted (checkboxes in the consent screen). The
    # acceptance timestamp + version are stored as the durable record.
    consented = bool(update.pop("terms_accepted", False))
    referral_code = (update.pop("referral_code", None) or "").strip().lstrip("@")
    if not was_onboarded:
        if not consented:
            raise HTTPException(400, "terms_required")
        update["terms_accepted_at"] = iso(now_utc())
        update["terms_version"] = "1.0"

        # Optional manual referral attribution ("Sizni kim taklif qildi?").
        # Deep-link attribution from registration wins; self-referral is a no-op.
        if referral_code and not user.get("referred_by"):
            ref_owner = await db.users.find_one({"referral_id": referral_code})
            if not ref_owner:
                ref_owner = await db.users.find_one({"referral_username_lower": referral_code.lower()})
            if ref_owner and ref_owner.get("id") != uid:
                update["referred_by"] = ref_owner.get("referral_id") or referral_code

    if was_onboarded:
        # Name is an identity-anchor field: once onboarding is complete,
        # letting this "complete/edit profile" endpoint silently rename the
        # user would let anyone reinvent themselves daily after other users
        # have already matched/verified/chatted with the original name.
        # Keep the original name regardless of what the client submits.
        update.pop("name", None)

    if photo_url != (user.get("photo_url") or ""):
        await _require_own_photo(uid, photo_url)
    if not user.get("photo_verified"):
        await _verify_profile_photo(uid, photo_url)

    update["onboarded"] = True
    update["last_active"] = iso(now_utc())
    if not was_onboarded:
        # New accounts start with an open photo (stated on the photo step); the
        # explicit value also marks that nobody needs the one-time notice below.
        update.setdefault("photo_public", True)
        update["photo_notice_sent"] = True

    await db.users.update_one({"id": uid}, {"$set": update})
    from guest import forget as _forget_guest
    _forget_guest(uid)   # photos open right away, not after the cache expires

    fresh = await get_user(uid)
    completeness = compute_completeness(fresh)

    await db.users.update_one(
        {"id": uid},
        {"$set": {"completeness": completeness}},
    )

    if not was_onboarded:
        # Fire-and-forget: up to 50 Telegram sends must not delay the
        # newcomer's own onboarding response.
        asyncio.create_task(notify_new_profile_to_relevant_users(fresh))


        # Referral signup reward - a small, non-withdrawable internal-balance
        # bonus (NOT the cash referral_earnings pipeline used for paid
        # subscriptions) so a farm of free-tier signups can only ever cost
        # the business in-app inventory, never real money. Credited
        # immediately (no hold/approval step needed, unlike cash earnings)
        # since there is no cash-out risk - but still gated on the new
        # account not being fraud-flagged, and requires the trigger that was
        # already the right one: full onboarding completion (AI-verified
        # photo + 80%+ profile + terms), never a bare "/start" text message.
        referred_by = fresh.get("referred_by")
        if referred_by and completeness >= REFERRAL_MIN_COMPLETENESS and not fresh.get("flagged_as_bot"):
            inviter = await db.users.find_one({"referral_id": referred_by})
            if not inviter:
                inviter = await db.users.find_one({"referral_username_lower": referred_by.lower()})

            if inviter:
                # Same minimum inviter age as the paid-referral reward (3 days).
                # It was 30 here, so in a newly launched app nobody could earn the bonus.
                inviter_age = now_utc() - parse_dt(inviter.get("created_at", now_utc()))
                if inviter_age >= timedelta(days=REFERRAL_MIN_INVITER_AGE_DAYS):
                    # Check for duplicate earning (idempotency)
                    existing_earning = await db.users.find_one(
                        {
                            "id": inviter["id"],
                            "referral_earnings.referred_user_id": uid,
                            "referral_earnings.type": "signup_free"
                        }
                    )

                    if not existing_earning:
                        SIGNUP_BONUS = 100
                        # Kept for record-keeping/analytics parity with the
                        # cash earning types - not used to gate anything,
                        # since this bonus is credited immediately.
                        earning_record = {
                            "id": new_id(),
                            "user_id": inviter["id"],
                            "referred_user_id": uid,
                            "type": "signup_free",
                            "amount": SIGNUP_BONUS,
                            "status": "credited",
                            "created_at": iso(now_utc()),
                            "hold_until": None,
                            "approved_at": iso(now_utc()),
                            "paid_at": None,
                            "gross_amount": SIGNUP_BONUS,
                            "tax_amount": 0,
                            "net_amount": SIGNUP_BONUS,
                            "level": 1,
                        }
                        await db.users.update_one(
                            {"id": inviter["id"]},
                            {
                                "$push": {"referral_earnings": earning_record},
                                "$inc": {"balance": SIGNUP_BONUS},
                            }
                        )
                        import invite_prompts
                        bonus_kind, bonus_days = await invite_prompts.grant_friend_bonus(inviter["id"])
                        days_line = (f" va +{bonus_days} kun {'Boost' if bonus_kind == 'boost' else 'Premium'}"
                                     if bonus_days else "")
                        await push_notif(
                            inviter["id"],
                            "referral",
                            f"🎉 Do'stingiz FIDEM'ga qo'shildi! +{SIGNUP_BONUS} so'm ichki balans{days_line} sizga yozildi.",
                            link="/referral",
                        )

    return {"ok": True, "completeness": completeness}


@router.patch("/profile")
async def update_profile(req: UpdateProfileRequest, uid: str = Depends(get_current_user_id)):
    from ai_service import verify_same_person_photo
    user = await get_user(uid)
    update = {k: v for k, v in req.model_dump().items() if v is not None}
    if user.get("onboarded"):
        # Name is an identity anchor (same rule as /profile/onboard): other
        # users matched/verified/chatted with this name.
        update.pop("name", None)
    # Extra gallery photos: only the user's own uploads, deduplicated, capped.
    if "photos" in update:
        wanted = []
        for url in update.pop("photos") or []:
            url = (url or "").strip()
            if "/api/files/" in url:
                url = url[url.find("/api/files/"):]   # host-independent form
            if url and url not in wanted:
                wanted.append(url)
        if len(wanted) > MAX_EXTRA_PHOTOS:
            raise HTTPException(400, "too_many_photos")
        for url in wanted:
            await _require_own_photo(uid, url)
        # Extra photos must be of the person themselves: no landscapes,
        # flowers, cars, memes or someone else (checked against the main photo).
        before = set(own_photos(user))
        main = own_photo_url(user)
        for url in wanted:
            if url in before or not main:
                continue
            res = await verify_same_person_photo(main, url, "gallery")
            if res.get("valid") is False:
                raise HTTPException(400, f"photo_invalid:{res.get('code') or 'no_person'}")
        update["photos"] = wanted
    new_photo = (update.pop("photo_url", None) or "").strip()
    if new_photo and new_photo != (user.get("photo_url") or ""):
        await _require_own_photo(uid, new_photo)
        await _verify_profile_photo(uid, new_photo)
        update["photo_url"] = new_photo
        # The selfie check proved the person matches the OLD main photo. A new
        # main photo keeps the badge only if it is the same face as the
        # approved selfie; otherwise the selfie has to be done again (this
        # closes "verify, then swap in someone else's photo").
        if user.get("verified_selfie"):
            selfie = await db.verifications.find_one(
                {"user_id": uid, "kind": "selfie", "status": "approved"}, {"_id": 0, "proof_url": 1},
                sort=[("created_at", -1)],
            )
            same = await verify_same_person_photo(selfie["proof_url"], new_photo, "main_vs_selfie") if selfie and selfie.get("proof_url") else {"valid": None}
            if same.get("valid") is not True:
                update["verified_selfie"] = False
                asyncio.create_task(push_notif(
                    uid, "verified",
                    "📸 Asosiy rasmingiz almashdi — selfie tasdiqni qayta o'ting (30 soniya).",
                    link="/verification",
                ))
    # Video intro is a VIP perk: setting a NEW video requires the plan;
    # clearing (empty string) is always allowed so a downgraded user can
    # remove theirs.
    if update.get("video_intro_url") and user.get("plan") != "vip":
        raise HTTPException(403, "video_requires_vip")
    locked = {"height_cm", "weight_kg", "marital_status", "has_children", "children_count"}

    # Only CHANGING an already-given fact re-opens verification; filling in a
    # value that was never provided (height/weight are optional at signup) is
    # just completing the profile.
    changed_locked = any(
        k in update and user.get(k) not in (None, "", 0) and update[k] != user.get(k) for k in locked
    )
    if user.get("onboarded") and changed_locked:
        update["verified_selfie"] = False
        update["pending_admin_review"] = True

    await db.users.update_one({"id": uid}, {"$set": update})

    fresh = await get_user(uid)
    completeness = compute_completeness(fresh)

    await db.users.update_one(
        {"id": uid},
        {"$set": {"completeness": completeness}},
    )

    return {"ok": True, "completeness": completeness}


@router.patch("/profile/language")
async def set_language(language: str = Body(..., embed=True), uid: str = Depends(get_current_user_id)):
    if language not in ("uz", "ru", "en"):
        raise HTTPException(400, "Unsupported language")
    await db.users.update_one({"id": uid}, {"$set": {"language": language}})
    return {"ok": True}


@router.patch("/profile/filters")
async def set_filters(req: MessageFilters, uid: str = Depends(get_current_user_id)):
    await db.users.update_one({"id": uid}, {"$set": {"message_filters": req.model_dump()}})
    return {"ok": True}


@router.post("/files/upload")
async def upload_file(request: Request, file: UploadFile = File(...), purpose: str = Query("profile"), uid: str = Depends(get_current_user_id)):
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > 9 * 1024 * 1024:
        raise HTTPException(413, "Max file size 8MB")

    ext = (file.filename or "").rsplit(".", 1)[-1].lower() if "." in (file.filename or "") else "bin"

    if ext not in MIME:
        raise HTTPException(400, "Only image (jpg/png/gif/webp) or PDF files are allowed")

    data = await file.read()

    if len(data) > 8 * 1024 * 1024:
        raise HTTPException(413, "Max file size 8MB")

    storage_path = f"{os.environ.get('APP_NAME', 'fidem')}/uploads/{uid}/{new_id()}.{ext}"

    try:
        result = await put_object(storage_path, data, MIME[ext])
    except Exception as e:
        log.error(f"upload failed: {e}")
        raise HTTPException(500, "Upload failed")

    await db.files.insert_one(
        {
            "id": new_id(),
            "owner_id": uid,
            "storage_path": result["path"],
            "content_type": MIME[ext],
            "size": result.get("size", len(data)),
            "is_deleted": False,
            # Profile photos are open by default; verification proofs and payment
            # receipts are uploaded with ?purpose=private and stay owner/admin only.
            "is_public": purpose != "private",
            "created_at": iso(now_utc()),
        }
    )

    return {"path": result["path"], "url": f"/api/files/{result['path']}"}


@router.get("/files/{path:path}")
async def serve_file(
    path: str,
    auth: Optional[str] = Query(None),
    authorization: Optional[str] = Header(default=None),
):
    token = None

    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
    elif auth:
        token = auth

    if not token:
        raise HTTPException(401, "Auth required")

    payload = decode_token(token)
    uid = payload.get("sub")
    if not uid:
        raise HTTPException(401, "Invalid token")
    await check_account(uid, payload.get("iat"))

    rec = await db.files.find_one(
        {"storage_path": path, "is_deleted": False},
        {"_id": 0},
    )

    if not rec:
        raise HTTPException(404, "File not found")

    if not await _may_access_file(uid, bool(payload.get("is_admin")), rec):
        raise HTTPException(403, "Forbidden")

    try:
        data, content_type = await get_object(path)
    except Exception:
        raise HTTPException(500, "Storage read failed")

    # Each upload gets a fresh UUID-based storage_path (see /files/upload), so
    # a given path's bytes never change - safe to cache aggressively. This is
    # the single biggest win for perceived speed on photo-heavy pages
    # (candidates grid, saved, chat avatars): without it every photo re-fetches
    # from GridFS on every render, even the same photo seen seconds earlier.
    # `private` (not `public`) because access is per-user authorized above -
    # only the requesting browser may cache it, not shared/proxy caches.
    return Response(
        content=data,
        media_type=rec.get("content_type", content_type),
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )
