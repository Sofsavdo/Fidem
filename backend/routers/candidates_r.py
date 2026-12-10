"""Candidates, photo-unlock, saved routes."""
from __future__ import annotations

import asyncio
import random
from datetime import timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Response
from pymongo import UpdateOne

import feed_rank

from auth import get_current_user_id
from guest import require_onboarded
from core import INCOGNITO_PLANS, PAID_PLANS, WHO_VIEWED_PLANS, chat_id_for, db, get_user, iso, log, payments_available, photo_kind, photo_required_missing, manager, mask_name, now_utc, parse_dt, push_notif, strip_locked_photo, touch_active, user_public, user_public_minimal
from geo import distance_bucket, haversine_km
from models import PhotoUnlockDecision, PhotoUnlockRequest, SaveRequest, new_id
from services import age_from_birth, compute_match

router = APIRouter(tags=["candidates"])

FEED_POOL = 400    # people ranked per request (cut before ranking: boosted, then most recently active)
MAX_PAGE = 60      # biggest page a client may ask for


def compute_ai_match(viewer: dict, candidate: dict, lang: str = "uz") -> tuple[int, list[str]]:
    """Enhanced AI-powered match calculation with premium features."""
    base_score, base_reasons = compute_match(viewer, candidate, lang)
    
    # AI enhancements for premium users
    ai_boost = 0
    ai_reasons = []
    
    # 1. Both active in the last day (real timestamps; the old check compared
    #    a field that isn't stored, so it gave every pair +5).
    def _recent(u: dict) -> bool:
        if not u.get("last_active"):
            return False      # parse_dt(None) means "now" - not a real visit
        try:
            return (now_utc() - parse_dt(u.get("last_active"))) < timedelta(hours=24)
        except Exception:
            return False
    if _recent(viewer) and _recent(candidate):
        ai_boost += 3
        ai_reasons.append({"uz": "Ikkalangiz ham faol", "ru": "Оба активны", "en": "Both active"}.get(lang, "Ikkalangiz ham faol"))

    # 2. Reply speed - only when both have a measured average (it used to
    #    default to 999 for both and count as a match).
    vr, cr = viewer.get("avg_response_min"), candidate.get("avg_response_min")
    if isinstance(vr, (int, float)) and isinstance(cr, (int, float)) and abs(vr - cr) < 30:
        ai_boost += 3
        ai_reasons.append({"uz": "Javob tezligi mos", "ru": "Скорость ответа совпадает", "en": "Response speed compatible"}.get(lang, "Javob tezligi mos"))

    # 3. Profile completeness bonus (premium feature)
    viewer_completeness = viewer.get("completeness", 0)
    candidate_completeness = candidate.get("completeness", 0)
    if viewer_completeness > 80 and candidate_completeness > 80:
        ai_boost += 2
        if lang == "uz":
            ai_reasons.append("Ikkala profil ham to'liq")
        elif lang == "ru":
            ai_reasons.append("Оба профиля полные")
        else:
            ai_reasons.append("Both profiles complete")
    
    # 4. Verification status alignment (premium feature)
    viewer_verified = viewer.get("verified_selfie", False) or viewer.get("verified_identity", False)
    candidate_verified = candidate.get("verified_selfie", False) or candidate.get("verified_identity", False)
    if viewer_verified and candidate_verified:
        ai_boost += 4
        if lang == "uz":
            ai_reasons.append("Ikkala taraf ham tasdiqlangan")
        elif lang == "ru":
            ai_reasons.append("Оба подтверждены")
        else:
            ai_reasons.append("Both verified")
    
    # 7. Big5 personality compatibility (if available)
    viewer_big5 = viewer.get("big5_scores", {})
    candidate_big5 = candidate.get("big5_scores", {})
    if viewer_big5 and candidate_big5:
        personality_match = 0
        for trait in ["openness", "conscientiousness", "extraversion", "agreeableness", "neuroticism"]:
            v_score = viewer_big5.get(trait, 50)
            c_score = candidate_big5.get(trait, 50)
            # Complementary traits get bonus
            if trait == "extraversion":
                # Opposites attract for extraversion
                personality_match += (100 - abs(v_score - c_score)) / 5
            else:
                # Similar traits for others
                personality_match += (100 - abs(v_score - c_score)) / 10
        
        if personality_match > 30:
            ai_boost += int(personality_match / 15)
            if lang == "uz":
                ai_reasons.append("Shaxsiyat mosligi yuqori")
            elif lang == "ru":
                ai_reasons.append("Совпадение личности высокое")
            else:
                ai_reasons.append("High personality compatibility")
    
    # Combine base score with AI boost
    final_score = min(100, base_score + ai_boost)
    final_reasons = base_reasons + ai_reasons
    
    return final_score, final_reasons[:8]  # Return top 8 reasons


def match_for(viewer: dict, candidate: dict, lang: str = "uz") -> tuple[int, list[str]]:
    """The one place that decides which formula a viewer sees. Feed, profile
    and daily picks all call this, so the same pair never shows two different
    percentages."""
    if viewer.get("plan") in ("premium", "vip"):
        return compute_ai_match(viewer, candidate, lang=lang)
    return compute_match(viewer, candidate, lang=lang)


