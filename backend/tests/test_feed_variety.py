"""Feed and daily picks must not show the same people to everybody, every day."""
from __future__ import annotations

import asyncio
import collections
import os
import random
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "test_db")
os.environ.setdefault("JWT_SECRET", "test-secret-for-local-testing")

mongomock_motor = pytest.importorskip("mongomock_motor")

import core  # noqa: E402
import feed_rank  # noqa: E402
from core import iso, now_utc  # noqa: E402
from routers import candidates_r, picks_r  # noqa: E402


def run(c):
    return asyncio.run(c)


@pytest.fixture
def mdb(monkeypatch):
    database = mongomock_motor.AsyncMongoMockClient()["t"]
    for mod in (core, candidates_r, picks_r):
        monkeypatch.setattr(mod, "db", database, raising=False)
    return database


REGIONS = ["Toshkent"] * 5 + ["Samarqand", "Buxoro", "Andijon"]


def _person(rnd, uid, gender, boosted=False, **kw):
    now = now_utc()
    d = dict(
        id=uid, name=uid.upper(), gender=gender, plan="free", language="uz", onboarded=True,
        birth_date=f"{rnd.randint(1988, 2003)}-05-15", region=rnd.choice(REGIONS),
        search_gender="male" if gender == "female" else "female", search_age_min=22, search_age_max=38,
        marital_status="single", has_children=False, height_cm=rnd.choice([160, 168, 175, 182]),
        religion=rnd.choice(["Islom", ""]), education=rnd.choice(["Oliy", "O'rta maxsus"]),
        verified_selfie=rnd.random() < 0.5, completeness=rnd.randint(40, 100),
        photo_url="/api/files/" + "a" * 24,
        created_at=iso(now - timedelta(days=rnd.randint(0, 200))),
        last_active=iso(now - timedelta(hours=rnd.randint(0, 200))),
    )
    if boosted:    # what a Premium purchase writes: a boost for the whole plan
        until = iso(now + timedelta(days=20))
        d.update(plan="premium", plan_until=until, boost_until=until)
    d.update(kw)
    return d


def _market(mdb, women=80, men=80, paid_men=16, seed=5):
    rnd = random.Random(seed)
    docs = [_person(rnd, f"f{i}", "female") for i in range(women)]
    docs += [_person(rnd, f"m{i}", "male", boosted=i < paid_men) for i in range(men)]
    run(mdb.users.insert_many(docs))


# ---------- pure helpers ----------
def test_gumbel_is_stable_within_a_day_and_differs_between_viewers_and_days():
    a = feed_rank.seeded_gumbel("v1", "c1", "2026-12-10")
    assert a == feed_rank.seeded_gumbel("v1", "c1", "2026-12-10")
    assert a != feed_rank.seeded_gumbel("v2", "c1", "2026-12-10")
    assert a != feed_rank.seeded_gumbel("v1", "c1", "2026-12-11")


def test_boost_slots_are_bounded_and_dedupe():
    organic = [f"o{i}" for i in range(20)]
    boosted = ["b0", "b1", "b2", "b3"]
    out = feed_rank.merge_boost_slots(organic + boosted, boosted, key=lambda x: x)
    assert len(out) == len(set(out)) == 24
    assert out[0] == "o0"                                  # first card is always organic
    assert out[1] == "b0" and out[7] == "b1" and out[13] == "b2"
    assert sum(1 for x in out[:6] if x.startswith("b")) == 1


def test_boost_slots_when_everybody_is_boosted_still_returns_everyone_once():
    people = [f"p{i}" for i in range(10)]
    out = feed_rank.merge_boost_slots(people, people, key=lambda x: x)
    assert sorted(out) == sorted(people)


def test_exposure_and_seen_penalties():
    assert feed_rank.exposure_penalty(5, 10) == 0
    assert 0 < feed_rank.exposure_penalty(40, 10) <= feed_rank.EXPOSURE_MAX_PENALTY
    assert feed_rank.exposure_penalty(10_000, 10) == feed_rank.EXPOSURE_MAX_PENALTY
    assert feed_rank.seen_penalty(1) == 0 and feed_rank.seen_penalty(3) > feed_rank.seen_penalty(2)
    assert feed_rank.seen_penalty(99) == feed_rank.SEEN_MAX_PENALTY


