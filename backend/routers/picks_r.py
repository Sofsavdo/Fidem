"""Bugungi tanlov — daily picks: up to 3 best-matching candidates per day.

The selection is computed once per user per day (Uzbekistan calendar day) and
cached in db.daily_picks, so the section is instant on every open and the same
three people stay "today's picks" all day.

What keeps it from showing the same people to everybody every day (it used to
read the first 120 profiles in database order and rank them deterministically):
  * the pool is the most recently active people, not the oldest rows;
  * nobody who was a pick in the last PICK_REPEAT_DAYS days comes back, and
    nobody the viewer passed on, saved, blocked or was blocked by;
  * shadow-banned / hidden / AI profiles never appear;
  * people who already liked the viewer get a bonus (a like-back becomes a match);
  * both people's wishes count (the candidate must look for the viewer's gender);
  * a small per-viewer, per-day jitter and a per-candidate daily cap, so one
    popular profile does not end up in everyone's three;
  * the score is the same function the feed and profile use (candidates_r.match_for).
If the rules leave fewer than three people (a small market), the gap is filled
with the people picked longest ago rather than showing an empty section.
"""
from __future__ import annotations

import asyncio
import os
from datetime import timedelta

from fastapi import APIRouter, Depends

import feed_rank
from auth import get_current_user_id
from core import db, get_user, iso, now_utc, strip_locked_photo, user_public_minimal
from models import new_id

router = APIRouter(tags=["picks"])

PICKS_PER_DAY = 3
PICK_POOL = 300                                              # most recently active people considered
PICK_REPEAT_DAYS = 30                                        # a pick does not return within this window
PICK_DAILY_CAP = int(os.environ.get("PICK_DAILY_CAP", "8"))  # most viewers one person can be a pick for, per day
REGION_BONUS = 8.0
VERIFIED_BONUS = 4.0
PICK_MIN_ROTATION_DAYS = 3   # fewer eligible people than 3 days of picks -> widen the age window
PICK_WIDEN_YEARS = 5
PICK_JITTER = 6.0      # Gumbel scale, see feed_rank.seeded_gumbel


async def _empty() -> list:
    return []


def _visible_filter() -> dict:
    return {
        "onboarded": True,
        "blocked": {"$ne": True},
        "hidden_profile": {"$ne": True},
        "shadow_banned": {"$ne": True},
        "is_demo": {"$ne": True},
        "is_ai": {"$ne": True},
        "photo_url": {"$regex": "/api/files/"},
    }


def _pool_query(me_doc: dict, widen: int = 0) -> dict:
    query: dict = {"id": {"$ne": me_doc["id"]}, **_visible_filter()}
    if me_doc.get("search_gender"):
        query["gender"] = me_doc["search_gender"]
    a_lo = max(18, me_doc.get("search_age_min", 18) - widen)
    a_hi = me_doc.get("search_age_max", 60) + widen
    try:
        today_d = now_utc().date()
        query["birth_date"] = {
            "$gte": today_d.replace(year=today_d.year - (a_hi + 1)).isoformat(),
            "$lte": today_d.replace(year=today_d.year - a_lo).isoformat(),
        }
    except Exception:
        pass
    return query


async def _fetch_pool(me_doc: dict, widen: int = 0) -> list[dict]:
    return await db.users.find(_pool_query(me_doc, widen), {"_id": 0, "password_hash": 0}).sort("last_active", -1).limit(PICK_POOL).to_list(PICK_POOL)


async def _select_picks(me_doc: dict, day: str) -> list[dict]:
    from routers.candidates_r import match_for      # lazy: candidates_r is the heavier module

    uid = me_doc["id"]
    lang = me_doc.get("language", "uz")

    since = (now_utc() + timedelta(hours=5) - timedelta(days=PICK_REPEAT_DAYS)).date().isoformat()
    docs, saved_rows, block_rows, seen_rows, past_rows, liked_me_rows = await asyncio.gather(
        _fetch_pool(me_doc),
        db.saved.find({"owner_id": uid}, {"_id": 0, "target_id": 1}).to_list(2000),
        db.blocks.find({"$or": [{"owner_id": uid}, {"target_id": uid}]}, {"_id": 0, "owner_id": 1, "target_id": 1}).to_list(2000),
        db.feed_seen.find({"viewer_id": uid, "passed": True}, {"_id": 0, "target_id": 1}).to_list(2000),
        db.daily_picks.find({"user_id": uid, "date": {"$gte": since}}, {"_id": 0, "candidate_ids": 1, "date": 1}).to_list(100),
        db.saved.find({"target_id": uid}, {"_id": 0, "owner_id": 1}).to_list(2000),
    )
    liked_me = {r["owner_id"] for r in liked_me_rows}
    excluded = {r["target_id"] for r in saved_rows} | {r["target_id"] for r in seen_rows}
    excluded |= {r["target_id"] if r["owner_id"] == uid else r["owner_id"] for r in block_rows}
    last_picked: dict[str, str] = {}
    for r in past_rows:
        for cid in r.get("candidate_ids", []):
            last_picked[cid] = max(last_picked.get(cid, ""), r.get("date", ""))
    # How many viewers each candidate is already a pick for today: a counter
    # per (day, candidate), not a scan of every viewer's picks.
    count_rows = await db.pick_counts.find(
        {"date": day, "candidate_id": {"$in": [d["id"] for d in docs]}}, {"_id": 0, "candidate_id": 1, "n": 1},
    ).to_list(PICK_POOL)
    taken_today = {r["candidate_id"]: int(r.get("n", 0) or 0) for r in count_rows}

    my_region = me_doc.get("region") or ""
    my_gender = me_doc.get("gender")

    def _score(pool: list[dict]) -> list[tuple[float, dict]]:
        out = []
        for d in pool:
            if d["id"] in excluded:
                continue
            # The other side has to be open to someone like me.
            if d.get("search_gender") and my_gender and d["search_gender"] != my_gender:
                continue
            score, _ = match_for(me_doc, d, lang=lang)
            adj = (
                score
                + (REGION_BONUS if my_region and d.get("region") == my_region else 0.0)
                + (VERIFIED_BONUS if d.get("verified_selfie") else 0.0)
                + (feed_rank.RECIPROCITY_BONUS if d["id"] in liked_me else 0.0)
                + feed_rank.seeded_gumbel(uid, d["id"], day, PICK_JITTER)
            )
            out.append((adj, d))
        return out

    scored = _score(docs)
    # A small market: too few people inside the viewer's own age window to rotate
    # through for even a few days ("the same three, for a month"). Widen the
    # window a little, once, so the section has somebody new to show; their
    # preferences still decide the order through match_for.
    if len(scored) < PICKS_PER_DAY * PICK_MIN_ROTATION_DAYS:
        wider = await _fetch_pool(me_doc, PICK_WIDEN_YEARS)
        scored = _score(wider)
        count_rows = await db.pick_counts.find(
            {"date": day, "candidate_id": {"$in": [d["id"] for d in wider]}}, {"_id": 0, "candidate_id": 1, "n": 1},
        ).to_list(PICK_POOL)
        taken_today = {r["candidate_id"]: int(r.get("n", 0) or 0) for r in count_rows}
    scored.sort(key=lambda t: -t[0])

    fresh = [d for _, d in scored if d["id"] not in last_picked]
    stale = sorted((d for _, d in scored if d["id"] in last_picked), key=lambda d: last_picked[d["id"]])  # picked longest ago first
    chosen: list[dict] = []
    for pool in (fresh, stale):
        for d in pool:
            if len(chosen) >= PICKS_PER_DAY:
                break
            if taken_today.get(d["id"], 0) >= PICK_DAILY_CAP:
                continue
            chosen.append(d)
    return chosen