def candidate_can_message(target: dict, sender: dict) -> bool:
    f = target.get("message_filters") or {}
    if not f:
        return True

    age = age_from_birth(sender.get("birth_date", "2000-01-01"))

    if age < f.get("age_min", 18) or age > f.get("age_max", 60):
        return False
    if f.get("region") and f["region"] != sender.get("region"):
        return False
    if f.get("marital_status") and f["marital_status"] != sender.get("marital_status"):
        return False
    if f.get("has_children") is not None and f["has_children"] != bool(sender.get("has_children")):
        return False
    if f.get("height_min") and sender.get("height_cm", 0) < f["height_min"]:
        return False
    if f.get("height_max") and sender.get("height_cm", 999) > f["height_max"]:
        return False
    if f.get("weight_min") and sender.get("weight_kg", 0) < f["weight_min"]:
        return False
    if f.get("weight_max") and sender.get("weight_kg", 999) > f["weight_max"]:
        return False
    if f.get("require_verified") and not sender.get("verified_selfie"):
        return False
    if f.get("require_financial") and not sender.get("verified_financial"):
        return False

    return True


# ---------- Candidates ----------
@router.get("/candidates")
async def candidates(
    age_min: Optional[int] = None,
    age_max: Optional[int] = None,
    region: Optional[str] = None,
    district: Optional[str] = None,
    marital_status: Optional[str] = None,
    has_children: Optional[bool] = None,
    height_min: Optional[int] = None,
    height_max: Optional[int] = None,
    verified_only: bool = False,
    financial_only: bool = False,
    vip_only: bool = False,
    verified_location_only: bool = False,
    max_distance_km: Optional[int] = None,
    sort: str = "match",
    limit: int = 30,
    offset: int = 0,
    response: Response = None,
    uid: str = Depends(get_current_user_id),
):
    # Paged: the feed is ranked once per request over a pool of FEED_POOL
    # people and `offset`/`limit` cut a page out of that order. (It used to
    # return the first 30 and nothing else, with no way to ask for more.)
    limit = max(1, min(int(limit), MAX_PAGE))
    offset = max(0, int(offset))
    me_doc = await get_user(uid)
    match_lang = me_doc.get("language", "uz")
    if match_lang not in ("uz", "ru", "en"):
        match_lang = "uz"
    # Guests (profile not finished) can browse once they said who they look
    # for; only the first few profiles show photos (see guest.py).
    from guest import is_guest
    guest = is_guest(me_doc)
    if guest and not me_doc.get("search_gender"):
        return []
    # A profile photo is mandatory. The app shows an "upload your photo" screen
    # instead of the feed (frontend gate) and liking/messaging is refused here;
    # the feed itself is not emptied server-side, so the two sides can never
    # disagree into a silently empty "Nomzodlar" page.

    # "more_filters" (district, marital_status, has_children, height range) is
    # a Standard+ perk per the pricing page - free users keep age + region.
    is_paid = me_doc.get("plan", "free") in PAID_PLANS
    if not is_paid:
        district = None
        marital_status = None
        has_children = None
        height_min = None
        height_max = None
        # Distance-radius ("nearby") is a Premium perk; verified-location
        # filter and the badge itself stay free (trust is a base-tier value).
        max_distance_km = None

    # last_active bookkeeping doesn't affect this response - don't wait for it.
    _spawn_bg(touch_active(uid))

    # hidden_profile users opted out of being discovered (they can still
    # browse and keep their existing chats) — never surface them in the feed.
    # Users blocked by me (or who blocked me) never appear either — blocks
    # were previously recorded but not applied to the feed at all.
    # Three independent lookups -> one round trip. (The user query below
    # depends on the block list, so these must finish before it.)
    block_rows, photo_unlocks, my_loc, seen_rows, liked_me_rows = await asyncio.gather(
        db.blocks.find(
            {"$or": [{"owner_id": uid}, {"target_id": uid}]},
            {"_id": 0, "owner_id": 1, "target_id": 1},
        ).to_list(2000),
        db.photo_unlocks.find({"requester_id": uid, "approved": True}, {"_id": 0}).to_list(2000),
        db.user_locations.find_one({"user_id": uid}, {"_id": 0, "geo_point": 1}),
        db.feed_seen.find({"viewer_id": uid}, {"_id": 0}).to_list(3000),
        db.saved.find({"target_id": uid}, {"_id": 0, "owner_id": 1}).to_list(3000),
    )
    liked_me = {r["owner_id"] for r in liked_me_rows}
    blocked_ids = {r["target_id"] if r["owner_id"] == uid else r["owner_id"] for r in block_rows}
    # What this viewer already saw (and how often) and who they passed on.
    pass_cutoff = iso(now_utc() - timedelta(days=feed_rank.PASS_HIDE_DAYS))
    seen_by_id = {r["target_id"]: r for r in seen_rows}
    passed_ids = {r["target_id"] for r in seen_rows if r.get("passed") and (r.get("passed_at") or "") >= pass_cutoff}
    hidden_ids = blocked_ids | passed_ids
    id_filter: dict = {"$ne": uid}
    if hidden_ids:
        id_filter["$nin"] = list(hidden_ids)
    # shadow_banned is an admin-only moderation flag, distinct from the
    # user's own hidden_profile toggle — the user is never told they've
    # stopped appearing.
    query: dict = {"id": id_filter, "onboarded": True, "blocked": {"$ne": True}, "hidden_profile": {"$ne": True}, "shadow_banned": {"$ne": True}, "is_demo": {"$ne": True}, "photo_url": {"$regex": "/api/files/"}}

    if me_doc.get("search_gender"):
        query["gender"] = me_doc["search_gender"]
    # The AI assistant is never a candidate.
    query["is_ai"] = {"$ne": True}

    # Travel Mode: if user has active travel_region, use it as filter unless explicit region passed
    if not region:
        travel_region = me_doc.get("travel_region")
        travel_until = me_doc.get("travel_until")
        if travel_region and travel_until:
            try:
                if parse_dt(travel_until) > now_utc():
                    region = travel_region
            except Exception:
                pass

    if region:
        query["region"] = region
    if district:
        query["district"] = district
    if marital_status:
        query["marital_status"] = marital_status
    if has_children is not None:
        query["has_children"] = has_children
    if verified_only:
        query["verified_selfie"] = True
    if financial_only:
        query["verified_financial"] = True
    if vip_only:
        query["plan"] = "vip"
    if verified_location_only:
        query["location_verified"] = True

    # Perf: pre-filter age range at DB level via birth_date ISO string comparison.
    a_lo = age_min or me_doc.get("search_age_min", 18)
    a_hi = age_max or me_doc.get("search_age_max", 60)

    try:
        today = now_utc().date()
        bd_min = today.replace(year=today.year - (a_hi + 1)).isoformat()
        bd_max = today.replace(year=today.year - a_lo).isoformat()
        query["birth_date"] = {"$gte": bd_min, "$lte": bd_max}
    except Exception:
        pass

    # The pool is cut BEFORE ranking, so it must hold the people who would rank
    # first anyway: boosted profiles, then the most recently active. (It used
    # to be the first 200 in database order, so with more candidates than that
    # boosts and same-region ranking silently stopped working.)
    cursor = db.users.find(query, {"_id": 0, "password_hash": 0}).sort(
        [("boost_until", -1), ("last_active", -1)]
    ).limit(FEED_POOL)
    docs = await cursor.to_list(length=FEED_POOL)

    unlocked_set = {p["target_id"] for p in photo_unlocks}

    # Coarse distance (Map M1). Raw coordinates stay server-side: we read both
    # parties' points from the isolated user_locations collection, compute the
    # real distance for filtering, but only ever attach a rounded bucket to
    # the payload. My own point is loaded once; candidates' in one batch.
    my_pt = my_loc.get("geo_point") if my_loc else None
    cand_pts: dict = {}
    if my_pt:
        loc_rows = await db.user_locations.find(
            {"user_id": {"$in": [d["id"] for d in docs]}},
            {"_id": 0, "user_id": 1, "geo_point": 1},
        ).to_list(2000)
        cand_pts = {r["user_id"]: r["geo_point"] for r in loc_rows if r.get("geo_point")}

    enriched = []

    for d in docs:
        age = age_from_birth(d.get("birth_date", "2000-01-01"))

        if age < a_lo or age > a_hi:
            continue
        if height_min and d.get("height_cm", 0) < height_min:
            continue
        if height_max and d.get("height_cm", 999) > height_max:
            continue

        # distance bucket (only when both users shared a verified point)
        dist_km = None
        cpt = cand_pts.get(d["id"])
        if my_pt and cpt:
            dist_km = haversine_km(my_pt[1], my_pt[0], cpt[1], cpt[0])
        if max_distance_km is not None and (dist_km is None or dist_km > max_distance_km):
            continue

        if guest:
            score, reasons = None, []   # no profile yet to match against
        else:
            score, reasons = match_for(me_doc, d, lang=match_lang)

        pub = user_public_minimal(d)
        pub["match_score"] = score
        pub["match_reasons"] = reasons
        pub["photo_unlocked"] = d["id"] in unlocked_set
        pub["can_message"] = candidate_can_message(d, me_doc)
        pub["distance_bucket"] = distance_bucket(dist_km, match_lang) if dist_km is not None else None
        pub = strip_locked_photo(pub)

        now_iso2 = iso(now_utc())
        pub["boosted"] = bool(d.get("boost_until") and d["boost_until"] > now_iso2)

        enriched.append(pub)

    docs_by_id = {dd["id"]: dd for dd in docs}

    if sort == "match":
        # Default feed order:
        #   1. The viewer's own region first (a Farg'ona user sees Farg'ona
        #      people first); explicit region/travel filters still narrow the
        #      query itself.
        #   2. Merit: two-way match score + small freshness/trust bonuses
        #      (the same for everybody, so deliberately modest) + a per-viewer,
        #      per-day jitter, minus a penalty for profiles shown to everyone
        #      all the time and for ones this viewer already saw repeatedly.
        #   3. Completeness as the tie-breaker.
        #   Boosted profiles do NOT jump the whole list: they get a bounded
        #   share of slots (feed_rank.merge_boost_slots), picked by the same
        #   merit order, so different viewers see different boosted people.
        now_iso = iso(now_utc())
        today_d = now_utc().date()
        day = today_d.isoformat()
        my_region = me_doc.get("region") or ""
        fresh_3d = iso(now_utc() - timedelta(days=3))
        fresh_7d = iso(now_utc() - timedelta(days=7))
        exposures = {d["id"]: feed_rank.recent_exposure(d, today_d) for d in docs}
        med_exposure = feed_rank.median(list(exposures.values()))

        def _merit(x):
            d = docs_by_id.get(x["id"], {})
            same_region = bool(my_region) and d.get("region", "") == my_region
            created = d.get("created_at", "")
            fresh_bonus = 6 if created >= fresh_3d else (3 if created >= fresh_7d else 0)
            # Trust helps (the edge over sovchi channels) without deciding the order.
            trust_bonus = (4 if d.get("verified_selfie") else 0) + (2 if d.get("photo_verified") else 0)
            seen = seen_by_id.get(x["id"]) or {}
            adj = (
                (x.get("match_score") or 0) + fresh_bonus + trust_bonus
                + feed_rank.seeded_gumbel(uid, x["id"], day)
                - feed_rank.exposure_penalty(exposures.get(x["id"], 0), med_exposure)
                - feed_rank.seen_penalty(int(seen.get("count", 0) or 0))
                + (feed_rank.RECIPROCITY_BONUS if x["id"] in liked_me else 0.0)
            )
            return (0 if same_region else 1, -adj, -x.get("completeness", 0))

        enriched.sort(key=_merit)
        boosted_list = [x for x in enriched if feed_rank.is_boosted(docs_by_id.get(x["id"], {}), now_iso)]
        if boosted_list:
            enriched = feed_rank.merge_boost_slots(enriched, boosted_list, key=lambda x: x["id"])

    elif sort == "active":
        enriched.sort(key=lambda x: (not x.get("online", False), x.get("last_active", "")), reverse=False)

    elif sort == "new":
        # Genuinely new profiles (signup date), not merely recently active.
        enriched.sort(key=lambda x: docs_by_id.get(x["id"], {}).get("created_at", ""), reverse=True)

    if response is not None:
        # "400+" once the pool is full: more people match than we rank.
        response.headers["X-Total-Count"] = f"{len(enriched)}+" if len(docs) >= FEED_POOL else str(len(enriched))
    result = enriched[offset:offset + limit]
    if guest:
        from guest import lock_photos, open_ids
        allowed = await open_ids(me_doc, [x["id"] for x in result])
        result = [x if x["id"] in allowed else lock_photos(x) for x in result]
    if not result and offset == 0:
        log.info(
            "feed empty: viewer=%s photo=%s matched=%d (gender=%s age=%s-%s region=%s) kept=%d",
            uid[:8], photo_kind(me_doc), len(docs), query.get("gender"), a_lo, a_hi, query.get("region"), len(enriched),
        )

    try:
        now_iso3 = iso(now_utc())
        boosted_ids = [d["id"] for d in docs if d.get("boost_until") and d["boost_until"] > now_iso3]
        result_ids = {x["id"] for x in result}
        boosted_hit = [i for i in boosted_ids if i in result_ids]

        if boosted_hit:
            # impression counters: not needed to build the response
            _spawn_bg(db.users.update_many(
                {"id": {"$in": boosted_hit}},
                {"$inc": {"boost_metrics.impressions": 1, "impressions_total": 1}},
            ))

    except Exception:
        pass

    if result and not guest:
        # Remember what was shown (once per hour per person) so the next
        # visit rotates instead of repeating, and so exposure is shared out.
        _spawn_bg(_record_feed_impressions(uid, [x["id"] for x in result], seen_by_id))

    return result