def test_todays_counter_is_not_part_of_exposure():
    today = now_utc().date()
    doc = {"feed_exp": {today.isoformat(): 500, (today - timedelta(days=1)).isoformat(): 7}}
    assert feed_rank.recent_exposure(doc, today) == 7


# ---------- feed ----------
def test_paying_men_do_not_fill_every_womans_first_screen(mdb):
    _market(mdb)
    paid = {f"m{i}" for i in range(16)}
    shown = collections.Counter()
    paid_slots = total = 0
    for i in range(40):
        for c in run(candidates_r.candidates(uid=f"f{i}", limit=5)):
            shown[c["id"]] += 1
            total += 1
            paid_slots += c["id"] in paid
    assert paid_slots / total <= 0.45                      # was 100%: boost owned the top
    assert len(shown) >= 50                                # was 21 different men for 60 women
    assert max(shown.values()) <= 0.4 * 40                 # nobody is on 40% of all first screens


def test_a_boost_still_buys_a_top_slot(mdb):
    _market(mdb, women=30, men=1, paid_men=1, seed=9)
    ids = [c["id"] for c in run(candidates_r.candidates(uid="f3", limit=30))]
    assert ids and "m0" in ids[:2]


def test_the_first_card_differs_between_viewers(mdb):
    _market(mdb, women=10, men=80, paid_men=0, seed=2)
    firsts = collections.Counter()
    for i in range(10):
        firsts[run(candidates_r.candidates(uid=f"f{i}", limit=1))[0]["id"]] += 1
    assert firsts.most_common(1)[0][1] <= 4


def test_pass_hides_the_profile(mdb):
    _market(mdb, women=3, men=20, paid_men=0)
    first = run(candidates_r.candidates(uid="f0", limit=30))
    victim = first[0]["id"]
    run(candidates_r.pass_candidate(victim, uid="f0"))
    after = [c["id"] for c in run(candidates_r.candidates(uid="f0", limit=30))]
    assert victim not in after and len(after) == len(first) - 1
    # passing is personal: another viewer still sees them
    assert victim in [c["id"] for c in run(candidates_r.candidates(uid="f1", limit=30))]


def test_pass_expires_after_a_month(mdb):
    _market(mdb, women=2, men=5, paid_men=0)
    run(candidates_r.pass_candidate("m1", uid="f0"))
    run(mdb.feed_seen.update_one({"viewer_id": "f0", "target_id": "m1"}, {"$set": {"passed_at": iso(now_utc() - timedelta(days=31))}}))
    assert "m1" in [c["id"] for c in run(candidates_r.candidates(uid="f0", limit=30))]


def test_repeatedly_seen_profiles_sink(mdb):
    _market(mdb, women=2, men=40, paid_men=0, seed=4)
    top = run(candidates_r.candidates(uid="f0", limit=1))[0]["id"]
    run(mdb.feed_seen.insert_one({"id": "x", "viewer_id": "f0", "target_id": top, "count": 6,
                                  "last_shown_at": iso(now_utc() - timedelta(hours=3))}))
    order = [c["id"] for c in run(candidates_r.candidates(uid="f0", limit=40))]
    assert order.index(top) > 5


def test_impressions_are_recorded_once_per_hour(mdb):
    _market(mdb, women=1, men=4, paid_men=0)

    async def go():
        ids = ["m0", "m1"]
        await candidates_r._record_feed_impressions("f0", ids, {})
        rows = {r["target_id"]: r async for r in mdb.feed_seen.find({"viewer_id": "f0"})}
        assert rows["m0"]["count"] == 1
        await candidates_r._record_feed_impressions("f0", ids, rows)          # same hour: no second count
        assert (await mdb.feed_seen.find_one({"target_id": "m0"}))["count"] == 1
        today = now_utc().date().isoformat()
        assert (await mdb.users.find_one({"id": "m0"}))["feed_exp"][today] == 1
    run(go())


