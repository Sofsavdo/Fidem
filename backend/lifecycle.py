"""Lifecycle loop: plan-expiry reminders/downgrades, daily-picks pushes and
weekly stat digests.

One background pass every 6 hours (same pattern as winback.py) instead of
three separate loops - a single batched sweep keeps DB load predictable.
All sends go through push_notif with marketing=True where appropriate, so
user notification preferences and the 24h marketing cap are respected.
Texts are Uzbek, matching every other server-initiated notification.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from core import PAID_PLANS, PRICE_CHAT_UNLOCK, db, get_webapp_url, iso, now_utc, parse_dt, push_notif, mark_telegram_unreachable
from services import send_telegram_message_status

# Between-send pause in the bulk notification loops below. push_notif fires
# its Telegram delivery as a fire-and-forget task, so a tight loop over
# hundreds of users schedules that many concurrent Telegram API calls almost
# at once - comfortably over Telegram's ~30 msg/sec global limit. This caps
# the rate at which new sends get scheduled instead.
SEND_PACING_SECONDS = 0.05

log = logging.getLogger("fidem.lifecycle")

CHECK_INTERVAL_SECONDS = 6 * 60 * 60
BATCH = 500

PLAN_LABEL = {"standard": "Standard", "premium": "Premium", "vip": "VIP"}


async def _plan_reminders() -> None:
    """3 days before plan_until: one reminder per paid period."""
    now = now_utc()
    soon = iso(now + timedelta(days=3))
    now_iso = iso(now)
    rows = await db.users.find(
        {"plan": {"$in": list(PAID_PLANS)}, "plan_until": {"$gt": now_iso, "$lte": soon}},
        {"_id": 0, "id": 1, "plan": 1, "plan_until": 1, "plan_reminder_for": 1},
    ).to_list(BATCH)
    for u in rows:
        # plan_reminder_for pins the reminder to THIS billing period - a
        # renewal writes a new plan_until, which re-arms the reminder.
        if u.get("plan_reminder_for") == u.get("plan_until"):
            continue
        try:
            days_left = max(1, (parse_dt(u["plan_until"]) - now).days)
        except Exception:
            days_left = 3
        await push_notif(
            u["id"], "premium",
            f"⏳ {PLAN_LABEL.get(u['plan'], u['plan'])} tarifingizga {days_left} kun qoldi.\n\n"
            "Imkoniyatlar uzilmasligi uchun tarifni hoziroq yangilang.",
            link="/premium?tab=plans",
            marketing=True,
        )
        await db.users.update_one({"id": u["id"]}, {"$set": {"plan_reminder_for": u["plan_until"]}})
        await asyncio.sleep(SEND_PACING_SECONDS)


async def _plan_expiry() -> None:
    """Downgrade expired plans proactively and TELL the user (get_user's lazy
    downgrade stays as a fallback, but it is silent). Users with no
    plan_until (bought before expiry existed) are never touched."""
    now_iso = iso(now_utc())
    rows = await db.users.find(
        {"plan": {"$in": list(PAID_PLANS)}, "plan_until": {"$lt": now_iso}},
        {"_id": 0, "id": 1, "plan": 1, "plan_until": 1},
    ).to_list(BATCH)
    for u in rows:
        if not u.get("plan_until"):
            continue
        res = await db.users.update_one(
            {"id": u["id"], "plan_until": u["plan_until"]},
            {"$set": {"plan": "free", "plan_expired_at": now_iso}},
        )
        if res.modified_count == 1:
            await push_notif(
                u["id"], "premium",
                f"💔 {PLAN_LABEL.get(u['plan'], u['plan'])} tarifingiz muddati tugadi.\n\n"
                "Imkoniyatlarni qaytarish uchun tarifni yangilang.",
                link="/premium?tab=plans",
            )
            await asyncio.sleep(SEND_PACING_SECONDS)


async def _daily_picks_push() -> None:
    """Once per calendar day, tell recently-active users their picks are
    ready. Import here (not at module top) to avoid a circular import."""
    from routers.picks_r import compute_daily_picks

    # Daytime in Uzbekistan only (UTC+5): a "today's picks" message at 3 am
    # is noise; the next pass in the window sends it.
    local_hour = (now_utc() + timedelta(hours=5)).hour
    if not 8 <= local_hour < 21:
        return
    today = (now_utc() + timedelta(hours=5)).date().isoformat()
    week_ago = iso(now_utc() - timedelta(days=7))
    rows = await db.users.find(
        {
            "onboarded": True,
            "blocked": {"$ne": True},
            "last_active": {"$gte": week_ago},
            "daily_picks_notified_on": {"$ne": today},
        },
        {"_id": 0},
    ).limit(BATCH).to_list(BATCH)
    for u in rows:
        # Mark first: even a failed/empty pass shouldn't retry until tomorrow.
        await db.users.update_one({"id": u["id"]}, {"$set": {"daily_picks_notified_on": today}})
        try:
            picks = await compute_daily_picks(u)
        except Exception:
            continue
        if not picks:
            continue
        first = picks[0]
        others = max(0, len(picks) - 1)
        # Same wording every day reads as spam: rotate the copy by calendar day.
        variants = [
            f"✨ Bugungi tanlov tayyor: {first.get('name', '')} va yana {others} nafar sizga mos nomzod.\n\n"
            "Birinchi bo'lib yozing — imkoniyatni boy bermang!",
            f"💫 Bugun sizga {len(picks)} ta yangi nomzod tanladik — {first.get('name', '')} {first.get('match_score', '')}% mos.\n\n"
            "Ko'rib chiqing, yoqqanini belgilang.",
            f"👀 Yangi tanlov: {first.get('name', '')} {first.get('region', '')}dan{' va yana ' + str(others) + ' kishi' if others else ''}.\n\n"
            "Profillarni ochib ko'ring.",
        ]
        await push_notif(
            u["id"], "match",
            variants[int(today.replace("-", "")) % len(variants)],
            link="/",
            marketing=True,
        )
        await asyncio.sleep(SEND_PACING_SECONDS)


REPLY_REMIND_AFTER_H = 20   # not before: people answer within the day
REPLY_REMIND_UNTIL_H = 72   # not after: a 3-day-old "reply" nudge is just noise


async def _reply_reminders() -> None:
    """Nudge people whose newest incoming message has waited 20-72 hours for an
    answer - the cheapest retention lever there is (someone already wrote to
    them). One reminder per waiting message, at most one per person per pass,
    sent as a marketing push so notification preferences and the daily cap
    apply. REPLY_REMINDERS=0 switches it off."""
    import os

    if os.environ.get("REPLY_REMINDERS", "1") == "0":
        return
    now = now_utc()
    lo, hi = iso(now - timedelta(hours=REPLY_REMIND_UNTIL_H)), iso(now - timedelta(hours=REPLY_REMIND_AFTER_H))
    pipeline = [
        {"$match": {"created_at": {"$gte": lo}, "kind": {"$nin": ["system", "gift"]}}},
        {"$sort": {"created_at": 1}},
        {"$group": {"_id": "$chat_id", "last": {"$last": "$$ROOT"}}},
        {"$match": {"last.created_at": {"$lte": hi}}},
        {"$limit": BATCH},
    ]
    rows = await db.messages.aggregate(pipeline).to_list(BATCH)
    reminded = set()
    for row in rows:
        m = row["last"]
        to_id, from_id = m.get("to_user_id"), m.get("from_user_id")
        if not to_id or not from_id or m.get("reply_reminded") or to_id in reminded:
            continue
        # Mark first: a failed send must not retry on every pass.
        await db.messages.update_one({"id": m.get("id")}, {"$set": {"reply_reminded": True}})
        target = await db.users.find_one({"id": to_id, "onboarded": True, "blocked": {"$ne": True}}, {"_id": 0, "id": 1})
        sender = await db.users.find_one({"id": from_id}, {"_id": 0, "name": 1})
        if not target or not sender:
            continue
        reminded.add(to_id)
        await push_notif(
            to_id, "message",
            f"💬 {sender.get('name', '')} sizga yozgan edi va javob kutmoqda.\n\nSuhbatni davom ettiring — javob berish bepul.",
            link=f"/chat/{from_id}",
            marketing=True,
        )
        await asyncio.sleep(SEND_PACING_SECONDS)


async def _weekly_digest() -> None:
    """Weekly 'X viewed / Y saved you' stat - only when there IS something to
    brag about; silence otherwise."""
    now = now_utc()
    week_ago = iso(now - timedelta(days=7))
    month_ago = iso(now - timedelta(days=30))
    rows = await db.users.find(
        {
            "onboarded": True,
            "blocked": {"$ne": True},
            "last_active": {"$gte": month_ago},
            "$or": [
                {"last_weekly_digest_at": {"$exists": False}},
                {"last_weekly_digest_at": {"$lt": week_ago}},
            ],
        },
        {"_id": 0, "id": 1},
    ).limit(BATCH).to_list(BATCH)
    for u in rows:
        await db.users.update_one({"id": u["id"]}, {"$set": {"last_weekly_digest_at": iso(now)}})
        views = await db.profile_views.count_documents({"target_id": u["id"], "at": {"$gte": week_ago}})
        saves = await db.saved.count_documents({"target_id": u["id"], "at": {"$gte": week_ago}})
        if views + saves == 0:
            continue
        await push_notif(
            u["id"], "view",
            f"📊 Bu hafta profilingizni {views} kishi ko'rdi, {saves} kishi saqladi.\n\n"
            "Kim ekanini bilish uchun FIDEM'ni oching.",
            link="/saved?tab=viewers",
            marketing=True,
        )
        await asyncio.sleep(SEND_PACING_SECONDS)


def _webapp_keyboard(button_text: str) -> dict:
    return {"inline_keyboard": [[{"text": button_text, "web_app": {"url": get_webapp_url()}}]]}


# Bot /start but Mini App never opened: up to 3 nudges, then silence forever.
# Hours are measured from the FIRST /start.
BOT_NUDGES = [
    (3, "👋 FIDEM'da sizni kutishyapti!\n\n"
        "Anketa yaratish atigi 2 daqiqa — mos nomzodlarni bepul ko'rasiz.\n\n"
        "👇 Bir bosishda oching"),
    (24, "💛 Bugun FIDEM'ga yangi a'zolar qo'shildi.\n\n"
         "Sizga mos insonlar allaqachon qidiryapti. Anketa ochish — bepul."),
    (72, "⏳ Oxirgi eslatma: FIDEM'dagi imkoniyatingiz kutmoqda.\n\n"
         "2 daqiqada anketani to'ldiring — balki taqdiringiz shu yerdadir 💖"),
]

# Account created but the profile was never finished: 2 nudges.
PROFILE_NUDGES = [
    (24, "✍️ Anketangiz chala qoldi.\n\n"
         "Tugatmaguningizcha nomzodlar sizni ko'ra olmaydi. Tugatish — 2 daqiqa!"),
    (72, "💔 Anketangiz hali ham chala.\n\n"
         "A'zolar har kuni juftini topmoqda — siz esa ro'yxatda ko'rinmayapsiz. Hoziroq tugating!"),
]


async def _onboarding_nudges() -> None:
    """Re-engage the two funnel drop-offs: (a) pressed /start in the bot but
    never opened the Mini App, (b) opened it and created an account but left
    the profile unfinished. Each nudge fires once (stage counter), the chain
    is short and then goes silent — no infinite spam."""
    now = now_utc()

    # (a) bot /start, no account yet
    rows = await db.bot_starts.find(
        {"nudge_stage": {"$lt": len(BOT_NUDGES)}, "unreachable": {"$ne": True}},
        {"_id": 0, "telegram_id": 1, "chat_id": 1, "first_start_at": 1, "nudge_stage": 1},
    ).limit(BATCH).to_list(BATCH)
    for s in rows:
        # Opened the app since? Move them off this track for good.
        if await db.users.find_one({"telegram_id": s["telegram_id"]}, {"_id": 1}):
            await db.bot_starts.update_one(
                {"telegram_id": s["telegram_id"]}, {"$set": {"nudge_stage": 99}}
            )
            continue
        stage = s.get("nudge_stage", 0)
        hours_due, text = BOT_NUDGES[stage]
        try:
            started = parse_dt(s["first_start_at"])
        except Exception:
            continue
        if now - started < timedelta(hours=hours_due):
            continue
        # Bump first so a send failure (user blocked the bot etc.) never
        # turns into a retry loop on every pass.
        await db.bot_starts.update_one(
            {"telegram_id": s["telegram_id"], "nudge_stage": stage},
            {"$set": {"nudge_stage": stage + 1, "last_nudge_at": iso(now)}},
        )
        status = await send_telegram_message_status(s["chat_id"], text, reply_markup=_webapp_keyboard("💖 FIDEM'ni ochish"))
        if status == "unreachable":
            await mark_telegram_unreachable(s["chat_id"])
        await asyncio.sleep(SEND_PACING_SECONDS)

    # (b) account exists, profile unfinished
    rows = await db.users.find(
        {
            "telegram_id": {"$nin": [None, ""]},
            "onboarded": {"$ne": True},
            "blocked": {"$ne": True},
            "telegram_unreachable": {"$ne": True},
            "profile_nudge_stage": {"$not": {"$gte": len(PROFILE_NUDGES)}},
        },
        {"_id": 0, "id": 1, "telegram_id": 1, "created_at": 1, "profile_nudge_stage": 1},
    ).limit(BATCH).to_list(BATCH)
    for u in rows:
        stage = u.get("profile_nudge_stage", 0) or 0
        hours_due, text = PROFILE_NUDGES[stage]
        try:
            created = parse_dt(u["created_at"])
        except Exception:
            continue
        if now - created < timedelta(hours=hours_due):
            continue
        await db.users.update_one(
            {"id": u["id"]},
            {"$set": {"profile_nudge_stage": stage + 1, "profile_nudge_at": iso(now)}},
        )
        try:
            chat_id = int(u["telegram_id"])
        except (TypeError, ValueError):
            continue
        status = await send_telegram_message_status(chat_id, text, reply_markup=_webapp_keyboard("✍️ Anketani tugatish"))
        if status == "unreachable":
            await mark_telegram_unreachable(chat_id)
        await asyncio.sleep(SEND_PACING_SECONDS)


REFERRAL_AWARENESS_DELAY_HOURS = 72  # ~3 days after onboarding


async def _referral_awareness_nudge() -> None:
    """The one timed invite-a-friend push (invite_prompts.py has the bonus and
    the anti-spam rules). Only people who joined 3+ days ago and were active
    in the last two weeks, only in daytime in Uzbekistan (UTC+5), a batch per
    pass. Each person is looked at once."""
    import invite_prompts
    now = now_utc()
    if not 10 <= (now + timedelta(hours=5)).hour < 21:
        return
    rows = await db.users.find(
        {
            "onboarded": True,
            "blocked": {"$ne": True},
            "is_ai": {"$ne": True},
            "referral_awareness_sent_at": {"$exists": False},
            "created_at": {"$lte": iso(now - timedelta(hours=REFERRAL_AWARENESS_DELAY_HOURS))},
            "last_active": {"$gte": iso(now - timedelta(days=14))},
        },
        {"_id": 0, "id": 1},
    ).limit(BATCH).to_list(BATCH)
    for u in rows:
        # maybe_prompt never raises; the mark goes after it because the rules
        # count this very stamp as "prompted recently".
        await invite_prompts.maybe_prompt(u["id"], "lifecycle")
        await db.users.update_one({"id": u["id"]}, {"$set": {"referral_awareness_sent_at": iso(now)}})
        await asyncio.sleep(SEND_PACING_SECONDS)


BALANCE_REMIND_EVERY_DAYS = 14


async def _balance_reminder() -> None:
    """Money already paid in and still unspent is the cheapest sale there is:
    tell people with enough balance for at least one chat unlock that it is
    waiting. Daytime in Uzbekistan only, once per BALANCE_REMIND_EVERY_DAYS
    per person, through push_notif (preferences and the daily marketing cap
    apply). The stamp is written only when the push actually went out, so a
    capped person is looked at again on the next pass."""
    now = now_utc()
    if not 10 <= (now + timedelta(hours=5)).hour < 21:
        return
    cutoff = iso(now - timedelta(days=BALANCE_REMIND_EVERY_DAYS))
    rows = await db.users.find(
        {
            "onboarded": True,
            "blocked": {"$ne": True},
            "is_ai": {"$ne": True},
            "telegram_unreachable": {"$ne": True},
            "balance": {"$gte": PRICE_CHAT_UNLOCK},
            "$or": [{"balance_reminder_at": {"$exists": False}}, {"balance_reminder_at": {"$lt": cutoff}}],
        },
        {"_id": 0, "id": 1, "balance": 1},
    ).limit(BATCH).to_list(BATCH)
    for u in rows:
        amount = f"{int(u.get('balance') or 0):,}".replace(",", " ")
        sent = await push_notif(
            u["id"], "premium",
            f"💰 Hisobingizda {amount} so'm turibdi.\n\n"
            "Uni suhbat ochish yoki tarif uchun ishlating — pul sizniki, sarflash esa bir bosishda.",
            link="/premium?tab=plans",
            marketing=True,
        )
        if sent:
            await db.users.update_one({"id": u["id"]}, {"$set": {"balance_reminder_at": iso(now)}})
        await asyncio.sleep(SEND_PACING_SECONDS)


async def _admin_daily_digest() -> None:
    """Once per calendar day, push the owner stats (/stats content) to every
    admin's Telegram — signups by hour, actives, pending P2P queue, money."""
    today = now_utc().date().isoformat()
    marker = await db.settings.find_one({"id": "admin_digest"}) or {}
    if marker.get("sent_on") == today:
        return
    await db.settings.update_one(
        {"id": "admin_digest"}, {"$set": {"sent_on": today}}, upsert=True
    )
    from admin_bot import build_stats_text, get_admin_chat_ids, send_admin_alert

    admins = await get_admin_chat_ids()
    if not admins:
        return
    text = await build_stats_text()
    for chat_id in admins:
        await send_admin_alert(chat_id, text)