async def _record_feed_impressions(uid: str, ids: list[str], seen_by_id: dict) -> None:
    now = now_utc()
    recent = iso(now - timedelta(hours=1))
    fresh = [i for i in ids if ((seen_by_id.get(i) or {}).get("last_shown_at") or "") < recent]
    if not fresh:
        return
    ops = [
        UpdateOne(
            {"viewer_id": uid, "target_id": i},
            {"$inc": {"count": 1}, "$set": {"last_shown_at": iso(now)}, "$setOnInsert": {"id": new_id()}},
            upsert=True,
        )
        for i in fresh
    ]
    await db.feed_seen.bulk_write(ops, ordered=False)
    await db.users.update_many({"id": {"$in": fresh}}, {"$inc": {feed_rank.exposure_key(now.date().isoformat()): 1}})


@router.post("/candidates/{target_id}/pass")
async def pass_candidate(target_id: str, uid: str = Depends(require_onboarded)):
    """"Not for me": hide this profile from the feed and daily picks for
    PASS_HIDE_DAYS days. Also a clean negative signal for future ranking."""
    if target_id == uid:
        raise HTTPException(400, "Cannot pass self")
    await db.feed_seen.update_one(
        {"viewer_id": uid, "target_id": target_id},
        {"$set": {"passed": True, "passed_at": iso(now_utc())}, "$setOnInsert": {"id": new_id(), "count": 0}},
        upsert=True,
    )
    return {"ok": True}