# ---------- daily picks ----------
def test_picks_change_from_day_to_day(mdb):
    _market(mdb, women=2, men=60, paid_men=0, seed=8)
    me = run(mdb.users.find_one({"id": "f0"}, {"_id": 0}))
    day1 = [p["id"] for p in run(picks_r.compute_daily_picks(me))]
    assert len(day1) == 3
    yesterday = (now_utc() + timedelta(hours=5) - timedelta(days=1)).date().isoformat()
    run(mdb.daily_picks.update_many({}, {"$set": {"date": yesterday}}))
    day2 = [p["id"] for p in run(picks_r.compute_daily_picks(me))]
    assert len(day2) == 3 and not set(day1) & set(day2)


def test_picks_are_not_limited_to_the_oldest_rows(mdb, monkeypatch):
    monkeypatch.setattr(picks_r, "PICK_POOL", 10)       # a pool of the 10 most recently active
    rnd = random.Random(1)
    docs = [_person(rnd, "me", "female")]
    old = [_person(rnd, f"old{i}", "male", last_active=iso(now_utc() - timedelta(days=60))) for i in range(400)]
    new = [_person(rnd, f"new{i}", "male", last_active=iso(now_utc() - timedelta(hours=1))) for i in range(10)]
    run(mdb.users.insert_many(docs + old + new))        # the active ones are inserted LAST
    me = run(mdb.users.find_one({"id": "me"}, {"_id": 0}))
    assert all(p["id"].startswith("new") for p in run(picks_r.compute_daily_picks(me)))


def test_picks_skip_banned_blocked_saved_passed_and_one_sided_matches(mdb):
    rnd = random.Random(3)
    me = _person(rnd, "me", "female", region="Toshkent")
    cands = [_person(rnd, f"c{i}", "male", region="Toshkent") for i in range(8)]
    cands[0]["shadow_banned"] = True
    cands[3]["search_gender"] = "male"            # looks for men: not open to a woman
    run(mdb.users.insert_many([me] + cands))
    run(mdb.blocks.insert_one({"owner_id": "me", "target_id": "c1"}))
    run(mdb.saved.insert_one({"owner_id": "me", "target_id": "c2"}))
    run(mdb.feed_seen.insert_one({"viewer_id": "me", "target_id": "c4", "passed": True, "count": 0}))
    me_doc = run(mdb.users.find_one({"id": "me"}, {"_id": 0}))
    got = {p["id"] for p in run(picks_r.compute_daily_picks(me_doc))}
    assert got == {"c5", "c6", "c7"}


def test_cached_picks_drop_someone_banned_after_they_were_chosen(mdb):
    rnd = random.Random(6)
    run(mdb.users.insert_many([_person(rnd, "me", "female")] + [_person(rnd, f"c{i}", "male") for i in range(6)]))
    me = run(mdb.users.find_one({"id": "me"}, {"_id": 0}))
    first = [p["id"] for p in run(picks_r.compute_daily_picks(me))]
    run(mdb.users.update_one({"id": first[0]}, {"$set": {"shadow_banned": True}}))
    again = [p["id"] for p in run(picks_r.compute_daily_picks(me))]
    assert first[0] not in again and again == first[1:]


def test_one_profile_is_not_a_pick_for_everybody(mdb, monkeypatch):
    monkeypatch.setattr(picks_r, "PICK_DAILY_CAP", 2)
    rnd = random.Random(7)
    men = [_person(rnd, f"m{i}", "male", region="Toshkent", verified_selfie=True) for i in range(12)]
    women = [_person(rnd, f"f{i}", "female", region="Toshkent") for i in range(10)]
    run(mdb.users.insert_many(men + women))
    counts = collections.Counter()
    for w in women:
        for p in run(picks_r.compute_daily_picks(run(mdb.users.find_one({"id": w["id"]}, {"_id": 0})))):
            counts[p["id"]] += 1
    assert max(counts.values()) <= 2