async def compute_daily_picks(me_doc: dict) -> list[dict]:
    """Return today's picks for a user (cached per Uzbekistan calendar day)."""
    from routers.candidates_r import match_for

    uid = me_doc["id"]
    day = feed_rank.tashkent_day(now_utc())
    lang = me_doc.get("language", "uz")

    cached = await db.daily_picks.find_one({"user_id": uid, "date": day}, {"_id": 0})
    if cached is not None:
        ids = cached.get("candidate_ids", [])
        if not ids:
            return []
        # Re-check the safety rules on every read: someone picked this morning
        # may have been hidden, banned or blocked since.
        docs, unlocks, block_rows = await asyncio.gather(
            db.users.find({"id": {"$in": ids}, **_visible_filter()}, {"_id": 0, "password_hash": 0}).to_list(len(ids)),
            db.photo_unlocks.find({"requester_id": uid, "target_id": {"$in": ids}, "approved": True}, {"_id": 0, "target_id": 1}).to_list(50),
            db.blocks.find({"$or": [{"owner_id": uid, "target_id": {"$in": ids}}, {"target_id": uid, "owner_id": {"$in": ids}}]},
                           {"_id": 0, "owner_id": 1, "target_id": 1}).to_list(50),
        )
        blocked = {r["target_id"] if r["owner_id"] == uid else r["owner_id"] for r in block_rows}
        by_id = {d["id"]: d for d in docs}
        docs = [by_id[i] for i in ids if i in by_id and i not in blocked]
    else:
        docs = await _select_picks(me_doc, day)
        res = await db.daily_picks.update_one(
            {"user_id": uid, "date": day},
            {"$setOnInsert": {
                "id": new_id(), "user_id": uid, "date": day,
                "candidate_ids": [d["id"] for d in docs], "created_at": iso(now_utc()),
            }},
            upsert=True,
        )
        if res.upserted_id is not None:
            # We stored the picks: count them against each candidate's daily cap.
            await asyncio.gather(*[
                db.pick_counts.update_one({"date": day, "candidate_id": d["id"]}, {"$inc": {"n": 1}}, upsert=True)
                for d in docs
            ])
        else:
            # A parallel request stored its picks first: show those, so the cap
            # counts and what the user sees agree.
            stored = await db.daily_picks.find_one({"user_id": uid, "date": day}, {"_id": 0, "candidate_ids": 1}) or {}
            ids = stored.get("candidate_ids", [])
            by_id = {d["id"]: d for d in docs}
            missing = [i for i in ids if i not in by_id]
            if missing:
                extra = await db.users.find({"id": {"$in": missing}}, {"_id": 0, "password_hash": 0}).to_list(len(missing))
                by_id.update({d["id"]: d for d in extra})
            docs = [by_id[i] for i in ids if i in by_id]
        unlocks = await db.photo_unlocks.find(
            {"requester_id": uid, "target_id": {"$in": [d["id"] for d in docs]}, "approved": True},
            {"_id": 0, "target_id": 1},
        ).to_list(50) if docs else []

    if not docs:
        return []

    unlocked = {u["target_id"] for u in unlocks}

    out = []
    for d in docs:
        pub = user_public_minimal(d)
        score, _ = match_for(me_doc, d, lang=lang)
        pub["match_score"] = score
        pub["photo_unlocked"] = d["id"] in unlocked
        out.append(strip_locked_photo(pub))
    return out


@router.get("/daily-picks")
async def daily_picks(uid: str = Depends(get_current_user_id)):
    me_doc = await get_user(uid)
    if not me_doc.get("onboarded"):
        return []
    return await compute_daily_picks(me_doc)