_BG_TASKS: set = set()


def _spawn_bg(coro) -> None:
    """Run a fire-and-forget DB write, keeping a strong reference (the loop
    only holds weak ones) and logging instead of losing a failure silently."""
    task = asyncio.ensure_future(coro)
    _BG_TASKS.add(task)

    def _done(t):
        _BG_TASKS.discard(t)
        if not t.cancelled() and t.exception():
            log.warning("background write failed: %s", t.exception())

    task.add_done_callback(_done)


@router.get("/candidates/{target_id}")
async def candidate_detail(target_id: str, uid: str = Depends(get_current_user_id)):
    if target_id == uid:
        raise HTTPException(400, "Cannot view self as candidate")

    # Both user docs in one round trip (target first so a missing target keeps
    # its 404 even if the viewer lookup also failed).
    target, me_doc = await asyncio.gather(get_user(target_id), get_user(uid), return_exceptions=True)
    if isinstance(target, Exception):
        raise target
    if isinstance(me_doc, Exception):
        raise me_doc

    match_lang = me_doc.get("language", "uz")
    if match_lang not in ("uz", "ru", "en"):
        match_lang = "uz"

    # Premium/VIP privacy perk: with hidden mode on, visits are incognito -
    # no profile_views record, no "kim ko'rdi" appearance, no notification,
    # and no bump to the target's view counters further below.
    from guest import is_guest
    guest = is_guest(me_doc)
    # Guests leave no trace either (no "viewed you", no notification).
    incognito = guest or (bool(me_doc.get("hidden_profile")) and me_doc.get("plan") in INCOGNITO_PLANS)
    hidden_gate = bool(target.get("hidden_profile")) and not target.get("is_ai") and not me_doc.get("is_admin")

    # Every read this view needs is independent: run them together (this
    # endpoint used to issue ~8 sequential DB round trips).
    async def _none():
        return None

    existing_view, has_chat, unlock, my_loc, t_loc = await asyncio.gather(
        _none() if incognito else db.profile_views.find_one(
            {"viewer_id": uid, "target_id": target_id}, {"_id": 0, "at": 1},
        ),
        db.messages.find_one({"chat_id": chat_id_for(uid, target_id)}, {"_id": 1}) if hidden_gate else _none(),
        db.photo_unlocks.find_one({"requester_id": uid, "target_id": target_id}, {"_id": 0}),
        db.user_locations.find_one({"user_id": uid}, {"_id": 0, "geo_point": 1}),
        db.user_locations.find_one({"user_id": target_id}, {"_id": 0, "geo_point": 1}),
    )

    # A hidden profile is undiscoverable: direct opens 404 exactly like a
    # nonexistent user, EXCEPT for admins and people who already have a chat
    # with them (an existing match must stay able to see who they talk to).
    if hidden_gate and not has_chat:
        raise HTTPException(404, "User not found")

    should_notify_view = False
    if not incognito:
        should_notify_view = existing_view is None
        if existing_view and existing_view.get("at"):
            try:
                if (now_utc() - parse_dt(existing_view["at"])) >= timedelta(hours=24):
                    should_notify_view = True
            except Exception:
                pass

        # Bookkeeping that the response doesn't depend on: don't make the
        # viewer wait for it.
        _spawn_bg(db.profile_views.update_one(
            {"viewer_id": uid, "target_id": target_id},
            {"$set": {"viewer_id": uid, "target_id": target_id, "at": iso(now_utc())}},
            upsert=True,
        ))

    # Use AI match calculation for premium users in detail view too
    if guest:
        score, reasons = None, []
    else:
        score, reasons = match_for(me_doc, target, lang=match_lang)

    pub = user_public(target)
    pub["match_score"] = score
    pub["match_reasons"] = reasons

    pub["photo_unlocked"] = bool(unlock and unlock.get("approved"))
    pub["photo_unlock_status"] = unlock.get("status") if unlock else "none"
    pub["can_message"] = candidate_can_message(target, me_doc)

    # Coarse distance — both parties must have a verified point; only the
    # rounded bucket is exposed, never the raw coordinates.
    pub["distance_bucket"] = None
    if my_loc and t_loc and my_loc.get("geo_point") and t_loc.get("geo_point"):
        mp, tp = my_loc["geo_point"], t_loc["geo_point"]
        pub["distance_bucket"] = distance_bucket(haversine_km(mp[1], mp[0], tp[1], tp[0]), match_lang)

    try:
        if not incognito:
            now_iso = iso(now_utc())
            inc = {"views_total": 1}

            if target.get("boost_until") and target["boost_until"] > now_iso:
                inc["boost_metrics.views"] = 1

            _spawn_bg(db.users.update_one({"id": target_id}, {"$inc": inc}))

    except Exception:
        pass

    if should_notify_view:
        asyncio.create_task(
            push_notif(
                target_id,
                "view",
                "👀 Profilingizni yangi foydalanuvchi ko‘rdi.\n\n"
                "Kim qiziqqanini bilish uchun FIDEM’ni oching.",
                link="/saved?tab=viewers",
            )
        )

    # Share link: opens this profile through the bot (see telegram_r "share_").
    from core import TELEGRAM_BOT_USERNAME
    pub["share_url"] = f"https://t.me/{TELEGRAM_BOT_USERNAME}?start=share_{target_id}"
    if guest:
        from guest import lock_photos
        pub["can_message"] = False
        if target_id not in (me_doc.get("guest_open_ids") or []):
            return lock_photos(pub)
    return strip_locked_photo(pub)