def test_small_market_is_filled_from_older_picks_instead_of_going_empty(mdb):
    rnd = random.Random(2)
    run(mdb.users.insert_many([_person(rnd, "me", "female")] + [_person(rnd, f"c{i}", "male") for i in range(3)]))
    me = run(mdb.users.find_one({"id": "me"}, {"_id": 0}))
    first = {p["id"] for p in run(picks_r.compute_daily_picks(me))}
    yesterday = (now_utc() + timedelta(hours=5) - timedelta(days=1)).date().isoformat()
    run(mdb.daily_picks.update_many({}, {"$set": {"date": yesterday}}))
    second = {p["id"] for p in run(picks_r.compute_daily_picks(me))}
    assert len(first) == 3 and second == first


def test_picks_and_profile_show_the_same_percentage_for_a_premium_viewer(mdb):
    rnd = random.Random(10)
    me = _person(rnd, "me", "female", plan="premium", plan_until=iso(now_utc() + timedelta(days=5)), verified_selfie=True)
    run(mdb.users.insert_many([me] + [_person(rnd, f"c{i}", "male", verified_selfie=True) for i in range(4)]))
    me_doc = run(mdb.users.find_one({"id": "me"}, {"_id": 0}))
    for p in run(picks_r.compute_daily_picks(me_doc)):
        detail = run(candidates_r.candidate_detail(p["id"], uid="me"))
        assert p["match_score"] == detail["match_score"]


# ---------- reciprocity ----------
def test_people_who_liked_me_rise_in_the_feed(mdb):
    _market(mdb, women=2, men=60, paid_men=0, seed=12)
    order = [c["id"] for c in run(candidates_r.candidates(uid="f0", limit=60))]
    fan = order[40]                                           # somebody far down the list
    run(mdb.saved.insert_one({"owner_id": fan, "target_id": "f0"}))
    after = [c["id"] for c in run(candidates_r.candidates(uid="f0", limit=60))]
    assert after.index(fan) < 40


def test_people_who_liked_me_are_preferred_as_daily_picks(mdb, monkeypatch):
    monkeypatch.setattr(picks_r, "PICK_JITTER", 0.0001)      # make the candidates' otherwise identical scores decisive
    rnd = random.Random(1)
    same = dict(region="Toshkent", birth_date="1995-05-15", verified_selfie=False, height_cm=178, religion="Islom",
                education="Oliy", marital_status="single", has_children=False, search_age_min=22, search_age_max=38)
    me = _person(rnd, "me", "female", **{k: v for k, v in same.items() if k in ("region", "birth_date")})
    men = [_person(rnd, f"c{i}", "male", **same) for i in range(8)]
    run(mdb.users.insert_many([me] + men))
    me_doc = run(mdb.users.find_one({"id": "me"}, {"_id": 0}))
    before = {p["id"] for p in run(picks_r.compute_daily_picks(me_doc))}
    fan = next(m["id"] for m in men if m["id"] not in before)       # somebody who would NOT have been picked
    run(mdb.daily_picks.delete_many({}))
    run(mdb.saved.insert_one({"owner_id": fan, "target_id": "me"}))
    assert fan in {p["id"] for p in run(picks_r.compute_daily_picks(me_doc))}


# ---------- bookkeeping ----------
def test_daily_cap_uses_counters_and_counts_only_stored_picks(mdb):
    rnd = random.Random(21)
    run(mdb.users.insert_many([_person(rnd, "me", "female")] + [_person(rnd, f"c{i}", "male") for i in range(5)]))
    me = run(mdb.users.find_one({"id": "me"}, {"_id": 0}))
    picked = [p["id"] for p in run(picks_r.compute_daily_picks(me))]
    day = feed_rank.tashkent_day(now_utc())
    counts = {r["candidate_id"]: r["n"] for r in run(mdb.pick_counts.find({"date": day}).to_list(50))}
    assert counts == {i: 1 for i in picked}
    run(picks_r.compute_daily_picks(me))                      # cached read: nothing counted twice
    assert {r["candidate_id"]: r["n"] for r in run(mdb.pick_counts.find({"date": day}).to_list(50))} == counts