async def _cleanup_telegram_updates() -> None:
    """The webhook dedup table (routers/telegram_r.py) only needs to cover
    Telegram's actual retry window, which is minutes not days - drop
    anything older than a day so the collection doesn't grow forever."""
    cutoff = iso(now_utc() - timedelta(days=1))
    await db.telegram_updates.delete_many({"at": {"$lt": cutoff}})


async def _snapshot_daily_stats() -> None:
    """One row/day of the core growth numbers, so the AI insights endpoint
    (routers/admin_r.py) can say '7 kun oldin X edi, hozir Y' instead of only
    ever seeing a single point in time. Idempotent per calendar day via the
    same sent_on-marker pattern as _admin_daily_digest."""
    today = now_utc().date().isoformat()
    if await db.stats_snapshots.find_one({"date": today}, {"_id": 1}):
        return
    now = now_utc()
    today_iso = iso(now - timedelta(days=1))
    week_iso = iso(now - timedelta(days=7))
    month_iso = iso(now - timedelta(days=30))
    total, onboarded, dau, wau, mau, premium, vip = await asyncio.gather(
        db.users.count_documents({}),
        db.users.count_documents({"onboarded": True}),
        db.users.count_documents({"last_active": {"$gte": today_iso}}),
        db.users.count_documents({"last_active": {"$gte": week_iso}}),
        db.users.count_documents({"last_active": {"$gte": month_iso}}),
        db.users.count_documents({"plan": "premium"}),
        db.users.count_documents({"plan": "vip"}),
    )
    rev = await db.payments.aggregate([
        {"$match": {"status": "success", "created_at": {"$gte": iso(now.replace(hour=0, minute=0, second=0, microsecond=0))}}},
        {"$group": {"_id": None, "total": {"$sum": "$amount"}}},
    ]).to_list(1)
    await db.stats_snapshots.insert_one({
        "date": today, "total_users": total, "onboarded": onboarded,
        "dau": dau, "wau": wau, "mau": mau, "premium": premium, "vip": vip,
        "revenue_today": (rev[0]["total"] if rev else 0) or 0,
        "created_at": iso(now),
    })