# ---------- VIP photo peek (privacy tier 3) ----------
@router.post("/photo-peek/{target_id}")
async def photo_peek(target_id: str, uid: str = Depends(require_onboarded)):
    """VIP + hidden-mode perk: reveal a locked photo once per profile, for a
    few seconds (the frontend enforces the 5s display; the once-per-profile
    rule is enforced here). Deliberately silent — no notification to the
    target, it's part of the incognito package."""
    if target_id == uid:
        raise HTTPException(400, "Cannot peek own photo")
    me_doc = await get_user(uid)
    if me_doc.get("plan") != "vip" or not me_doc.get("hidden_profile"):
        raise HTTPException(403, "peek_requires_vip")
    target = await get_user(target_id)
    # Atomic once-per-(viewer,target): the upsert only inserts the first time.
    res = await db.photo_peeks.update_one(
        {"viewer_id": uid, "target_id": target_id},
        {"$setOnInsert": {"id": new_id(), "viewer_id": uid, "target_id": target_id, "at": iso(now_utc())}},
        upsert=True,
    )
    if res.upserted_id is None:
        raise HTTPException(409, "peek_used")
    return {"photo_url": target.get("photo_url"), "seconds": 5}


# ---------- Photo unlock ----------
@router.post("/photo-unlock/request")
async def request_photo_unlock(req: PhotoUnlockRequest, uid: str = Depends(require_onboarded)):
    existing = await db.photo_unlocks.find_one(
        {"requester_id": uid, "target_id": req.target_user_id}
    )

    if existing and existing.get("approved"):
        return {"status": "approved"}

    if existing and existing.get("status") == "pending":
        return {"status": "pending"}

    # Rejected recently: don't let the requester spam the same person with a
    # new popup every minute - one re-ask per week.
    if existing and existing.get("status") == "rejected" and existing.get("decided_at"):
        try:
            if now_utc() - parse_dt(existing["decided_at"]) < timedelta(days=7):
                return {"status": "rejected_wait"}
        except Exception:
            pass

    doc = {
        "id": new_id(),
        "requester_id": uid,
        "target_id": req.target_user_id,
        "status": "pending",
        "approved": False,
        "created_at": iso(now_utc()),
    }

    await db.photo_unlocks.replace_one(
        {"requester_id": uid, "target_id": req.target_user_id},
        doc,
        upsert=True,
    )

    me_doc = await get_user(uid)

    await push_notif(
        req.target_user_id,
        "photo_request",
        f"📸 {me_doc.get('name', '')} rasmlaringizni ko‘rish uchun ruxsat so‘radi.\n\n"
        "Ruxsat berish yoki rad etish uchun FIDEM’ni oching.",
        link="/saved?tab=requests",
    )

    return {"status": "pending"}


