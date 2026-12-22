"""Market-only context for the private Growth card. Never changes V1 policy."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
import csv
from datetime import date
from pathlib import Path

from buy_hold_policy import (
    HYSTERESIS_POINTS,
    HYSTERESIS_SESSIONS,
    LIGHT_ENTRY_THRESHOLDS,
    completed_taiex_rows,
)

REFERENCE_PATH = Path(__file__).with_name("config") / "taiex-card-history.csv"
WINDOW = 240
MIN_REFERENCE = 1100
MIN_OVERLAP = 20


def _reference_rows(path):
    with Path(path).open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    parsed = completed_taiex_rows(rows)
    if len(rows) != len(parsed):
        raise ValueError("invalid TAIEX market-only archive")
    return parsed


def _percentile(history, value, reference_path):
    latest = history[-1]["date"]
    end = latest.replace(day=1)
    begin = end.replace(year=end.year - 5)
    result = {"referenceStatus": "insufficient"}
    try:
        # Already completed validated live sessions remain authoritative.
        archive = {r["date"]: r["close"] for r in _reference_rows(reference_path) if r["date"] <= latest}
    except (OSError, ValueError, csv.Error):
        return result
    live = {r["date"]: r["close"] for r in history}
    if not archive:
        return result
    overlap_begin, overlap_end = max(min(archive), min(live)), min(max(archive), latest)
    archive_overlap = {d for d in archive if overlap_begin <= d <= overlap_end}
    live_overlap = {d for d in live if overlap_begin <= d <= overlap_end}
    if len(live_overlap) < MIN_OVERLAP or live_overlap != archive_overlap:
        return result
    if any(abs(live[d] - archive[d]) > 0.011 for d in live_overlap):
        return {"referenceStatus": "sourceMismatch"}
    # Use the immutable archive for its full span. Validated live dates extend it;
    # this keeps month reference data identical despite overlap provider rounding.
    extended = sorted({**live, **archive}.items())
    closes = [c for _, c in extended]
    if len(extended) < WINDOW or extended[WINDOW - 1][0] > begin:
        return result
    distribution = []
    for i, (day, close) in enumerate(extended):
        if day >= end:
            break
        if i >= WINDOW - 1 and day >= begin:
            high = max(closes[i - WINDOW + 1:i + 1])
            distribution.append(round(1.0 - close / high, 12))
    if len(distribution) < MIN_REFERENCE:
        return result
    distribution.sort()
    left = bisect_left(distribution, value)
    right = bisect_right(distribution, value)
    return {
        "referenceStatus": "ready",
        "percentile": round(50.0 * (left + right) / len(distribution), 1),
        "referenceSampleCount": len(distribution),
        "referenceStart": begin.isoformat(),
        "referenceEndExclusive": end.isoformat(),
    }


def build_buy_hold_card_context(history, light, *, as_of, market_data, reference_path=REFERENCE_PATH):
    """Attach only labels/numbers; do not apply the backtest candidate as policy."""
    result = {"version": 1, "status": "unavailable"}
    if market_data.get("status") != "READY" or light.get("code") in (None, "UNAVAILABLE"):
        return result
    rows = completed_taiex_rows(history, as_of=as_of)
    if len(rows) < WINDOW:
        return result
    latest, close = rows[-1]["date"], rows[-1]["close"]
    if latest.isoformat() != light.get("signalDate"):
        return result
    expected = market_data.get("expectedLatestSessionDate")
    if expected and latest.isoformat() != expected:
        return {**result, "status": "stale", "signalDate": latest.isoformat()}
    closes = [r["close"] for r in rows]
    high = max(closes[-WINDOW:])
    result = {
        "version": 1,
        "status": "ready",
        "signalDate": latest.isoformat(),
        **_percentile(rows, round(1.0 - close / high, 12), reference_path),
    }
    if len(closes) >= WINDOW + 5:
        earlier = closes[-6]
        earlier_high = max(closes[-WINDOW - 5:-5])
        price_pp = 100.0 * (close - earlier) / earlier_high
        base_pp = 100.0 * close * (1.0 / high - 1.0 / earlier_high)
        result["fiveSession"] = {
            "indexReturnPct": round(100.0 * (close / earlier - 1.0), 2),
            "priceContributionPp": round(price_pp, 2),
            "referenceContributionPp": round(base_pp, 2),
            "drawdownChangePp": round(price_pp + base_pp, 2),
        }
    threshold = LIGHT_ENTRY_THRESHOLDS.get(light.get("code"))
    if threshold is not None:
        boundary = float(threshold) + HYSTERESIS_POINTS
        # A completed session counts only if its own rolling high was exceeded
        # by the existing policy's strict recovery boundary.
        streak = 0
        for offset in range(HYSTERESIS_SESSIONS - 1):
            i = len(closes) - offset
            if i < WINDOW or closes[i - 1] / max(closes[i - WINDOW:i]) - 1.0 <= boundary:
                break
            streak += 1
        result["recovery"] = {
            "thresholdDdPct": round(boundary * 100.0, 2),
            "targetClose": round(high * (1.0 + boundary), 2),
            "distancePct": round(max(0.0, (high * (1.0 + boundary) / close - 1.0) * 100.0), 2),
            "confirmedSessions": streak,
            "requiredSessions": HYSTERESIS_SESSIONS,
        }
    return result
