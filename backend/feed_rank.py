"""Feed ranking helpers: variety without randomness that feels broken.

Why this exists (see docs / PR): the old feed put every boosted profile above
everyone else, added the same freshness/trust bonus for every viewer and kept
no memory of what a viewer had already seen. Premium buyers carry a boost for
their whole plan, so every woman's first screen was the same few paying men,
and the "daily picks" repeated day after day. The helpers below are pure
functions (no DB) so the rules can be unit-tested on their own:

  * seeded_gumbel  - per-(viewer, candidate, day) noise that turns the score
    order into a weighted draw: stable within a day (pages don't reshuffle),
    different between viewers and days.
  * exposure_penalty - profiles that were shown far more than the median over
    the last days sink a little, so attention is shared out.
  * seen_penalty   - something shown again and again without any action sinks.
  * merge_boost_slots - boosted profiles get a bounded number of slots
    instead of the whole top of the list.
"""
from __future__ import annotations

import hashlib
import math
from datetime import date, timedelta
from typing import Callable, Iterable, Optional, Sequence, TypeVar

T = TypeVar("T")

JITTER_POINTS = 6.0          # +/- points added to the 0-100 score
GUMBEL_SCALE = 5.0           # score points per "e-fold" of showing probability
EXPOSURE_WINDOW_DAYS = 3
EXPOSURE_MAX_PENALTY = 10.0
SEEN_STEP = 3.0              # points per repeat after the first showing
SEEN_MAX_PENALTY = 12.0
BOOST_FIRST_SLOT = 1         # 0-based index of the first boosted card
BOOST_EVERY = 6              # one boosted card in every 6
PASS_HIDE_DAYS = 30
RECIPROCITY_BONUS = 10.0     # someone who already liked the viewer: more likely to become a match


def seeded_jitter(viewer_id: str, candidate_id: str, day: str, amplitude: float = JITTER_POINTS) -> float:
    """Deterministic value in [-amplitude, +amplitude]."""
    h = hashlib.md5(f"{viewer_id}|{candidate_id}|{day}".encode()).digest()
    unit = int.from_bytes(h[:4], "big") / 0xFFFFFFFF      # 0..1
    return (unit * 2 - 1) * amplitude


def seeded_gumbel(viewer_id: str, candidate_id: str, day: str, scale: float = GUMBEL_SCALE) -> float:
    """Deterministic Gumbel noise. Ranking by score + Gumbel noise is the same
    as drawing people with probability proportional to exp(score / scale): a
    clearly better fit is shown first more often, but not to everybody - so
    one standout profile no longer takes the first card on every screen."""
    h = hashlib.md5(f"g|{viewer_id}|{candidate_id}|{day}".encode()).digest()
    u = (int.from_bytes(h[:6], "big") + 0.5) / float(1 << 48)      # strictly inside (0, 1)
    return -scale * math.log(-math.log(u))


def exposure_key(day: str) -> str:
    return f"feed_exp.{day}"


def recent_exposure(user_doc: dict, today: date, days: int = EXPOSURE_WINDOW_DAYS) -> int:
    """How often this profile was shown to anybody on each of the `days` days
    BEFORE today. Today's counter is deliberately left out: it changes with
    every page a viewer loads, which would reshuffle the feed between page 1
    and page 2 of the same scroll."""
    bucket = user_doc.get("feed_exp") or {}
    if not isinstance(bucket, dict):
        return 0
    total = 0
    for i in range(1, days + 1):
        total += int(bucket.get((today - timedelta(days=i)).isoformat(), 0) or 0)
    return total


def median(values: Sequence[float]) -> float:
    vals = sorted(values)
    if not vals:
        return 0.0
    mid = len(vals) // 2
    return float(vals[mid]) if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2.0


def exposure_penalty(exposure: int, median_exposure: float) -> float:
    """0 for anyone at or under the median; up to EXPOSURE_MAX_PENALTY for the
    most over-shown. Relative to the median so it works for 30 users or 30k."""
    if exposure <= median_exposure:
        return 0.0
    over = (exposure - median_exposure) / max(median_exposure, 5.0)
    return min(EXPOSURE_MAX_PENALTY, over * 4.0)


def seen_penalty(times_shown: int) -> float:
    if times_shown <= 1:
        return 0.0
    return min(SEEN_MAX_PENALTY, SEEN_STEP * (times_shown - 1))


def is_boosted(user_doc: dict, now_iso: str) -> bool:
    until = user_doc.get("boost_until") or ""
    return bool(until) and until > now_iso


def merge_boost_slots(
    organic: Sequence[T],
    boosted: Sequence[T],
    key: Callable[[T], str],
    first: int = BOOST_FIRST_SLOT,
    every: int = BOOST_EVERY,
) -> list[T]:
    """Interleave: `organic` is everybody in merit order, `boosted` the boosted
    subset in merit order. Slots at first, first+every, ... take the next
    boosted profile not shown yet; all other places take the next organic one.
    A boosted profile also competes organically, so a boost never makes
    someone rank *lower* than no boost."""
    out: list[T] = []
    used: set[str] = set()
    oi = bi = 0
    total = len({key(x) for x in organic} | {key(x) for x in boosted})
    while len(out) < total:
        pos = len(out)
        slot = pos >= first and (pos - first) % every == 0
        picked: Optional[T] = None
        if slot:
            while bi < len(boosted) and key(boosted[bi]) in used:
                bi += 1
            if bi < len(boosted):
                picked = boosted[bi]
        if picked is None:
            while oi < len(organic) and key(organic[oi]) in used:
                oi += 1
            if oi < len(organic):
                picked = organic[oi]
        if picked is None:      # organic exhausted, only unseen boosted remain
            while bi < len(boosted) and key(boosted[bi]) in used:
                bi += 1
            if bi >= len(boosted):
                break
            picked = boosted[bi]
        used.add(key(picked))
        out.append(picked)
    return out


def tashkent_day(now) -> str:
    """Calendar day in Uzbekistan (UTC+5): the day users actually live in."""
    return (now + timedelta(hours=5)).date().isoformat()


def distinct(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for i in items:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out