@router.get("/photo-unlock/requests")
async def list_photo_unlock_requests(uid: str = Depends(get_current_user_id)):
    rows = await db.photo_unlocks.find(
        {"target_id": uid, "status": "pending"},
        {"_id": 0},
    ).to_list(200)

    requester_ids = [r["requester_id"] for r in rows]
    users = await db.users.find(
        {"id": {"$in": requester_ids}},
        {"_id": 0, "password_hash": 0},
    ).to_list(len(requester_ids))
    users_by_id = {u["id"]: u for u in users}

    enriched = []

    for r in rows:
        u = users_by_id.get(r["requester_id"])

        if u:
            enriched.append({"request": r, "requester": user_public(u)})

    return enriched


@router.post("/photo-unlock/decide")
async def decide_photo_unlock(req: PhotoUnlockDecision, uid: str = Depends(get_current_user_id)):
    row = await db.photo_unlocks.find_one({"id": req.request_id})

    if not row or row.get("target_id") != uid:
        raise HTTPException(404, "Request not found")

    new_status = "approved" if req.approve else "rejected"

    await db.photo_unlocks.update_one(
        {"id": req.request_id},
        {
            "$set": {
                "status": new_status,
                "approved": req.approve,
                "decided_at": iso(now_utc()),
            }
        },
    )

    if req.approve:
        await push_notif(
            row["requester_id"],
            "photo_grant",
            "✅ Rasmga ruxsat berildi.\n\n"
            "Endi profilni to‘liq ko‘rishingiz mumkin.",
            link=f"/candidate/{uid}",
        )

    return {"ok": True, "status": new_status}


