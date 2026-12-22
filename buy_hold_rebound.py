"""Read-only rebound display for the existing Growth Buy & Hold card."""
from __future__ import annotations

import csv
from pathlib import Path

from buy_hold_policy import (
    HYSTERESIS_POINTS, HYSTERESIS_SESSIONS, LIGHT_ENTRY_THRESHOLDS, LIGHT_ORDER,
    RESET_DD, RESET_SESSIONS, classify_market_light, completed_taiex_rows,
)

ARCHIVE = Path(__file__).with_name("config") / "taiex-rebound-replay.csv"
RED, ORANGE = "RED", "ORANGE"
LOOKBACK = 10
MIN_SESSIONS = 260
REQUIRE_RED = 7
CONFIRM = 2
REBOUND_PCT = 6.0
REVERT_PCT = 4.0


def _rank(code):
    return LIGHT_ORDER.index(code)


def _v1_states(closes):
    effective = "BLUE"
    downgrade = reset = 0
    for i, price in enumerate(closes):
        if i < 239:
            yield None
            continue
        dd = price / max(closes[i - 239:i + 1]) - 1.0
        raw = classify_market_light(dd)
        reset = reset + 1 if dd >= RESET_DD else 0
        if reset >= RESET_SESSIONS or _rank(raw) > _rank(effective):
            effective = raw
            downgrade = 0
        elif _rank(raw) < _rank(effective):
            boundary = LIGHT_ENTRY_THRESHOLDS[effective] + HYSTERESIS_POINTS
            downgrade = downgrade + 1 if dd > boundary else 0
            if downgrade >= HYSTERESIS_SESSIONS:
                effective = raw
                downgrade = 0
        else:
            downgrade = 0
        yield effective


def replay_red_rebound(closes, effective_lights):
    """Replays only completed sessions; no portfolio data or write effects."""
    locked = reference = None
    red_age = entry_count = exit_count = 0
    previous = None
    for i, (price, effective) in enumerate(zip(closes, effective_lights)):
        if effective != previous:
            locked = reference = None
            red_age = entry_count = exit_count = 0
        previous = effective
        if effective != RED:
            continue
        if locked is not None:
            below = round(100.0 * (price / locked - 1.0), 9) < REVERT_PCT
            exit_count = exit_count + 1 if below else 0
            if price < locked or exit_count >= CONFIRM:
                locked = reference = None
                entry_count = exit_count = 0
                red_age = 1  # today's restored red is the first session
            continue
        # Seven FULL red sessions precede two closes at least 6% above
        # the same 10-session closing low. A changed low resets confirmation.
        if red_age >= REQUIRE_RED and i >= LOOKBACK - 1:
            candidate = min(closes[i - LOOKBACK + 1:i + 1])
            if candidate != reference:
                reference = candidate
                entry_count = 0
            grew = round(100.0 * (price / candidate - 1.0), 9) >= REBOUND_PCT
            entry_count = entry_count + 1 if grew else 0
            if entry_count >= CONFIRM:
                locked = candidate
                exit_count = 0
                red_age = 0
                continue
        red_age += 1
    return {"locked": locked, "redSessions": red_age if previous == RED else 0, "confirmed": entry_count}


def _continuous_rows(live, reference_path):
    with Path(reference_path).open(encoding="utf-8", newline="") as handle:
        raw = list(csv.DictReader(handle))
    verified = completed_taiex_rows(raw)
    if not verified or len(verified) != len(raw):
        return []
    left = {row["date"]:row["close"] for row in verified if row["date"] <= live[-1]["date"]}
    right = {row["date"]:row["close"] for row in live}
    if not left:
        return []
    start = max(min(left), min(right))
    stop = min(max(left), max(right))
    a = {d for d in left if start <= d <= stop}
    b = {d for d in right if start <= d <= stop}
    if len(a) < 20 or a != b or any(abs(left[d]-right[d]) > 0.011 for d in a):
        return []
    # Current validated live observations always win.
    return sorted({**left, **right}.items())


def build_rebound_display(history, light, *, as_of, market_data, reference_path=ARCHIVE):
    """Returns a private UI override only; never changes the V1 policy."""
    if (light.get("code") != RED or market_data.get("status") != "READY"
            or market_data.get("expectedLatestSessionDate") != light.get("signalDate")):
        return {"status": "BASELINE"}
    live = completed_taiex_rows(history, as_of=as_of)
    if not live or live[-1]["date"].isoformat() != light.get("signalDate"):
        return {"status": "UNAVAILABLE"}
    try:
        joined = _continuous_rows(live, reference_path)
    except (OSError, ValueError, csv.Error):
        return {"status": "UNAVAILABLE"}
    if len(joined) < MIN_SESSIONS:
        return {"status": "UNAVAILABLE"}
    prices = [c for _, c in joined]
    states = list(_v1_states(prices))
    if states[-1] != RED:
        return {"status": "UNAVAILABLE"}
    data = replay_red_rebound(prices, states)
    result = {
        "status": "WAITING" if data["locked"] is None else "REBOUND",
        "baseCode": RED,
        "signalDate": light["signalDate"],
        "redSessions": data["redSessions"],
        "confirmations": data["confirmed"],
    }
    if data["locked"] is not None:
        result.update(displayCode=ORANGE, failbackClose=round(data["locked"] * (1 + REVERT_PCT / 100), 2))
    return result
