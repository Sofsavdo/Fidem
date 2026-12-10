"""Unit tests for the security/correctness fixes made during the Phase 1 audit.

Most of these test pure logic (PII redaction, payment signature verification,
JWT, Telegram initData validation) without a live MongoDB. The can_initiate_chat
tests monkeypatch a fake db object instead. Run with:
pytest backend/tests/test_security_fixes.py
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "test_db")
os.environ.setdefault("JWT_SECRET", "test-secret-for-local-testing")

import core  # noqa: E402
import auth  # noqa: E402
import services  # noqa: E402
from routers import auth_r  # noqa: E402
from routers import chat_r  # noqa: E402


# ---------- user_public() PII redaction ----------
FULL_USER = {
    "id": "u1",
    "name": "Test User",
    "gender": "male",
    "birth_date": "1995-01-01",
    "region": "Tashkent",
    "email": "secret@example.com",
    "phone": "+998901234567",
    "telegram_id": "123456",
    "telegram_username": "secretuser",
    "ip_address": "1.2.3.4",
    "user_agent": "Mozilla/5.0",
    "created_at": "2024-01-01T00:00:00Z",
    "fraud_score": 42,
    "fraud_reasons": ["multi_account"],
    "flagged_as_bot": True,
}

PRIVATE_FIELDS = [
    "email", "phone", "telegram_id", "telegram_username",
    "ip_address", "user_agent", "created_at",
    "fraud_score", "fraud_reasons", "flagged_as_bot",
]


def test_user_public_default_excludes_pii():
    out = core.user_public(FULL_USER)
    for field in PRIVATE_FIELDS:
        assert field not in out, f"{field} leaked into default (other-user-facing) user_public() output"


def test_user_public_include_private_true_includes_pii():
    out = core.user_public(FULL_USER, include_private=True)
    for field in PRIVATE_FIELDS:
        assert field in out, f"{field} missing from include_private=True output"
    assert out["email"] == "secret@example.com"
    assert out["fraud_score"] == 42


def test_user_public_always_includes_safe_fields():
    out = core.user_public(FULL_USER)
    assert out["id"] == "u1"
    assert out["name"] == "Test User"
    assert out["region"] == "Tashkent"


def test_user_public_never_leaks_raw_coordinates():
    """Map M1: even if a stray geo_point ends up on the user doc, user_public
    (an allow-list) must never surface raw coordinates — only the boolean
    location_verified badge is public."""
    user_with_geo = {**FULL_USER, "geo_point": [69.28, 41.31], "location_verified": True}
    for out in (core.user_public(user_with_geo), core.user_public(user_with_geo, include_private=True), core.user_public_minimal(user_with_geo)):
        assert "geo_point" not in out
        assert out.get("location_verified") is True


# ---------- geo.py — Map M1 location verification ----------
def test_geo_region_from_coords_matches_known_cities():
    import geo
    assert geo.region_from_coords(41.31, 69.28) == "Toshkent shahri"
    assert geo.region_from_coords(39.65, 66.96) == "Samarqand"
    assert geo.region_from_coords(51.5, -0.12) is None  # London — outside UZ


def test_geo_coords_match_region():
    import geo
    assert geo.coords_match_region(41.31, 69.28, "Toshkent shahri") is True
    assert geo.coords_match_region(41.31, 69.28, "Buxoro") is False
    assert geo.coords_match_region(41.31, 69.28, "") is False


def test_geo_distance_bucket_is_coarse():
    import geo
    # never a precise figure — always rounded to 5km or a "50+"/"under 1" band
    assert geo.distance_bucket(4.8) == "~5 km"
    assert geo.distance_bucket(12.0) == "~10 km"
    assert geo.distance_bucket(0.4).startswith("1 km") or "under" in geo.distance_bucket(0.4)
    assert geo.distance_bucket(80) == "50+ km"


def test_geo_valid_coords():
    import geo
    assert geo.valid_coords(41.3, 69.2) is True
    assert geo.valid_coords(999, 0) is False
    assert geo.valid_coords("abc", None) is False


# ---------- CLICK payment signature verification ----------
def _click_md5(*parts) -> str:
    return hashlib.md5("".join(str(p) for p in parts).encode()).hexdigest()


@pytest.fixture(autouse=True)
def click_secret(monkeypatch):
    monkeypatch.setattr(services, "CLICK_SECRET_KEY", "test-click-secret")
    monkeypatch.setattr(services, "CLICK_SERVICE_ID", "12345")
    yield


def test_verify_click_sign_prepare_valid():
    form = {
        "click_trans_id": "1", "merchant_trans_id": "order1",
        "amount": "10000", "sign_time": "2026-01-01 00:00:00",
    }
    action = "0"
    form["sign_string"] = _click_md5(
        form["click_trans_id"], services.CLICK_SERVICE_ID, services.CLICK_SECRET_KEY,
        form["merchant_trans_id"], form["amount"], action, form["sign_time"],
    )
    assert services.verify_click_sign(form, action) is True


def test_verify_click_sign_prepare_rejects_tampered_amount():
    form = {
        "click_trans_id": "1", "merchant_trans_id": "order1",
        "amount": "10000", "sign_time": "2026-01-01 00:00:00",
    }
    action = "0"
    form["sign_string"] = _click_md5(
        form["click_trans_id"], services.CLICK_SERVICE_ID, services.CLICK_SECRET_KEY,
        form["merchant_trans_id"], form["amount"], action, form["sign_time"],
    )
    form["amount"] = "999999"  # attacker inflates the amount after signing
    assert services.verify_click_sign(form, action) is False


def test_verify_click_sign_complete_valid():
    form = {
        "click_trans_id": "1", "merchant_trans_id": "order1",
        "merchant_prepare_id": "77", "amount": "10000",
        "sign_time": "2026-01-01 00:00:00",
    }
    action = "1"
    form["sign_string"] = _click_md5(
        form["click_trans_id"], services.CLICK_SERVICE_ID, services.CLICK_SECRET_KEY,
        form["merchant_trans_id"], form["merchant_prepare_id"], form["amount"], action, form["sign_time"],
    )
    assert services.verify_click_sign(form, action) is True


def test_verify_click_sign_rejects_missing_signature():
    form = {"click_trans_id": "1", "merchant_trans_id": "order1", "amount": "10000", "sign_time": "x"}
    assert services.verify_click_sign(form, "0") is False


# ---------- JWT auth ----------
def test_create_and_decode_token_roundtrip():
    token = auth.create_token("user-42", is_admin=False)
    data = auth.decode_token(token)
    assert data["sub"] == "user-42"
    assert data["is_admin"] is False


def test_decode_token_rejects_garbage():
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc_info:
        auth.decode_token("not-a-real-jwt")
    assert exc_info.value.status_code == 401


def test_decode_token_rejects_wrong_secret():
    import jwt as pyjwt
    from fastapi import HTTPException
    bad_token = pyjwt.encode({"sub": "u1"}, "wrong-secret", algorithm="HS256")
    with pytest.raises(HTTPException):
        auth.decode_token(bad_token)


# ---------- Telegram WebApp initData validation ----------
def _build_valid_init_data(bot_token: str, user_json: str) -> str:
    params = {"auth_date": str(int(time.time())), "user": user_json}
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    params["hash"] = calc_hash
    return urlencode(params)


def test_validate_telegram_init_data_accepts_correctly_signed_payload():
    bot_token = "123456:FAKE-BOT-TOKEN-FOR-TESTS"
    user_json = '{"id": 555, "first_name": "Test"}'
    init_data = _build_valid_init_data(bot_token, user_json)
    user = auth.validate_telegram_init_data(init_data, bot_token)
    assert user["id"] == 555


def _signed_init_data(bot_token: str, **extra) -> str:
    params = {"user": '{"id": 1, "first_name": "T"}', **extra}
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    params["hash"] = hmac.new(secret_key, dcs.encode(), hashlib.sha256).hexdigest()
    from urllib.parse import urlencode
    return urlencode(params)


def test_init_data_rejects_stale_missing_and_future_auth_date():
    tok = "123456:FAKE-BOT-TOKEN-FOR-TESTS"
    now = int(time.time())
    assert auth.validate_telegram_init_data(_signed_init_data(tok, auth_date=str(now - 3600)), tok)["id"] == 1
    for bad in (
        _signed_init_data(tok, auth_date=str(now - auth.INITDATA_MAX_AGE - 60)),  # replayed old copy
        _signed_init_data(tok),                                                     # no auth_date at all
        _signed_init_data(tok, auth_date="abc"),
        _signed_init_data(tok, auth_date=str(now + 3600)),                          # from the future
    ):
        with pytest.raises(HTTPException) as e:
            auth.validate_telegram_init_data(bad, tok)
        assert e.value.status_code == 403


def test_validate_telegram_init_data_rejects_tampered_hash():
    from fastapi import HTTPException
    bot_token = "123456:FAKE-BOT-TOKEN-FOR-TESTS"
    user_json = '{"id": 555, "first_name": "Test"}'
    init_data = _build_valid_init_data(bot_token, user_json)
    tampered = init_data.replace("Test", "Hacker")
    with pytest.raises(HTTPException) as exc_info:
        auth.validate_telegram_init_data(tampered, bot_token)
    assert exc_info.value.status_code == 403


def test_validate_telegram_init_data_rejects_wrong_bot_token():
    from fastapi import HTTPException
    bot_token = "123456:FAKE-BOT-TOKEN-FOR-TESTS"
    user_json = '{"id": 555, "first_name": "Test"}'
    init_data = _build_valid_init_data(bot_token, user_json)
    with pytest.raises(HTTPException):
        auth.validate_telegram_init_data(init_data, "different-bot-token")


# ---------- password hashing ----------
def test_hash_pw_and_check_pw_roundtrip():
    hashed = core.hash_pw("correct horse battery staple")
    assert core.check_pw("correct horse battery staple", hashed) is True
    assert core.check_pw("wrong password", hashed) is False


def test_check_pw_handles_malformed_hash_gracefully():
    assert core.check_pw("anything", "not-a-bcrypt-hash") is False


# ---------- _build_me_payload() — embedded in login/register/telegram-auth
# responses so the client can skip the follow-up /auth/me round-trip ----------
def test_build_me_payload_matches_auth_me_shape():
    payload = auth_r._build_me_payload(FULL_USER)
    # Same public fields as user_public(include_private=True)...
    for field in PRIVATE_FIELDS:
        assert field in payload
    # ...plus the /auth/me-specific extras.
    for extra in ["onboarded", "is_admin", "message_filters", "language"]:
        assert extra in payload


def test_build_me_payload_defaults_missing_fields_safely():
    minimal_user = {"id": "u2", "name": "Minimal"}
    payload = auth_r._build_me_payload(minimal_user)
    assert payload["id"] == "u2"
    assert payload["onboarded"] is False
    assert payload["is_admin"] is False
    assert payload["language"] == "uz"


# ---------- can_initiate_chat() — the chat monetization gate ----------
class _FakeCollection:
    def __init__(self, count_result=0, find_one_result=None):
        self._count_result = count_result
        self._find_one_result = find_one_result

    async def count_documents(self, *_a, **_kw):
        return self._count_result

    async def find_one(self, *_a, **_kw):
        return self._find_one_result


def _patch_db(monkeypatch, messages_count=0, unlock=None, saved_find_one_results=None):
    fake_db = type("FakeDb", (), {})()
    fake_db.messages = _FakeCollection(count_result=messages_count)
    fake_db.chat_unlocks = _FakeCollection(find_one_result=unlock)
    saved_results = iter(saved_find_one_results or [None, None])
    fake_saved = type("FakeSaved", (), {})()
    fake_saved.find_one = lambda *_a, **_kw: _next_result(saved_results)
    fake_db.saved = fake_saved
    monkeypatch.setattr(chat_r, "db", fake_db)


async def _next_result(it):
    return next(it)


def test_can_initiate_chat_paid_plan_always_allowed(monkeypatch):
    _patch_db(monkeypatch)
    sender = {"id": "u1", "plan": "premium"}
    assert asyncio.run(chat_r.can_initiate_chat(sender, "u2")) is True


def test_can_initiate_chat_free_plan_blocked_by_default(monkeypatch):
    _patch_db(monkeypatch, messages_count=0, unlock=None, saved_find_one_results=[None, None])
    sender = {"id": "u1", "plan": "free"}
    assert asyncio.run(chat_r.can_initiate_chat(sender, "u2")) is False


def test_can_initiate_chat_free_plan_allowed_if_target_messaged_first(monkeypatch):
    _patch_db(monkeypatch, messages_count=1)
    sender = {"id": "u1", "plan": "free"}
    assert asyncio.run(chat_r.can_initiate_chat(sender, "u2")) is True


def test_can_initiate_chat_free_plan_allowed_with_paid_unlock(monkeypatch):
    _patch_db(monkeypatch, messages_count=0, unlock={"user_id": "u1", "target_id": "u2"})
    sender = {"id": "u1", "plan": "free"}
    assert asyncio.run(chat_r.can_initiate_chat(sender, "u2")) is True


def test_can_initiate_chat_free_plan_allowed_on_mutual_match(monkeypatch):
    _patch_db(monkeypatch, messages_count=0, unlock=None, saved_find_one_results=[{"owner_id": "u1"}, {"owner_id": "u2"}])
    sender = {"id": "u1", "plan": "free"}
    assert asyncio.run(chat_r.can_initiate_chat(sender, "u2")) is True


# ---------- free_weekly_left() — the freemium initiation allowance ----------
def test_free_weekly_left_fresh_free_user(monkeypatch):
    monkeypatch.setattr(chat_r, "FREE_WEEKLY_INITIATIONS", 1)
    # no free_init_week set -> full allowance
    assert chat_r.free_weekly_left({"plan": "free"}) == 1


def test_free_weekly_left_spent_this_week(monkeypatch):
    monkeypatch.setattr(chat_r, "FREE_WEEKLY_INITIATIONS", 1)
    user = {"plan": "free", "free_init_week": chat_r._week_id(), "free_init_used": 1}
    assert chat_r.free_weekly_left(user) == 0


def test_free_weekly_left_resets_next_week(monkeypatch):
    monkeypatch.setattr(chat_r, "FREE_WEEKLY_INITIATIONS", 1)
    # a stale week id means the counter is treated as reset
    user = {"plan": "free", "free_init_week": "2000-W01", "free_init_used": 5}
    assert chat_r.free_weekly_left(user) == 1


def test_free_weekly_left_zero_for_paid_and_when_disabled(monkeypatch):
    monkeypatch.setattr(chat_r, "FREE_WEEKLY_INITIATIONS", 1)
    assert chat_r.free_weekly_left({"plan": "premium"}) == 0
    monkeypatch.setattr(chat_r, "FREE_WEEKLY_INITIATIONS", 0)
    assert chat_r.free_weekly_left({"plan": "free"}) == 0


# ---------- rate limiter: X-Forwarded-For spoofing + memory leak (audit fix) ----------
class _FakeClient:
    host = "10.0.0.1"  # the actual TCP peer - always our own edge proxy


class _FakeRequest:
    def __init__(self, headers: dict):
        self.client = _FakeClient()
        self.headers = headers


def test_client_ip_uses_rightmost_xff_entry_not_leftmost():
    """The leftmost X-Forwarded-For entry is whatever the caller claims and
    can be forged fresh on every request; only the rightmost hop (appended
    by our own trusted edge proxy) can't be spoofed by the client. Trusting
    the leftmost entry let anyone bypass rate limiting for free."""
    spoofed = _FakeRequest({"x-forwarded-for": "1.2.3.4, 10.0.0.1"})
    assert core._client_ip(spoofed) == "10.0.0.1"


def test_client_ip_falls_back_to_tcp_peer_without_header():
    req = _FakeRequest({})
    assert core._client_ip(req) == "10.0.0.1"


def test_rate_limiter_blocks_after_max_attempts_from_same_key():
    limiter = core.RateLimiter(max_attempts=3, window_sec=60)
    for _ in range(3):
        limiter.check("k")
    with pytest.raises(Exception):
        limiter.check("k")


def test_rate_limiter_spoofed_xff_no_longer_bypasses_limit():
    """Regression for the fix above: rotating a fake X-Forwarded-For per
    request used to mint a fresh rate-limit bucket every time."""
    limiter = core.RateLimiter(max_attempts=2, window_sec=60)
    for i in range(2):
        req = _FakeRequest({"x-forwarded-for": f"{i}.{i}.{i}.{i}, 10.0.0.1"})
        limiter.check(f"auth:{core._client_ip(req)}")
    req = _FakeRequest({"x-forwarded-for": "9.9.9.9, 10.0.0.1"})
    with pytest.raises(Exception):
        limiter.check(f"auth:{core._client_ip(req)}")


def test_rate_limiter_gc_drops_only_stale_buckets():
    limiter = core.RateLimiter(max_attempts=5, window_sec=1)
    limiter.check("stale")
    limiter.check("fresh")
    time.sleep(1.1)
    limiter.check("fresh")  # keeps "fresh" alive past the window
    limiter.gc()
    assert "stale" not in limiter.hits
    assert "fresh" in limiter.hits


# ---------- telegram webhook: referral bonus must not pay on a bare /start ----------
class _FakeUsersCollection:
    def __init__(self):
        self.inc_calls = []

    async def find_one(self, query, *_a, **_kw):
        if query.get("telegram_id") == "999":
            return None  # not yet a real account
        if query.get("referral_id") == "ABC123":
            return {"id": "owner-1", "telegram_id": "owner-tg"}
        return None

    async def update_one(self, query, update):
        if "$inc" in update:
            self.inc_calls.append((query, update["$inc"]))
        return type("Res", (), {"modified_count": 1})()

    async def update_many(self, query, update):
        # /start clears the "bot blocked" flag; nothing to track here.
        return type("Res", (), {"modified_count": 0})()


class _FakePendingRefs:
    def __init__(self):
        self.upserts = []

    async def update_one(self, query, update, upsert=False):
        self.upserts.append((query, update))
        return type("Res", (), {"modified_count": 1})()


class _FakeWebhookRequest:
    def __init__(self, body: dict, secret: str = ""):
        self._body = body
        self.headers = {"X-Telegram-Bot-Api-Secret-Token": secret} if secret else {}

    async def json(self):
        return self._body


class _FakeTelegramUpdates:
    """Minimal update_id-dedup collection: first insert of a given
    update_id succeeds, a second raises DuplicateKeyError like a real
    unique-indexed Mongo collection would."""
    def __init__(self):
        self.seen = set()

    async def insert_one(self, doc):
        if doc["update_id"] in self.seen:
            from pymongo.errors import DuplicateKeyError
            raise DuplicateKeyError("E11000 duplicate key")
        self.seen.add(doc["update_id"])


def test_telegram_start_with_referral_does_not_credit_balance(monkeypatch):
    """A bare bot '/start CODE' message requires no real account and no
    verified Telegram WebApp session - scripting throwaway accounts to send
    it used to farm free non-withdrawable balance. Attribution should still
    be recorded (for the real reward paid at actual signup), but no balance
    may move here."""
    from routers import telegram_r

    fake_users = _FakeUsersCollection()
    fake_pending = _FakePendingRefs()
    fake_db = type("FakeDb", (), {})()
    fake_db.users = fake_users
    fake_db.pending_refs = fake_pending
    fake_db.bot_starts = _FakePendingRefs()  # /start funnel tracking upsert
    fake_db.telegram_updates = _FakeTelegramUpdates()  # update_id dedup
    monkeypatch.setattr(telegram_r, "db", fake_db)
    monkeypatch.setattr(telegram_r, "TELEGRAM_WEBHOOK_SECRET", "test-secret")

    async def _noop_send(*_a, **_kw):
        return None
    monkeypatch.setattr(telegram_r, "send_telegram_message", _noop_send)

    body = {"update_id": 1, "message": {"text": "/start ABC123", "chat": {"id": 999, "type": "private"}, "from": {"id": 999}}}
    req = _FakeWebhookRequest(body, secret="test-secret")
    asyncio.run(telegram_r.telegram_webhook(req))

    assert fake_users.inc_calls == [], "balance/ref_count must not be credited on a bare /start"
    assert len(fake_pending.upserts) == 1, "attribution should still be recorded for later real-signup payout"


# ---------- /auth/telegram: real signup must not pay an undocumented instant
# balance bonus either (the only referral economy is the referral_earnings
# pipeline shown on the Referral page - tier-capped subscription share +
# the 100 so'm signup_free bonus, both in auth_r.py/payments_r.py) ----------
class _FakeAuthUsersCollection:
    def __init__(self, ref_owner):
        self._ref_owner = ref_owner
        self.inserted = []
        self.inc_calls = []
        self.set_calls = []

    async def find_one(self, query, *_a, **_kw):
        if "telegram_id" in query:
            return None  # brand new account
        if query.get("referral_id") == self._ref_owner["referral_id"]:
            return dict(self._ref_owner)
        if "ip_address" in query:
            return None
        return None

    async def count_documents(self, *_a, **_kw):
        return 0

    async def insert_one(self, doc):
        self.inserted.append(doc)

    async def update_one(self, query, update):
        if "$inc" in update:
            self.inc_calls.append((query, update["$inc"]))
        if "$set" in update:
            self.set_calls.append((query, update["$set"]))
        return type("Res", (), {"modified_count": 1})()


class _FakeAuthPendingRefs:
    def __init__(self, ref_code):
        self._ref_code = ref_code

    async def find_one(self, query, *_a, **_kw):
        return {"telegram_id": query.get("telegram_id"), "ref_code": self._ref_code}

    async def delete_one(self, *_a, **_kw):
        return None


class _FakeAuthRequest:
    def __init__(self):
        self.client = _FakeClient()
        self.headers = {}


def test_auth_telegram_real_signup_does_not_pay_instant_balance_bonus(monkeypatch):
    """A separate, undocumented +1000 so'm instant balance bonus used to fire
    here too (on top of the bare-/start version already closed above). It
    was never shown anywhere in the UI/i18n and duplicated the real,
    tier-capped referral_earnings system - removed outright rather than kept
    as an invisible perk."""
    from routers import auth_r

    ref_owner = {"id": "owner-1", "referral_id": "OWNER123", "telegram_id": "owner-tg"}
    fake_users = _FakeAuthUsersCollection(ref_owner)
    fake_pending = _FakeAuthPendingRefs("OWNER123")
    fake_db = type("FakeDb", (), {})()
    fake_db.users = fake_users
    fake_db.pending_refs = fake_pending
    fake_db.banned_identities = _FakeCollection()      # nobody is banned
    monkeypatch.setattr(auth_r, "db", fake_db)
    monkeypatch.setattr(auth_r, "TELEGRAM_BOT_TOKEN", "123456:FAKE-BOT-TOKEN-FOR-TESTS")

    from models import TelegramAuthRequest
    user_json = '{"id": 777, "first_name": "New"}'
    init_data = _build_valid_init_data("123456:FAKE-BOT-TOKEN-FOR-TESTS", user_json)
    req = TelegramAuthRequest(init_data=init_data)

    asyncio.run(auth_r.auth_telegram(req, _FakeAuthRequest()))

    assert fake_users.inc_calls == [], "no balance/ref_count $inc should happen on real signup either"
    referred_by_writes = [s for q, s in fake_users.set_calls if "referred_by" in s]
    assert referred_by_writes == [{"referred_by": "OWNER123"}], "attribution should still be recorded"


# ---------- Sofsavdo integration: click-token attribution must stay entirely
# separate from the Fidem-internal referral system above (they share one
# Telegram deep-link start param but are mutually exclusive per link) ----------
def test_telegram_start_with_sofsavdo_token_records_pending_without_touching_ref_code(monkeypatch):
    """A '/start sf_...' message must be staged into pending_refs under
    sofsavdo_click_token, and must NOT be treated as (or looked up against)
    a Fidem referral_id/username - it can never match one anyway, since real
    referral codes are assigned without the sf_ prefix."""
    from routers import telegram_r

    fake_users = _FakeUsersCollection()
    fake_pending = _FakePendingRefs()
    fake_db = type("FakeDb", (), {})()
    fake_db.users = fake_users
    fake_db.pending_refs = fake_pending
    fake_db.bot_starts = _FakePendingRefs()
    fake_db.telegram_updates = _FakeTelegramUpdates()
    monkeypatch.setattr(telegram_r, "db", fake_db)
    monkeypatch.setattr(telegram_r, "TELEGRAM_WEBHOOK_SECRET", "test-secret")

    async def _noop_send(*_a, **_kw):
        return None
    monkeypatch.setattr(telegram_r, "send_telegram_message", _noop_send)

    body = {"update_id": 2, "message": {"text": "/start sf_flow123_9999999999_abcdef0123456789", "chat": {"id": 999, "type": "private"}, "from": {"id": 999}}}
    req = _FakeWebhookRequest(body, secret="test-secret")
    asyncio.run(telegram_r.telegram_webhook(req))

    assert fake_users.inc_calls == []
    sofsavdo_upserts = [u for q, u in fake_pending.upserts if "sofsavdo_click_token" in u.get("$set", {})]
    assert len(sofsavdo_upserts) == 1
    assert sofsavdo_upserts[0]["$set"]["sofsavdo_click_token"] == "sf_flow123_9999999999_abcdef0123456789"


class _FakeSofsavdoPendingRefs:
    """A pending_refs doc carrying only a sofsavdo_click_token - never a
    ref_code, since _handle_start's two attribution paths are mutually
    exclusive per start param."""

    async def find_one(self, query, *_a, **_kw):
        return {"telegram_id": query.get("telegram_id"), "sofsavdo_click_token": "sf_flow123_9999999999_abcdef0123456789"}

    async def delete_one(self, *_a, **_kw):
        return None


def test_auth_telegram_copies_sofsavdo_click_token_from_pending_without_setting_referred_by(monkeypatch):
    from routers import auth_r

    fake_users = _FakeAuthUsersCollection({"id": "owner-1", "referral_id": "OWNER123", "telegram_id": "owner-tg"})
    fake_db = type("FakeDb", (), {})()
    fake_db.users = fake_users
    fake_db.pending_refs = _FakeSofsavdoPendingRefs()
    fake_db.banned_identities = _FakeCollection()      # nobody is banned
    monkeypatch.setattr(auth_r, "db", fake_db)
    monkeypatch.setattr(auth_r, "TELEGRAM_BOT_TOKEN", "123456:FAKE-BOT-TOKEN-FOR-TESTS")

    from models import TelegramAuthRequest
    user_json = '{"id": 778, "first_name": "New"}'
    init_data = _build_valid_init_data("123456:FAKE-BOT-TOKEN-FOR-TESTS", user_json)
    req = TelegramAuthRequest(init_data=init_data)

    asyncio.run(auth_r.auth_telegram(req, _FakeAuthRequest()))

    click_token_writes = [s for q, s in fake_users.set_calls if "sofsavdo_click_token" in s]
    assert click_token_writes == [{"sofsavdo_click_token": "sf_flow123_9999999999_abcdef0123456789"}]
    referred_by_writes = [s for q, s in fake_users.set_calls if "referred_by" in s]
    assert referred_by_writes == [], "a sofsavdo-only pending doc must never be read as a Fidem ref_code"


# ---------- Telegram push delivery: silent-failure fixes ----------
def test_send_telegram_message_payload_has_no_parse_mode(monkeypatch):
    """parse_mode='HTML' used to be sent unconditionally even though no
    caller ever puts HTML tags in notification text. Any stray '<', '>' or
    '&' in admin-typed content (e.g. an announcement) made Telegram reject
    the whole message as unparsable HTML - a real, plausible failure mode
    for free-form admin text, and one that was invisible (see below)."""
    captured = {}

    async def fake_post(url, json=None):
        captured["payload"] = json
        return type("R", (), {"status_code": 200, "text": "ok"})()

    class FakeClient:
        post = staticmethod(fake_post)

    monkeypatch.setattr(services, "_http_client", FakeClient())
    monkeypatch.setattr(services, "TELEGRAM_BOT_TOKEN", "123:fake")
    monkeypatch.setattr(services, "_TG_API", "https://api.telegram.org/bot123:fake")

    asyncio.run(services.send_telegram_message(123, "hi <there> & more"))
    assert "parse_mode" not in captured["payload"], captured["payload"]


def test_send_telegram_message_logs_non_200_instead_of_swallowing(monkeypatch, caplog):
    """A non-exception failure (bad chat_id, user blocked the bot, Telegram
    400/403...) used to return False with zero logging - completely
    invisible to anyone debugging 'the bot never sent it'."""
    async def fake_post(url, json=None):
        return type("R", (), {"status_code": 400, "text": "Bad Request: can't parse entities"})()

    class FakeClient:
        post = staticmethod(fake_post)

    monkeypatch.setattr(services, "_http_client", FakeClient())
    monkeypatch.setattr(services, "TELEGRAM_BOT_TOKEN", "123:fake")
    monkeypatch.setattr(services, "_TG_API", "https://api.telegram.org/bot123:fake")

    with caplog.at_level("WARNING"):
        ok = asyncio.run(services.send_telegram_message(123, "hi"))
    assert ok is False
    assert any("400" in r.message for r in caplog.records)


def _status_for(monkeypatch, status_code, text):
    async def fake_post(url, json=None):
        return type("R", (), {"status_code": status_code, "text": text})()

    class FakeClient:
        post = staticmethod(fake_post)

    monkeypatch.setattr(services, "_http_client", FakeClient())
    monkeypatch.setattr(services, "TELEGRAM_BOT_TOKEN", "123:fake")
    monkeypatch.setattr(services, "_TG_API", "https://api.telegram.org/bot123:fake")
    return asyncio.run(services.send_telegram_message_status(123, "hi"))


def test_telegram_blocked_user_is_reported_unreachable(monkeypatch):
    """A user who blocked the bot (403) or whose chat is gone must come back
    as permanently unreachable so notify_telegram can stop retrying them;
    rate limits / server errors stay a plain transient failure."""
    assert _status_for(monkeypatch, 200, "{}") == "sent"
    assert _status_for(monkeypatch, 403, "Forbidden: bot was blocked by the user") == "unreachable"
    assert _status_for(monkeypatch, 403, "Forbidden: user is deactivated") == "unreachable"
    assert _status_for(monkeypatch, 400, "Bad Request: chat not found") == "unreachable"
    assert _status_for(monkeypatch, 400, "Bad Request: can't parse entities") == "failed"
    assert _status_for(monkeypatch, 429, "Too Many Requests") == "failed"
    assert _status_for(monkeypatch, 502, "Bad Gateway") == "failed"


def test_push_notif_forwards_real_kind_to_notify_telegram(monkeypatch):
    """notify_telegram's 20-minute Telegram-delivery cooldown is keyed per
    kind (last_notif_{kind}). push_notif used to call notify_telegram(uid,
    text, link) without kind, so every call fell back to notify_telegram's
    own 'general' default - every notification kind shared ONE Telegram
    cooldown bucket, so a Telegram send of any kind silently blocked every
    OTHER kind's Telegram delivery for the next 20 minutes, while the
    in-app notification (a separate, unaffected insert) kept working fine."""
    received_kinds = []

    async def fake_notify_telegram(uid, text, link=None, kind="general"):
        received_kinds.append(kind)

    class FakeNotifications:
        async def count_documents(self, *_a, **_kw):
            return 0
        async def insert_one(self, _doc):
            return None

    fake_db = type("FakeDb", (), {})()
    fake_db.notifications = FakeNotifications()

    monkeypatch.setattr(core, "notify_telegram", fake_notify_telegram)
    monkeypatch.setattr(core, "db", fake_db)

    async def _run():
        # push_notif fires notify_telegram via asyncio.create_task (fire and
        # forget) - it must be awaited within the SAME running loop, or the
        # loop closes before the scheduled task ever executes.
        await core.push_notif("u1", "referral", "test")
        await asyncio.sleep(0.05)

    asyncio.run(_run())
    assert received_kinds == ["referral"], received_kinds


# ---------- rate limits under carrier NAT (many people, one public IP) ----------
from fastapi import HTTPException  # noqa: E402
def _req_from(ip: str):
    class R:
        client = type("C", (), {"host": ip})()
        headers = {}
    return R()


def test_shared_ip_does_not_block_other_accounts():
    """Uzbek mobile carriers share one public IP between many subscribers:
    one person hitting their limit must not lock out everybody else."""
    core.verification_limiter.hits.clear()
    core.payment_limiter.hits.clear()
    req = _req_from("203.0.113.9")
    for _ in range(5):
        core.rate_limit_verification(req, "user-a")
    with pytest.raises(HTTPException):
        core.rate_limit_verification(req, "user-a")
    for i in range(20):
        core.rate_limit_verification(req, f"user-{i + 1}")
        core.rate_limit_payment(req, f"user-{i + 1}")


def test_login_limit_is_per_account_with_an_ip_flood_guard():
    core.auth_limiter.hits.clear()
    core.auth_ip_limiter.hits.clear()
    req = _req_from("203.0.113.10")
    for _ in range(10):
        core.rate_limit_auth(req, "a@x.uz")
    with pytest.raises(HTTPException):
        core.rate_limit_auth(req, "a@x.uz")
    for i in range(50):
        core.rate_limit_auth(req, f"u{i}@x.uz")


# ---------- bots only serve a person's own one-to-one chat ----------
def _msg(text, chat_id=111, chat_type="private", from_id=111, **extra):
    return {"text": text, "chat": {"id": chat_id, "type": chat_type}, "from": {"id": from_id, **extra}}


def test_private_chat_message_screen():
    from routers.telegram_r import private_chat_message as ok

    assert ok(_msg("/stats"))
    assert not ok(_msg("/stats", chat_id=-100123, chat_type="supergroup"))   # group: stats would leak to the room
    assert not ok(_msg("/start", chat_id=-100123, chat_type="group"))        # group: nudges would target the group
    assert not ok(_msg("/start", chat_id=222))                               # private-typed but not the sender's chat
    assert not ok(_msg("/start", is_bot=True))                               # bot-to-bot loop
    assert not ok({"text": "x", "chat": {"id": 5, "type": "channel"}})       # channel post, no `from`
    assert not ok({"text": "/stats"})                                        # unreadable: fail closed


@pytest.mark.parametrize("bot", ["user", "admin"])
def test_stats_in_a_group_sends_nothing(monkeypatch, bot):
    import admin_bot
    from routers import telegram_r, admin_telegram_r

    mod = telegram_r if bot == "user" else admin_telegram_r
    sent = []

    async def _is_admin(_id):
        return True

    async def _stats():
        return "REVENUE"

    async def _send(chat_id, text, **_kw):
        sent.append((chat_id, text))

    monkeypatch.setattr(admin_bot, "is_admin_tg", _is_admin)
    monkeypatch.setattr(admin_bot, "build_stats_text", _stats)
    monkeypatch.setattr(mod, "send_telegram_message" if bot == "user" else "send_admin_bot_message", _send)

    asyncio.run(mod._dispatch({"message": _msg("/stats", chat_id=-100123, chat_type="supergroup")}))
    assert sent == []                                   # admin typed it in a group: nothing goes to the room
    asyncio.run(mod._dispatch({"message": _msg("/stats")}))
    assert sent == [(111, "REVENUE")]                   # same command in the admin's own chat still works


def test_tg_call_log_never_contains_bot_token(monkeypatch, caplog):
    token = "123456:SECRET-TOKEN-VALUE"

    class _Boom:
        async def post(self, url, **_kw):
            raise RuntimeError(f"boom while calling {url}")

    monkeypatch.setattr(services, "_client", lambda: _Boom())
    with caplog.at_level("ERROR"):
        assert asyncio.run(services._tg_call_as(token, "sendMessage", json={})) is None
    assert "SECRET-TOKEN-VALUE" not in caplog.text