# ---------- Saved / Likes ----------
@router.post("/saved")
async def save_user(req: SaveRequest, uid: str = Depends(require_onboarded)):
    if req.user_id == uid:
        raise HTTPException(400, "Cannot save self")

    me_photo, existing = await asyncio.gather(
        db.users.find_one({"id": uid}, {"_id": 0, "photo_url": 1, "is_admin": 1}),
        db.saved.find_one({"owner_id": uid, "target_id": req.user_id}),
    )
    if photo_required_missing(me_photo or {}):
        raise HTTPException(403, "photo_required")
    is_new = existing is None

    await db.saved.update_one(
        {"owner_id": uid, "target_id": req.user_id},
        {"$set": {"owner_id": uid, "target_id": req.user_id, "at": iso(now_utc())}},
        upsert=True,
    )

    # Mutual save = a match (also what unlocks free chat, see chat_r.can_initiate_chat).
    # Only worth celebrating the instant it newly forms, not on every re-save.
    mutual_match = False
    if is_new:
        mutual_match = await db.saved.find_one({"owner_id": req.user_id, "target_id": uid}) is not None

        # Mark all messages in this chat as "match" status for Matches tab visibility
        if mutual_match:
            cid = chat_id_for(uid, req.user_id)
            await db.messages.update_many(
                {"chat_id": cid},
                {"$set": {"status": "match"}},
            )
            import invite_prompts
            invite_prompts.prompt_after_match(uid, req.user_id)

    if is_new:
        try:
            target = await get_user(req.user_id)
            now_iso = iso(now_utc())
            inc = {"likes_received_total": 1}

            if target.get("boost_until") and target["boost_until"] > now_iso:
                inc["boost_metrics.likes"] = 1

            await db.users.update_one({"id": req.user_id}, {"$inc": inc})

        except Exception:
            pass

        await push_notif(
            req.user_id,
            "saved",
            "❤️ Sizda yangi qiziqish mavjud.\n\n"
            "Kim sizni yoqtirganini bilish uchun FIDEM’ni oching.",
            link="/saved?tab=by_others",
        )

    return {"ok": True, "mutual_match": mutual_match}


@router.delete("/saved/{target_id}")
async def unsave_user(target_id: str, uid: str = Depends(get_current_user_id)):
    await db.saved.delete_one({"owner_id": uid, "target_id": target_id})
    return {"ok": True}


@router.get("/saved/mine")
async def saved_mine(uid: str = Depends(get_current_user_id)):
    rows = await db.saved.find({"owner_id": uid}, {"_id": 0}).sort("at", -1).to_list(500)

    target_ids = [r["target_id"] for r in rows]
    # Both lookups only need target_ids: one round trip, not two.
    # Users who hid their profile after being saved drop out of the list -
    # their card would 404 on open anyway.
    unlocks, users = await asyncio.gather(
        db.photo_unlocks.find(
            {"requester_id": uid, "target_id": {"$in": target_ids}, "approved": True},
            {"_id": 0, "target_id": 1},
        ).to_list(500),
        db.users.find(
            {"id": {"$in": target_ids}, "hidden_profile": {"$ne": True}},
            {"_id": 0, "password_hash": 0},
        ).to_list(len(target_ids)),
    )
    unlocked_set = {p["target_id"] for p in unlocks}
    users_by_id = {u["id"]: u for u in users}

    result = []

    for r in rows:
        u = users_by_id.get(r["target_id"])

        if u:
            pub = user_public(u)
            pub["photo_unlocked"] = u["id"] in unlocked_set
            result.append(strip_locked_photo(pub))

    return result


@router.get("/saved/by-others")
async def saved_by_others(uid: str = Depends(get_current_user_id)):
    """Legacy endpoint kept for backward compatibility with old notification links.
    Frontend now uses /saved?tab=by_others but this endpoint remains functional."""
    me_doc = await get_user(uid)
    # Nothing can be bought yet -> nothing is locked (see core.payments_available).
    is_premium = me_doc.get("plan") in WHO_VIEWED_PLANS or not await payments_available()

    rows = await db.saved.find({"target_id": uid}, {"_id": 0}).sort("at", -1).to_list(500)

    owner_ids = [r["owner_id"] for r in rows]
    # Hidden profiles never appear in interaction lists (undiscoverable).
    users = await db.users.find(
        {"id": {"$in": owner_ids}, "hidden_profile": {"$ne": True}},
        {"_id": 0, "password_hash": 0},
    ).to_list(len(owner_ids))
    users_by_id = {u["id"]: u for u in users}

    result = []

    for r in rows:
        u = users_by_id.get(r["owner_id"])

        if u:
            pub = user_public(u)

            if not is_premium:
                # Age and region stay visible — only the identity (name,
                # photo) is locked pre-unlock, so the teaser still feels
                # like a real person instead of an opaque blur.
                pub["name"] = mask_name(u.get("name"))
                pub["photo_url"] = None
                pub["locked"] = True

            result.append(pub)

    return result