async def _cleanup_feed_memory() -> None:
    """Keep the feed-variety bookkeeping (feed_rank.py / picks_r.py) bounded:
    forget views older than 60 days (people who were passed on keep their
    30-day hide), yesterday-minus counters, old picks and old exposure keys."""
    now = now_utc()
    await db.feed_seen.delete_many({
        "last_shown_at": {"$lt": iso(now - timedelta(days=60))},
        "$or": [{"passed": {"$ne": True}}, {"passed_at": {"$lt": iso(now - timedelta(days=30))}}],
    })
    local = now + timedelta(hours=5)
    await db.pick_counts.delete_many({"date": {"$lt": (local - timedelta(days=2)).date().isoformat()}})
    await db.daily_picks.delete_many({"date": {"$lt": (local - timedelta(days=45)).date().isoformat()}})
    old_day = (now - timedelta(days=8)).date().isoformat()
    await db.users.update_many({f"feed_exp.{old_day}": {"$exists": True}}, {"$unset": {f"feed_exp.{old_day}": ""}})


async def _run_pass() -> None:
    await _plan_reminders()
    await _plan_expiry()
    await _daily_picks_push()
    await _reply_reminders()
    await _weekly_digest()
    await _onboarding_nudges()
    await _referral_awareness_nudge()
    await _balance_reminder()
    await _admin_daily_digest()
    await _cleanup_telegram_updates()
    await _cleanup_feed_memory()
    await _snapshot_daily_stats()


async def lifecycle_loop() -> None:
    await asyncio.sleep(120)  # let startup settle
    while True:
        try:
            await _run_pass()
        except Exception:
            log.warning("lifecycle pass failed", exc_info=True)
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