def test_parallel_requests_show_the_stored_picks(mdb):
    rnd = random.Random(22)
    run(mdb.users.insert_many([_person(rnd, "me", "female")] + [_person(rnd, f"c{i}", "male") for i in range(10)]))
    me = run(mdb.users.find_one({"id": "me"}, {"_id": 0}))
    day = feed_rank.tashkent_day(now_utc())
    # another request already stored its picks while this one was selecting
    run(mdb.daily_picks.insert_one({"id": "p", "user_id": "me", "date": day, "candidate_ids": ["c8", "c9"]}))
    assert [p["id"] for p in run(picks_r.compute_daily_picks(me))] == ["c8", "c9"]


def test_cleanup_forgets_old_bookkeeping_but_keeps_recent_passes(mdb, monkeypatch):
    import lifecycle
    monkeypatch.setattr(lifecycle, "db", mdb, raising=False)
    now = now_utc()
    old, recent = iso(now - timedelta(days=70)), iso(now - timedelta(days=5))
    run(mdb.feed_seen.insert_many([
        {"viewer_id": "a", "target_id": "x", "count": 2, "last_shown_at": old},
        {"viewer_id": "a", "target_id": "y", "count": 2, "last_shown_at": recent},
        {"viewer_id": "a", "target_id": "z", "count": 0, "last_shown_at": old, "passed": True, "passed_at": recent},
    ]))
    old_day = (now - timedelta(days=8)).date().isoformat()
    run(mdb.users.insert_one({"id": "u", "feed_exp": {old_day: 9, now.date().isoformat(): 3}}))
    run(mdb.pick_counts.insert_many([{"date": "2000-01-01", "candidate_id": "u", "n": 1},
                                     {"date": feed_rank.tashkent_day(now), "candidate_id": "u", "n": 1}]))
    run(lifecycle._cleanup_feed_memory())
    assert {r["target_id"] for r in run(mdb.feed_seen.find().to_list(10))} == {"y", "z"}
    assert run(mdb.users.find_one({"id": "u"}))["feed_exp"] == {now.date().isoformat(): 3}
    assert run(mdb.pick_counts.count_documents({})) == 1


def test_interested_list_has_every_sender_once(mdb):
    rnd = random.Random(23)
    run(mdb.users.insert_many([_person(rnd, "me", "female"), _person(rnd, "a", "male"), _person(rnd, "b", "male")]))
    run(mdb.messages.insert_many([{"id": f"m{i}", "chat_id": "c", "from_user_id": "a", "to_user_id": "me"} for i in range(30)]))
    run(mdb.saved.insert_one({"owner_id": "b", "target_id": "me"}))
    out = run(candidates_r.interested_in_me(uid="me"))
    assert sorted(u["id"] for u in out) == ["a", "b"]


def test_supply_report_counts_who_can_be_shown_and_why_not(mdb, monkeypatch):
    """'Only 3 women, always' is a supply fact before it is a ranking fact: the
    admin report must count people with the feed's own rules and explain the gap."""
    import admin_bot

    monkeypatch.setattr(admin_bot, "db", mdb, raising=False)
    rnd = random.Random(1)
    docs = [_person(rnd, f"w{i}", "female") for i in range(3)]                       # shown
    docs += [_person(rnd, "w_nophoto", "female", photo_url="")]                      # no photo
    docs += [_person(rnd, "w_hidden", "female", hidden_profile=True)]
    docs += [_person(rnd, "w_shadow", "female", shadow_banned=True)]
    docs += [_person(rnd, "w_old", "female", last_active=iso(now_utc() - timedelta(days=90)))]  # shown, but dormant
    docs += [_person(rnd, f"m{i}", "male") for i in range(2)]
    run(mdb.users.insert_many(docs))

    rep = run(admin_bot.feed_supply_report())
    f = rep["female"]
    assert (f["onboarded"], f["visible"], f["visible_active_30d"]) == (7, 4, 3)
    assert (f["no_photo"], f["hidden"], f["shadow_banned"]) == (1, 1, 1)
    assert rep["male"]["visible"] == 2
    assert "taklif yetishmayapti" in admin_bot._supply_lines(rep)           # few women -> says so