@router.get("/saved/viewers")
async def viewers(uid: str = Depends(get_current_user_id)):
    """Legacy endpoint kept for backward compatibility with old notification links.
    Frontend now uses /saved?tab=viewers but this endpoint remains functional."""
    me_doc = await get_user(uid)
    # Nothing can be bought yet -> nothing is locked (see core.payments_available).
    is_premium = me_doc.get("plan") in WHO_VIEWED_PLANS or not await payments_available()

    rows = await db.profile_views.find({"target_id": uid}, {"_id": 0}).sort("at", -1).to_list(500)

    ordered_ids = []
    seen = set()

    for r in rows:
        vid = r["viewer_id"]

        if vid in seen or vid == uid:
            continue

        seen.add(vid)
        ordered_ids.append(vid)

    users = await db.users.find(
        {"id": {"$in": ordered_ids}, "hidden_profile": {"$ne": True}},
        {"_id": 0, "password_hash": 0},
    ).to_list(len(ordered_ids))
    users_by_id = {u["id"]: u for u in users}

    result = []

    for vid in ordered_ids:
        u = users_by_id.get(vid)

        if u:
            pub = user_public(u)

            if not is_premium:
                pub["name"] = mask_name(u.get("name"))
                pub["photo_url"] = None
                pub["locked"] = True

            result.append(pub)

    return result


@router.get("/saved/interested")
async def interested_in_me(uid: str = Depends(get_current_user_id)):
    me_doc = await get_user(uid)
    # Nothing can be bought yet -> nothing is locked (see core.payments_available).
    is_premium = me_doc.get("plan") in WHO_VIEWED_PLANS or not await payments_available()

    # Only the sender ids are needed: distinct() lets the database collapse a
    # long conversation to one id instead of shipping every message.
    saved_rows, msg_senders = await asyncio.gather(
        db.saved.find({"target_id": uid}, {"_id": 0, "owner_id": 1}).to_list(500),
        db.messages.distinct("from_user_id", {"to_user_id": uid}),
    )

    user_ids = {r["owner_id"] for r in saved_rows} | set(msg_senders[:1000])
    user_ids.discard(uid)
    user_ids = list(user_ids)

    users = await db.users.find(
        {"id": {"$in": user_ids}, "hidden_profile": {"$ne": True}},
        {"_id": 0, "password_hash": 0},
    ).to_list(len(user_ids))
    users_by_id = {u["id"]: u for u in users}

    result = []

    for vid in user_ids:
        u = users_by_id.get(vid)

        if u:
            pub = user_public(u)

            if not is_premium:
                pub["name"] = mask_name(u.get("name"))
                pub["photo_url"] = None
                pub["locked"] = True

            result.append(pub)

    return result


@router.get("/saved/summary")
async def saved_summary(uid: str = Depends(get_current_user_id)):
    """Compact teaser for Me: who viewed or saved me, deduped and sorted by
    recency. Returns up to 5 masked profiles plus the true total count, so
    the UI can show real (if locked) cards instead of a blind redirect."""
    me_doc = await get_user(uid)
    # Nothing can be bought yet -> nothing is locked (see core.payments_available).
    is_premium = me_doc.get("plan") in WHO_VIEWED_PLANS or not await payments_available()

    view_rows = await db.profile_views.find({"target_id": uid}, {"_id": 0}).sort("at", -1).to_list(500)
    save_rows = await db.saved.find({"target_id": uid}, {"_id": 0}).sort("at", -1).to_list(500)

    latest_at: dict[str, str] = {}
    for r in view_rows:
        vid = r.get("viewer_id")
        if vid and vid != uid and vid not in latest_at:
            latest_at[vid] = r.get("at", "")
    for r in save_rows:
        oid = r.get("owner_id")
        if oid and oid != uid and oid not in latest_at:
            latest_at[oid] = r.get("at", "")

    ordered_ids = sorted(latest_at.keys(), key=lambda k: latest_at[k], reverse=True)

    # Exclude hidden profiles from both the preview AND the advertised total —
    # a "12 kishi qiziqdi" teaser must not count people the list won't show.
    if ordered_ids:
        hidden_rows = await db.users.find(
            {"id": {"$in": ordered_ids}, "hidden_profile": True},
            {"_id": 0, "id": 1},
        ).to_list(len(ordered_ids))
        hidden_ids = {h["id"] for h in hidden_rows}
        ordered_ids = [i for i in ordered_ids if i not in hidden_ids]

    total = len(ordered_ids)
    preview_ids = ordered_ids[:5]

    users = await db.users.find(
        {"id": {"$in": preview_ids}},
        {"_id": 0, "password_hash": 0},
    ).to_list(len(preview_ids))
    users_by_id = {u["id"]: u for u in users}

    items = []
    for pid in preview_ids:
        u = users_by_id.get(pid)
        if not u:
            continue
        pub = user_public(u)
        if not is_premium:
            pub["name"] = mask_name(u.get("name"))
            pub["photo_url"] = None
            pub["locked"] = True
        items.append(pub)

    return {"items": items, "total": total, "unlocked": is_premium}