def test_picks_widen_the_age_window_in_a_small_market(mdb):
    """A man wants 25-30; only 2 women are in that window, 6 more are 33-35. Without
    widening, his 'daily picks' are those same 2 forever. With it he rotates."""
    rnd = random.Random(3)
    year = now_utc().year
    me = _person(rnd, "m_me", "male", search_age_min=25, search_age_max=30, birth_date=f"{year - 30}-03-01")
    inside = [_person(rnd, f"in{i}", "female", birth_date=f"{year - 27}-06-01") for i in range(2)]
    outside = [_person(rnd, f"out{i}", "female", birth_date=f"{year - 34}-06-01") for i in range(6)]
    run(mdb.users.insert_many([me] + inside + outside))

    seen = set()
    for back in range(3):                                   # three consecutive days
        day = (now_utc() + timedelta(hours=5) - timedelta(days=2 - back)).date().isoformat()
        run(mdb.daily_picks.delete_many({}))
        picks = run(picks_r._select_picks(me, day))
        assert len(picks) == 3
        seen |= {p["id"] for p in picks}
        run(mdb.daily_picks.insert_one({"user_id": "m_me", "date": day, "candidate_ids": [p["id"] for p in picks]}))
    assert len(seen) > 2 and seen & {f"out{i}" for i in range(6)}   # not just the two inside the window


def _balance_reminder_setup(mdb, monkeypatch, hour_utc):
    import lifecycle
    from datetime import datetime, timezone
    monkeypatch.setattr(lifecycle, "db", mdb, raising=False)
    monkeypatch.setattr(lifecycle, "SEND_PACING_SECONDS", 0)
    fixed = datetime(2026, 12, 10, hour_utc, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(lifecycle, "now_utc", lambda: fixed)
    sent = []

    async def fake_push(uid, kind, text, link=None, marketing=False, payload=None):
        sent.append((uid, text, link, marketing))
        return True

    monkeypatch.setattr(lifecycle, "push_notif", fake_push)
    return lifecycle, sent, fixed


def test_balance_reminder_goes_to_people_with_unspent_money_once(mdb, monkeypatch):
    lifecycle, sent, fixed = _balance_reminder_setup(mdb, monkeypatch, hour_utc=8)   # 13:00 in Uzbekistan
    base = {"onboarded": True}
    run(mdb.users.insert_many([
        {"id": "rich", "balance": 121_800, **base},
        {"id": "poor", "balance": 100, **base},                              # cannot buy even a chat unlock
        {"id": "none", **base},
        {"id": "blocked", "balance": 50_000, "blocked": True, **base},
        {"id": "gone", "balance": 50_000, "telegram_unreachable": True, **base},
        {"id": "new", "balance": 50_000, "onboarded": False},
        {"id": "told", "balance": 50_000, "balance_reminder_at": iso(fixed - timedelta(days=3)), **base},
        {"id": "old", "balance": 50_000, "balance_reminder_at": iso(fixed - timedelta(days=20)), **base},
    ]))
    run(lifecycle._balance_reminder())
    assert sorted(s[0] for s in sent) == ["old", "rich"]
    assert all(s[3] for s in sent), "a balance nudge is marketing: the daily cap and prefs must apply"
    assert "121 800" in next(s[1] for s in sent if s[0] == "rich")
    run(lifecycle._balance_reminder())                                       # stamped: nobody is told twice
    assert len(sent) == 2


def test_balance_reminder_stays_quiet_at_night(mdb, monkeypatch):
    lifecycle, sent, _ = _balance_reminder_setup(mdb, monkeypatch, hour_utc=20)       # 01:00 in Uzbekistan
    run(mdb.users.insert_one({"id": "rich", "onboarded": True, "balance": 50_000}))
    run(lifecycle._balance_reminder())
    assert sent == []


def test_balance_reminder_retries_when_the_daily_cap_blocked_it(mdb, monkeypatch):
    lifecycle, sent, _ = _balance_reminder_setup(mdb, monkeypatch, hour_utc=8)

    async def capped(*a, **k):
        return False

    monkeypatch.setattr(lifecycle, "push_notif", capped)
    run(mdb.users.insert_one({"id": "rich", "onboarded": True, "balance": 50_000}))
    run(lifecycle._balance_reminder())
    assert "balance_reminder_at" not in run(mdb.users.find_one({"id": "rich"}))
