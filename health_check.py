"""Watch the public Growth and Skynet health contracts for stale data."""

import datetime
import hashlib
import io
import json
import os
import re
import sys
import zipfile
from urllib.parse import quote, urlencode

from service_contracts import (
    FUTURE_TIMESTAMP_TOLERANCE,
    GROWTH_BUTTON_TEXT,
    GROWTH_STALE_AFTER_HOURS,
    TAIPEI,
    parse_contract_timestamp,
)
ENDPOINTS = {
    "Growth Dashboard": "https://hanjhou2000716.github.io/tgolaf-fin-tracker/status.json",
    "Skynet Monitoring": "https://hanjhou2000716.github.io/skynet-monitoring/status.json",
}
GROWTH_URL = "https://hanjhou2000716.github.io/tgolaf-fin-tracker/"
DEFAULT_STALE_AFTER_HOURS = 18
SKYNET_SCHEMA_VERSION = 2
STATE_SCHEMA_VERSION = 2
STATE_ARTIFACT_NAME = "health-watchdog-state"
GITHUB_API = os.getenv("GITHUB_API_URL", "https://api.github.com").rstrip("/")
SKYNET_REPOSITORY = "hanjhou2000716/skynet-monitoring"
SKYNET_PUBLICATION_URL = "https://hanjhou2000716.github.io/skynet-monitoring/publication.json"
SKYNET_PUBLICATION_ARTIFACT = "skynet-publication-verification"
WAITING_UPDATE_PREFIX = "WAITING_UPDATE:"
TRANSIENT_LAG_REASONS = {"SOURCE_LAGGING", "MARKET_DATA_STALE", "CACHE_STALE"}


def default_stale_after_hours(name):
    """Return a source-specific fallback without weakening Skynet checks."""
    return GROWTH_STALE_AFTER_HOURS if "growth" in str(name).lower() else DEFAULT_STALE_AFTER_HOURS


def parse_generated_at(value):
    return parse_contract_timestamp(value).astimezone(TAIPEI)


def evaluate_status(name, payload, now):
    """Return human-readable health issues; an empty list means healthy."""
    if "skynet" in str(name).lower() and payload.get("schemaVersion") == SKYNET_SCHEMA_VERSION:
        return evaluate_skynet_v2(name, payload, now)

    issues = []
    if now.tzinfo is None:
        now = now.replace(tzinfo=TAIPEI)
    else:
        now = now.astimezone(TAIPEI)
    if payload.get("status") != "ok":
        issues.append(f"{name} status={payload.get('status', 'missing')}")

    try:
        generated_at = parse_generated_at(payload.get("generatedAt"))
        freshness = payload.get("freshness")
        freshness = freshness if isinstance(freshness, dict) else {}
        declared_stale_hours = freshness.get("staleAfterHours", payload.get("staleAfterHours"))
        if declared_stale_hours in (None, ""):
            declared_stale_hours = default_stale_after_hours(name)
        stale_hours = float(declared_stale_hours)
        if stale_hours <= 0:
            raise ValueError("staleAfterHours must be positive")
        age_hours = (now - generated_at).total_seconds() / 3600
        if generated_at - now > FUTURE_TIMESTAMP_TOLERANCE:
            issues.append(f"{name} generatedAt is in the future")
        elif age_hours > stale_hours:
            issues.append(f"{name} stale for {age_hours:.1f}h (limit {stale_hours:.0f}h)")
    except (TypeError, ValueError) as error:
        issues.append(f"{name} invalid freshness contract: {error}")

    legacy_freshness = payload.get("freshness")
    legacy_freshness = legacy_freshness if isinstance(legacy_freshness, dict) else {}
    sources = payload.get("sources", legacy_freshness.get("sources", {}))
    sources = sources if isinstance(sources, dict) else {}
    for source, state in sources.items():
        if state != "ok":
            issues.append(f"{name} source {source} is {state}")
    return issues


def _as_taipei(value):
    parsed = parse_generated_at(value)
    return parsed


def _session_deadline(market_key, session_date):
    """Derive the completion deadline for an already expected market session."""
    day = datetime.date.fromisoformat(str(session_date))
    if market_key == "taiwan":
        return datetime.datetime.combine(day, datetime.time(16, 0), TAIPEI)
    if market_key == "us":
        return datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time(7, 55), TAIPEI)
    raise ValueError(f"unknown market key {market_key!r}")


def _expected_session_deadline(market_key, market):
    value = market.get("expectedSessionDeadlineAt")
    if value not in (None, ""):
        return _as_taipei(value)
    session_date = market.get("expectedSessionDate")
    return _session_deadline(market_key, session_date) if session_date else None


def _next_update_deadline(market_key, market):
    due_value = market.get("nextDueAt")
    deadline_value = market.get("nextUpdateDeadlineAt")
    if deadline_value not in (None, ""):
        deadline = _as_taipei(deadline_value)
        if due_value in (None, ""):
            raise ValueError("nextUpdateDeadlineAt requires nextDueAt")
        due = _as_taipei(due_value)
        if not due < deadline <= due + datetime.timedelta(hours=2):
            raise ValueError("nextUpdateDeadlineAt must follow availability by at most two hours")
        return _as_taipei(due_value), deadline
    if due_value in (None, ""):
        return None, None

    due = _as_taipei(due_value)
    local_time = (due.hour, due.minute)
    if market_key == "taiwan" and local_time == (14, 30):
        buffer = datetime.timedelta(minutes=90)
    elif market_key == "us" and local_time == (6, 30):
        buffer = datetime.timedelta(minutes=85)
    else:
        raise ValueError("nextDueAt is not a recognized market availability time")
    return due, due + buffer


def _is_transient_session_lag(market_key, market, details, now):
    if not isinstance(details, dict) or details.get("status") != "stale":
        return False
    reason = str(details.get("reasonCode") or "").upper()
    if reason not in TRANSIENT_LAG_REASONS:
        return False
    expected = details.get("expectedSessionDate")
    market_expected = market.get("expectedSessionDate") if isinstance(market, dict) else None
    if not expected or expected != market_expected:
        return False
    try:
        deadline = _expected_session_deadline(market_key, market)
    except (TypeError, ValueError):
        return False
    if deadline is None or now >= deadline:
        return False

    source_results = details.get("sourceResults")
    if isinstance(source_results, dict) and source_results:
        results = [item for item in source_results.values() if isinstance(item, dict)]
        if not results or any(item.get("status") != "AVAILABLE" for item in results):
            return False
        return any(item.get("latestSessionDate") for item in results)
    # VIX currently records the selected valid source directly instead of a
    # per-provider result map; a selected lagging history is sufficient evidence.
    return bool(details.get("selectedSource"))


def evaluate_skynet_v2(name, payload, now):
    """Evaluate service liveness and each market's session freshness separately."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=TAIPEI)
    else:
        now = now.astimezone(TAIPEI)

    issues = []
    waiting_updates = []
    service = payload.get("service") if isinstance(payload.get("service"), dict) else {}
    markets = payload.get("markets") if isinstance(payload.get("markets"), dict) else {}
    calendar = payload.get("calendar") if isinstance(payload.get("calendar"), dict) else {}
    instruments = payload.get("instruments") if isinstance(payload.get("instruments"), dict) else {}

    if service.get("timeContractVersion") == 1:
        window_name = service.get("window")
        window_date = service.get("windowDate")
        if window_name in ("morning", "afternoon"):
            try:
                expected_deadline = datetime.datetime.combine(
                    datetime.date.fromisoformat(window_date),
                    datetime.time(7, 55) if window_name == "morning" else datetime.time(16, 0),
                    TAIPEI,
                )
                actual_deadline = _as_taipei(service.get("windowDeadlineAt"))
                if actual_deadline != expected_deadline:
                    raise ValueError("windowDeadlineAt does not match the declared window")
            except (TypeError, ValueError) as error:
                issues.append(f"{name} TIME_CONTRACT_INVALID: invalid service window deadline ({error})")
        elif window_name == "manual" and service.get("windowDeadlineAt") not in (None, ""):
            issues.append(f"{name} TIME_CONTRACT_INVALID: manual window must not declare a deadline")
        else:
            issues.append(f"{name} TIME_CONTRACT_INVALID: unknown service window")

    if service.get("status") not in (None, "ok") and not markets:
        issues.append(f"{name} SERVICE_DEGRADED: service status={service.get('status')}")

    generated_value = service.get("generatedAt") or payload.get("generatedAt")
    try:
        generated_at = _as_taipei(generated_value)
        age_hours = (now - generated_at).total_seconds() / 3600
        if generated_at - now > FUTURE_TIMESTAMP_TOLERANCE:
            issues.append(f"{name} TIME_CONTRACT_INVALID: generatedAt is in the future")
        elif age_hours > DEFAULT_STALE_AFTER_HOURS:
            issues.append(f"{name} SERVICE_STALE: service stale for {age_hours:.1f}h (limit 18h)")
    except (TypeError, ValueError) as error:
        issues.append(f"{name} TIME_CONTRACT_INVALID: {error}")

    # The afternoon trigger starts at 14:45 but its verified completion deadline
    # is 16:00. Do not mistake a still-running publication for a missed window.
    today = now.date().isoformat()
    actual_window_date = service.get("windowDate")
    actual_window = service.get("window")
    service_ok = service.get("status") == "ok"
    if now.hour * 60 + now.minute >= 16 * 60:
        if actual_window_date != today or actual_window != "afternoon" or not service_ok:
            issues.append(f"{name} UPDATE_WINDOW_MISSED: expected {today} afternoon update")
    elif now.hour * 60 + now.minute >= 14 * 60 + 45:
        if actual_window_date == today and actual_window == "afternoon" and service_ok:
            pass
        else:
            waiting_updates.append(
                f"{name} {WAITING_UPDATE_PREFIX} afternoon update window remains open until 16:00"
            )
    elif now.hour * 60 + now.minute >= 7 * 60 + 55:
        if actual_window_date != today or actual_window != "morning" or not service_ok:
            issues.append(f"{name} UPDATE_WINDOW_MISSED: expected {today} morning update")
    if service.get("status") not in (None, "ok") and markets:
        detailed_markets = any(
            isinstance(item, dict) and item.get("status") not in ("fresh", "market_closed")
            for item in markets.values()
        )
        if not detailed_markets:
            issues.append(f"{name} SERVICE_DEGRADED: service status={service.get('status')}")

    market_calendar_details = any(
        isinstance(item, dict) and item.get("status") == "calendar_unverified"
        for item in markets.values()
    )
    if calendar.get("status") != "verified" and not market_calendar_details:
        issues.append(f"{name} CALENDAR_UNVERIFIED: calendar status={calendar.get('status', 'missing')}")

    instrument_markets = {"^TWII": "taiwan", "006208": "taiwan", "^VIX": "us"}
    instrument_issues_by_market = set()
    waiting_markets = set()
    for symbol, details in instruments.items():
        if not isinstance(details, dict):
            continue
        market_key = instrument_markets.get(symbol, "us" if "VIX" in symbol.upper() else "taiwan")
        actual = details.get("latestSessionDate") or "—"
        expected = details.get("expectedSessionDate") or "—"
        instrument_status = details.get("status")
        reason = details.get("reasonCode") or instrument_status or "UNKNOWN"
        if instrument_status not in ("fresh", "market_closed") or actual != expected:
            market = markets.get(market_key)
            if _is_transient_session_lag(market_key, market, details, now):
                try:
                    deadline = _expected_session_deadline(market_key, market)
                    waiting_markets.add(market_key)
                    waiting_label = "Taiwan" if market_key == "taiwan" else "US"
                    waiting_updates.append(
                        f"{name} {WAITING_UPDATE_PREFIX} {waiting_label} session {expected} "
                        f"is still within its publication window until {deadline.strftime('%Y-%m-%d %H:%M')}"
                    )
                    continue
                except (TypeError, ValueError):
                    pass
            instrument_issues_by_market.add(market_key)
            attempts = details.get("sourceAttempts")
            attempts_text = f" attempts={attempts}" if isinstance(attempts, int) else ""
            if instrument_status == "calendar_unverified":
                category = "CALENDAR_UNVERIFIED"
            elif instrument_status == "unavailable":
                category = "SOURCE_UNAVAILABLE"
            else:
                category = "MARKET_DATA_STALE"
            source_results = details.get("sourceResults")
            source_summary = []
            if isinstance(source_results, dict):
                for source in ("TWSE", "Yahoo"):
                    item = source_results.get(source)
                    if not isinstance(item, dict):
                        continue
                    if item.get("status") == "UNAVAILABLE":
                        source_summary.append(
                            f"{source}=unavailable:{item.get('reasonCode') or item.get('errorType') or 'UNKNOWN'}"
                            f"({item.get('attempts', 0)} attempts)"
                        )
                    elif item.get("latestSessionDate") and item.get("latestSessionDate") != expected:
                        source_summary.append(f"{source}=lagging:{item.get('latestSessionDate')}")
            cache_status = details.get("cacheStatus")
            diagnostic = ("; " + "; ".join(source_summary) if source_summary else "")
            if cache_status:
                diagnostic += f"; cache={cache_status}"
            issues.append(
                f"{name} {'Taiwan' if market_key == 'taiwan' else 'US'} {category}: "
                f"symbol={symbol} actual={actual} expected={expected} reason={reason}{attempts_text}{diagnostic}"
            )

    for market_key, market_label in (("taiwan", "Taiwan"), ("us", "US")):
        market = markets.get(market_key)
        if not isinstance(market, dict):
            issues.append(f"{name} {market_label} SOURCE_UNAVAILABLE: market contract missing")
            continue
        status = market.get("status")
        latest = market.get("latestSessionDate")
        expected = market.get("expectedSessionDate")
        reason = market.get("reasonCode")

        # Prefer per-instrument evidence when the producer supplies it. The
        # aggregate market summary would otherwise repeat the same incident
        # without identifying which instrument is behind.
        if market_key in instrument_issues_by_market or market_key in waiting_markets:
            continue

        if status in ("fresh", "market_closed"):
            if not latest or not expected or latest != expected:
                issues.append(
                    f"{name} {market_label} MARKET_DATA_STALE: latest session {latest or 'missing'}, expected {expected or 'unknown'}"
                )
                continue
            due_value = market.get("nextDueAt")
            if due_value or market.get("nextUpdateDeadlineAt"):
                try:
                    due_at, deadline_at = _next_update_deadline(market_key, market)
                    if due_at is None or deadline_at is None:
                        continue
                    if due_at - now > FUTURE_TIMESTAMP_TOLERANCE and due_at.date() < now.date():
                        issues.append(f"{name} {market_label} TIME_CONTRACT_INVALID: nextDueAt is inconsistent")
                    elif now >= due_at and now < deadline_at:
                        waiting_updates.append(
                            f"{name} {WAITING_UPDATE_PREFIX} {market_label} next session data became available "
                            f"at {due_at.strftime('%Y-%m-%d %H:%M')}; update deadline "
                            f"{deadline_at.strftime('%H:%M')}"
                        )
                    elif now >= deadline_at:
                        issues.append(
                            f"{name} {market_label} MARKET_DATA_STALE: next expected session update deadline "
                            f"passed at {deadline_at.strftime('%Y-%m-%d %H:%M')}"
                        )
                except (TypeError, ValueError) as error:
                    issues.append(f"{name} {market_label} TIME_CONTRACT_INVALID: invalid nextDueAt ({error})")
        elif status == "calendar_unverified":
            issues.append(f"{name} {market_label} CALENDAR_UNVERIFIED: {reason or 'calendar cannot confirm session'}")
        elif status == "unavailable":
            issues.append(f"{name} {market_label} SOURCE_UNAVAILABLE: {reason or 'market source unavailable'}")
        else:
            code = "MARKET_DATA_STALE" if status == "stale" else "SOURCE_UNAVAILABLE"
            detail = reason or ("market status=" + str(status or "missing"))
            issues.append(f"{name} {market_label} {code}: {detail}")

    source_states = payload.get("sources")
    if not isinstance(source_states, dict):
        freshness = payload.get("freshness")
        freshness = freshness if isinstance(freshness, dict) else {}
        source_states = freshness.get("sources", {})
    if not isinstance(source_states, dict):
        source_states = {}
    for source, state in source_states.items():
        if state != "ok":
            relevant_market = "taiwan" if source.lower() in ("taiex", "006208") else "us"
            if relevant_market in instrument_issues_by_market:
                # The instrument issue already carries its expected date and
                # source-specific failure evidence; omit the generic alias.
                continue
            current = markets.get(relevant_market, {})
            if current.get("status") not in ("unavailable", "stale", "calendar_unverified"):
                issues.append(f"{name} SOURCE_UNAVAILABLE: source {source} is {state}")

    if payload.get("status") != "ok" and not issues and not waiting_updates:
        issues.append(f"{name} status={payload.get('status', 'missing')}")

    # Do not repeat a generic degraded status when an actionable cause is present.
    return list(dict.fromkeys([*issues, *waiting_updates]))


def fetch_status(name, url, now):
    import requests

    try:
        response = requests.get(url, timeout=15, headers={"Cache-Control": "no-cache"})
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            return [f"{name} returned invalid JSON: status is not an object"]
        issues = evaluate_status(name, payload, now)
        if (
            "skynet" in str(name).lower()
            and payload.get("schemaVersion") == SKYNET_SCHEMA_VERSION
            and any("UPDATE_WINDOW_MISSED:" in issue for issue in issues)
            and any("MARKET_DATA_STALE:" in issue for issue in issues)
        ):
            try:
                proof = _fetch_publication_mismatch(payload, now, requests)
            except (requests.RequestException, ValueError, TypeError, KeyError):
                proof = None
            if proof:
                issues = _replace_published_snapshot_incidents(issues, proof)
        recovered = recovery_evidence(name, payload, issues, now)
        generated = (payload.get("service") or {}).get("generatedAt") if (
            isinstance(payload.get("service"), dict)
        ) else None
        return HealthObservation(issues, {
            key: parse_generated_at(generated or payload.get("generatedAt")) for key in recovered
        })
    except requests.RequestException as error:
        return [f"{name} endpoint unavailable: {error}"]
    except ValueError as error:
        return [f"{name} returned invalid JSON: {error}"]


def _publication_manifest_is_consistent(payload, manifest):
    if not isinstance(payload, dict) or not isinstance(manifest, dict):
        return False
    service = payload.get("service")
    if not isinstance(service, dict):
        return False
    try:
        files = manifest.get("files")
        critical = manifest.get("criticalFiles")
        if not isinstance(files, dict) or not isinstance(critical, dict):
            return False
        if not {"index.html", "data.json", "status.json"}.issubset(critical):
            return False
        if any(files.get(name) != digest for name, digest in critical.items()):
            return False
        unsigned = dict(manifest)
        supplied_hash = unsigned.pop("contentHash", None)
        expected_hash = hashlib.sha256(json.dumps(
            unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")).hexdigest()
        return supplied_hash == expected_hash and (
            str(int(manifest.get("runId"))) == str(int(service.get("runId")))
            and str(manifest.get("sourceCommit")) == str(service.get("commit"))
            and manifest.get("windowDate") == service.get("windowDate")
            and manifest.get("window") == service.get("window")
            and str(manifest.get("publicationId", "")).endswith(
                f":{manifest.get('runId')}:{manifest.get('runAttempt')}:1"
            )
        )
    except (TypeError, ValueError):
        return False


def _verified_publication_run(now, requests_module):
    url = f"{GITHUB_API}/repos/{SKYNET_REPOSITORY}/actions/runs?branch=main&per_page=8"
    response = requests_module.get(url, timeout=12, headers={"Cache-Control": "no-cache"})
    response.raise_for_status()
    value = response.json()
    runs = value.get("workflow_runs", []) if isinstance(value, dict) else []
    for run in runs:
        if not isinstance(run, dict) or run.get("status") != "completed" or run.get("conclusion") != "success":
            continue
        if run.get("head_branch") != "main" or not str(run.get("path", "")).endswith("deploy.yml"):
            continue
        artifacts_url = f"{GITHUB_API}/repos/{SKYNET_REPOSITORY}/actions/runs/{int(run['id'])}/artifacts?per_page=100"
        artifacts_response = requests_module.get(artifacts_url, timeout=8, headers={"Cache-Control": "no-cache"})
        artifacts_response.raise_for_status()
        artifacts_payload = artifacts_response.json()
        artifacts = artifacts_payload.get("artifacts", []) if isinstance(artifacts_payload, dict) else []
        if any(
            isinstance(item, dict) and item.get("name") == SKYNET_PUBLICATION_ARTIFACT and item.get("expired") is not True
            for item in artifacts
        ):
            return run
    return None


def _expected_skynet_window(now):
    now = _taipei_time(now)
    if now.hour >= 17:
        return now.date().isoformat(), "afternoon"
    if now.hour >= 8:
        return now.date().isoformat(), "morning"
    return None, None


def publication_root_issue(payload, manifest, verified_run, now):
    """Prove a Pages publication mismatch only from a completed verified run."""
    service = payload.get("service") if isinstance(payload, dict) else None
    if not isinstance(service, dict) or not _publication_manifest_is_consistent(payload, manifest):
        return None
    expected_date, expected_window = _expected_skynet_window(now)
    if not expected_date or service.get("windowDate") == expected_date and service.get("window") == expected_window:
        return None
    if not isinstance(verified_run, dict) or verified_run.get("conclusion") != "success":
        return None
    try:
        live_identity = (int(manifest["runId"]), int(manifest["runAttempt"]))
        completed_identity = (int(verified_run["id"]), int(verified_run.get("run_attempt", 1)))
        run_started = _as_taipei(verified_run.get("run_started_at"))
        live_generated = _as_taipei(service.get("generatedAt"))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if completed_identity <= live_identity or run_started <= live_generated:
        return None
    if run_started.date().isoformat() != expected_date:
        return None
    started_window = "morning" if run_started.hour < 14 else "afternoon"
    if started_window != expected_window:
        return None
    return {
        "system": "Skynet Monitoring",
        "expectedRunId": completed_identity[0],
        "liveRunId": live_identity[0],
        "windowDate": expected_date,
        "window": expected_window,
    }


def _fetch_publication_mismatch(payload, now, requests_module):
    nonce = f"{datetime.datetime.now(datetime.timezone.utc).timestamp():.6f}"
    response = requests_module.get(
        SKYNET_PUBLICATION_URL + f"?watchdog={nonce}", timeout=10,
        headers={"Cache-Control": "no-cache, no-store", "Pragma": "no-cache"},
    )
    response.raise_for_status()
    manifest = response.json()
    if not _publication_manifest_is_consistent(payload, manifest):
        return None
    # The health check and manifest can traverse different CDN caches. Only
    # merge symptoms into a publication incident after independently reading
    # each critical public file and proving it belongs to this manifest.
    base = SKYNET_PUBLICATION_URL.rsplit("/", 1)[0].rstrip("/") + "/"
    for relative in ("index.html", "data.json", "status.json"):
        expected = manifest.get("criticalFiles", {}).get(relative)
        if not isinstance(expected, str) or manifest.get("files", {}).get(relative) != expected:
            return None
        safe_path = "/".join(quote(part, safe="") for part in relative.split("/"))
        target = base + safe_path + "?" + urlencode({"watchdog": nonce})
        live = requests_module.get(
            target, timeout=10,
            headers={"Cache-Control": "no-cache, no-store", "Pragma": "no-cache"},
        )
        live.raise_for_status()
        content = getattr(live, "content", None)
        if not isinstance(content, bytes):
            return None
        if hashlib.sha256(content).hexdigest() != expected:
            return None
        if relative == "status.json":
            try:
                if json.loads(content) != payload:
                    return None
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None
    latest_run = _verified_publication_run(now, requests_module)
    return publication_root_issue(payload, manifest, latest_run, now)


def _replace_published_snapshot_incidents(issues, proof):
    root = (
        f"Skynet Monitoring PUBLICATION_NOT_VISIBLE: expected {proof['windowDate']} {proof['window']} "
        f"publication run={proof['expectedRunId']}; live run={proof['liveRunId']}"
    )
    retained = []
    for issue in issues:
        if not issue.startswith("Skynet Monitoring "):
            retained.append(issue)
            continue
        if any(code in issue for code in ("UPDATE_WINDOW_MISSED:", "MARKET_DATA_STALE:", "SERVICE_STALE:")):
            continue
        retained.append(issue)
    return [root, *retained]


class AlertRejected(RuntimeError):
    """Telegram definitively did not accept the message."""


class AlertDeliveryUnknown(RuntimeError):
    """Telegram may have accepted the message; never retry blindly."""


def send_alert(issues):
    import requests

    token = os.getenv("TELEGRAM_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise AlertRejected("Watchdog Telegram credentials are missing")
    message = "⚠️ 資產系統資料健康告警\n\n" + "\n".join(f"• {issue}" for issue in issues)
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": message,
                "reply_markup": {"inline_keyboard": [[{"text": GROWTH_BUTTON_TEXT, "web_app": {"url": GROWTH_URL}}]]},
            },
            timeout=15,
        )
    except requests.RequestException as error:
        raise AlertDeliveryUnknown(f"Watchdog Telegram transport failed: {type(error).__name__}") from None
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and body.get("ok") is False and response.status_code < 500:
        raise AlertRejected(f"Watchdog Telegram rejected delivery: HTTP {response.status_code}")
    receipt = body.get("result") if isinstance(body, dict) else None
    message_id = receipt.get("message_id") if isinstance(receipt, dict) else None
    if (not 200 <= response.status_code < 300 or not isinstance(body, dict) or body.get("ok") is not True
            or type(message_id) is not int or message_id <= 0):
        raise AlertDeliveryUnknown(f"Watchdog Telegram receipt unconfirmed: HTTP {response.status_code}")


def _taipei_time(value):
    if value.tzinfo is None:
        return value.replace(tzinfo=TAIPEI)
    return value.astimezone(TAIPEI)


def incident_key(issue):
    """Create a stable, non-financial incident identity from a watchdog issue."""
    text = str(issue)
    system = next((name for name in ENDPOINTS if text.startswith(name + " ")), "Unknown system")
    detail = text[len(system):].strip()
    market = "service"
    match = re.match(r"^(Taiwan|US)\s+([A-Z][A-Z0-9_]*):", detail)
    if match:
        market = "taiwan" if match.group(1) == "Taiwan" else "us"
        category = match.group(2)
    else:
        match = re.match(r"^([A-Z][A-Z0-9_]*):", detail)
        if match:
            category = match.group(1)
        elif detail.startswith("stale for "):
            category = "SERVICE_STALE"
        elif detail.startswith("status="):
            category = "STATUS_DEGRADED"
        elif detail.startswith("source "):
            category = "SOURCE_UNAVAILABLE"
            source_match = re.match(r"source\s+([^\s]+)", detail)
            market = source_match.group(1).lower() if source_match else "service"
        elif detail.startswith("endpoint unavailable"):
            category = "ENDPOINT_UNAVAILABLE"
        elif detail.startswith("returned invalid JSON"):
            category = "INVALID_RESPONSE"
        elif detail.startswith("invalid freshness contract"):
            category = "INVALID_CONTRACT"
        else:
            category = "HEALTH_CONTRACT"
    # The update-window miss and stale service describe the same service outage.
    if category in ("SERVICE_STALE", "UPDATE_WINDOW_MISSED"):
        category = "SERVICE_AVAILABILITY"
    symbol = re.search(r"\bsymbol=([A-Za-z0-9^.=\-]+)", detail)
    if symbol and category in {"SOURCE_UNAVAILABLE", "MARKET_DATA_STALE", "CALENDAR_UNVERIFIED"}:
        return "|".join((system, "INSTRUMENT_DATA", market, symbol.group(1).upper()))
    return "|".join((system, category, market))


class HealthObservation(list):
    def __init__(self, issues, recovered):
        super().__init__(issues)
        self.recovered = recovered


def recovery_evidence(name, payload, issues, now):
    """Absence of a symptom isn't a positive recovery observation."""
    if not isinstance(payload, dict):
        return set()
    if name != "Skynet Monitoring":
        sources = payload.get("sources")
        if not issues and payload.get("status") == "ok" and isinstance(sources, dict) and sources:
            return {(name, "service"), *((name, source.lower()) for source, status in sources.items() if status == "ok")}
        return set()
    service = payload.get("service") or {}
    calendar = payload.get("calendar") or {}
    markets = payload.get("markets") or {}
    instruments = payload.get("instruments") or {}
    if (payload.get("schemaVersion") != SKYNET_SCHEMA_VERSION
            or not all(isinstance(part, dict) for part in (service, calendar, markets, instruments))
            or service.get("status") != "ok" or calendar.get("status") != "verified"
            or service.get("window") not in {"morning", "afternoon"}
            or service.get("windowDate") != _taipei_time(now).date().isoformat()
            or any(any(code in issue for code in (
                WAITING_UPDATE_PREFIX, "TIME_CONTRACT_INVALID", "UPDATE_WINDOW_MISSED",
                "SERVICE_STALE", "PUBLICATION_NOT_VISIBLE", "CALENDAR_UNVERIFIED",
            )) for issue in issues)):
        return set()

    def fresh(record):
        return (isinstance(record, dict) and record.get("status") == "fresh"
                and _session_value(record.get("latestSessionDate"))
                and record.get("latestSessionDate") == record.get("expectedSessionDate"))

    recovered = set()
    for symbol, instrument in instruments.items():
        market = "us" if "VIX" in symbol.upper() else "taiwan"
        market_record = markets.get(market)
        if (fresh(instrument) and isinstance(market_record, dict)
                and market_record.get("status") in {"fresh", "stale", "unavailable"}
                and market_record.get("expectedSessionDate") == instrument.get("expectedSessionDate")):
            recovered.add((name, market, symbol.upper()))
    for market, symbols in {"taiwan": ("^TWII", "006208"), "us": ("^VIX",)}.items():
        if fresh(markets.get(market)) and all((name, market, symbol) in recovered for symbol in symbols):
            recovered.add((name, market))
    if not issues and all((name, market) in recovered for market in ("taiwan", "us")):
        recovered.add((name, "service"))
    return recovered


def _session_value(value):
    try:
        return datetime.date.fromisoformat(value).isoformat() if isinstance(value, str) else None
    except ValueError:
        return None


def normalize_incident_state(value):
    """Migrate valid legacy state; never turn damaged state into a fresh install."""
    if not isinstance(value, dict) or value.get("schemaVersion") not in (1, STATE_SCHEMA_VERSION):
        raise ValueError("unsupported incident state schema")
    active = value.get("active")
    if not isinstance(active, dict):
        raise ValueError("incident state has no active map")
    clean = {}
    for key, record in active.items():
        if not isinstance(key, str) or not isinstance(record, dict):
            raise ValueError("invalid incident record")
        first_seen = parse_generated_at(record.get("firstSeenAt")).isoformat()
        last_alert = record.get("lastAlertAt")
        delivery = record.get("delivery", "SENT" if value["schemaVersion"] == 1 else None)
        rank = record.get("alertRank", 1 if last_alert else 0)
        if (delivery not in {"SENT", "REJECTED", "DELIVERY_UNKNOWN", "PENDING"}
                or type(rank) is not int or not 0 <= rank <= 3
                or (delivery == "SENT" and not last_alert)
                or (record.get("alertActual") is not None and not _session_value(record["alertActual"]))):
            raise ValueError("invalid incident delivery state")
        clean[key] = {
            "firstSeenAt": first_seen,
            "lastAlertAt": parse_generated_at(last_alert).isoformat() if last_alert else None,
            "delivery": delivery, "alertRank": rank, "alertActual": record.get("alertActual"),
        }
    # V1 did not retain symbols. Only seed the three independently verified
    # members of the 12/02 production incident (run 46828478157/artifact 15578244738).
    # Do not use a market-wide wildcard that could hide a newly failing symbol.
    if value["schemaVersion"] == 1:
        for market, symbols in {"taiwan": ("^TWII", "006208"), "us": ("^VIX",)}.items():
            key = f"Skynet Monitoring|SOURCE_UNAVAILABLE|{market}"
            prior = clean.get(key)
            if (prior and prior["firstSeenAt"] == "2026-11-13T01:36:30.617423+08:00"
                    and prior["lastAlertAt"]
                    and parse_generated_at(prior["lastAlertAt"]) >= parse_generated_at("2026-12-02T14:55:59.674153+08:00")):
                for symbol in symbols:
                    clean[f"Skynet Monitoring|INSTRUMENT_DATA|{market}|{symbol}"] = dict(prior)
                del clean[key]
    return {"schemaVersion": STATE_SCHEMA_VERSION, "active": clean}


def _impact(issue):
    reason = re.search(r"\breason=([A-Z0-9_]+)", issue)
    reason = reason.group(1) if reason else ""
    dates = re.search(r"\bactual=(\S+) expected=(\S+)", issue)
    actual, expected = (_session_value(part) for part in dates.groups()) if dates else (None, None)
    if re.search(r"(?:TWSE|Yahoo)=unavailable:", issue) or reason in {"PRICE_CONFLICT", "SOURCE_CONFLICT"}:
        return 3, actual
    if reason == "HISTORY_SESSION_GAP":
        return 1, actual
    return (2 if actual and expected and actual < expected else 1), actual


def alert_plan(issues, state, now, *, recovered=()):
    """Plan one delivery per instrument incident, plus evidence-based escalation."""
    now = _taipei_time(now)
    previous = normalize_incident_state(state)["active"]
    grouped = {}
    due = {}
    for issue in issues:
        key = incident_key(issue)
        grouped.setdefault(key, [])
        if str(issue) not in grouped[key]:
            grouped[key].append(str(issue))
    current = {
        key: messages[0] if len(messages) == 1 else messages[0] + "\n" + "\n".join(
            f"  - {message}" for message in messages[1:]
        )
        for key, messages in grouped.items()
    }
    next_state = dict(previous)
    for key in previous.keys() - current.keys():
        parts = key.split("|")
        scope = (parts[0], *parts[2:])
        if len(parts) >= 3 and scope in recovered:
            if isinstance(recovered, dict) and recovered[scope] <= parse_generated_at(previous[key]["firstSeenAt"]):
                continue
            next_state.pop(key, None)
    for key, issue in current.items():
        prior = previous.get(key)
        rank, actual = _impact(issue)
        if not prior:
            prior = {"firstSeenAt": now.isoformat(), "lastAlertAt": None, "delivery": "PENDING",
                     "alertRank": 0, "alertActual": None}
        instrument = "|INSTRUMENT_DATA|" in key
        regressed = actual and prior["alertActual"] and actual < prior["alertActual"]
        should_send = (
            prior["delivery"] in {"PENDING", "REJECTED"}
            or (instrument and (rank > prior["alertRank"] or regressed))
        )
        next_state[key] = prior
        if should_send:
            due[key] = issue
    return list(due.values()), {"schemaVersion": STATE_SCHEMA_VERSION, "active": next_state}


def _github_headers(token):
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _artifact_order(artifact):
    return artifact.get("created_at", ""), artifact.get("id", 0)


def load_incident_state(state_path=None, environ=None):
    """Read the newest trustworthy state or fail visibly without sending."""
    environ = os.environ if environ is None else environ
    state_path = state_path or environ.get("HEALTH_WATCHDOG_STATE_FILE")
    token = environ.get("GITHUB_TOKEN")
    repository = environ.get("GITHUB_REPOSITORY")
    current_run = environ.get("GITHUB_RUN_ID")
    if token and repository and current_run:
        import requests

        headers = _github_headers(token)
        workflow_url = f"{GITHUB_API}/repos/{repository}/actions/workflows/health-watchdog.yml/runs"
        try:
            response = requests.get(
                workflow_url,
                headers=headers,
                params={"branch": "main", "status": "completed", "per_page": 50},
                timeout=15,
            )
            response.raise_for_status()
            runs = response.json()["workflow_runs"]
            if not isinstance(runs, list):
                raise ValueError("invalid workflow run list")
            # GitHub records workflow validation failures as push runs even
            # when this workflow has no push trigger. They cannot have sent
            # a Watchdog alert and must not hide the last trusted state.
            prior_runs = [
                run for run in runs
                if run.get("event") in {"schedule", "repository_dispatch", "workflow_dispatch"}
                and str(run["id"]) != str(current_run)
            ]
            checkpoint = STATE_ARTIFACT_NAME + "-intent"
            newest = None
            guard = None
            for run in [{"id": current_run}, *sorted(prior_runs, key=lambda value: value.get("updated_at", ""), reverse=True)]:
                is_current = str(run["id"]) == str(current_run)
                artifacts_response = requests.get(
                    f"{GITHUB_API}/repos/{repository}/actions/runs/{run['id']}/artifacts",
                    headers=headers,
                    timeout=15,
                )
                artifacts_response.raise_for_status()
                artifacts = artifacts_response.json()["artifacts"]
                candidates = [item for item in artifacts if not item.get("expired")
                              and re.fullmatch(r"health-watchdog-state(?:-intent)?(?:-\d+)?",
                                               str(item.get("name", "")))]
                def attempt_order(item):
                    suffix = re.search(r"-(\d+)$", item["name"])
                    return (int(suffix.group(1)) if suffix else 0,
                            not item["name"].startswith(checkpoint), *_artifact_order(item))

                artifact = max(candidates, key=attempt_order, default=None)
                if not artifact:
                    if is_current:
                        continue
                    jobs = requests.get(
                        f"{GITHUB_API}/repos/{repository}/actions/runs/{run['id']}/jobs",
                        headers=headers, timeout=15,
                    )
                    jobs.raise_for_status()
                    steps = [step for job in jobs.json()["jobs"] for step in job.get("steps", [])]
                    checkpoint_steps = [step for step in steps
                                        if step.get("name") == "Persist delivery checkpoint before Telegram"]
                    verified_legacy_dry_run = (
                        run.get("event") == "workflow_dispatch"
                        and any(step.get("name") == "Save non-sensitive incident state"
                                and step.get("conclusion") == "skipped" for step in steps)
                        and any(step.get("name") == "Check Growth and Skynet freshness"
                                and step.get("conclusion") == "success" for step in steps)
                    )
                    if ((not checkpoint_steps and not verified_legacy_dry_run)
                            or any(step.get("conclusion") == "success" for step in checkpoint_steps)):
                        raise ValueError("watchdog state artifact missing")
                    continue
                if newest is None or _artifact_order(artifact) > _artifact_order(newest):
                    newest = artifact
                    suffix = re.search(r"-(\d+)$", artifact["name"])
                    guard = next((item for item in candidates
                                  if suffix and item["name"] == f"{checkpoint}-{suffix.group(1)}"
                                  and item is not artifact), None)
                if is_current:
                    continue
                break
            if newest:
                try:
                    return _read_state_artifact(requests, newest, headers)
                except Exception as error:
                    if not guard:
                        raise
                    print(f"WATCHDOG_STATE_CHECKPOINT_FALLBACK: {type(error).__name__}")
                    return _read_state_artifact(requests, guard, headers)
        except Exception as error:
            raise RuntimeError(f"WATCHDOG_STATE_UNAVAILABLE: {type(error).__name__}") from None
        if runs:
            raise RuntimeError("WATCHDOG_STATE_UNAVAILABLE: no usable prior artifact")
    elif any((token, repository, current_run)):
        raise RuntimeError("WATCHDOG_STATE_UNAVAILABLE: incomplete GitHub configuration")
    if state_path and os.path.isfile(state_path):
        try:
            with open(state_path, encoding="utf-8") as file:
                return normalize_incident_state(json.load(file))
        except (OSError, ValueError):
            raise RuntimeError("WATCHDOG_STATE_UNAVAILABLE: local state invalid") from None
    return {"schemaVersion": STATE_SCHEMA_VERSION, "active": {}}


def _read_state_artifact(requests, artifact, headers):
    archive = requests.get(artifact["archive_download_url"], headers=headers, timeout=30)
    archive.raise_for_status()
    digest = artifact.get("digest")
    if digest and digest != "sha256:" + hashlib.sha256(archive.content).hexdigest():
        raise ValueError("incident state artifact digest mismatch")
    with zipfile.ZipFile(io.BytesIO(archive.content)) as bundle:
        members = [name for name in bundle.namelist() if name.rsplit("/", 1)[-1] == "health-watchdog-state.json"]
        if len(members) != 1:
            raise ValueError("incident state artifact must contain exactly one state file")
        return normalize_incident_state(json.loads(bundle.read(members[0]).decode("utf-8")))


def save_incident_state(state, state_path=None):
    state_path = state_path or os.getenv("HEALTH_WATCHDOG_STATE_FILE")
    if not state_path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(state_path)), exist_ok=True)
    temporary = state_path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as file:
        json.dump(normalize_incident_state(state), file, ensure_ascii=False, sort_keys=True)
    os.replace(temporary, state_path)


def deliver_intent(path):
    with open(path, encoding="utf-8") as file:
        intent = json.load(file)
    due = intent["issues"]
    if not due:
        return
    with open(os.environ["HEALTH_WATCHDOG_STATE_FILE"], encoding="utf-8") as file:
        state = normalize_incident_state(json.load(file))
    keys = [incident_key(issue) for issue in due]
    if any(state["active"].get(key, {}).get("delivery") != "DELIVERY_UNKNOWN" for key in keys):
        raise RuntimeError("WATCHDOG_INTENT_MISMATCH")
    try:
        send_alert(due)
    except AlertRejected:
        for key in keys:
            state["active"][key]["delivery"] = "REJECTED"
        save_incident_state(state)
        raise
    for key in keys:
        state["active"][key].update(delivery="SENT", lastAlertAt=intent["time"])
    save_incident_state(state)


def main(dry_run=None, now=None):
    if dry_run is None:
        dry_run = os.getenv("HEALTH_CHECK_DRY_RUN", "").strip().lower() in ("1", "true", "yes")
    now = _taipei_time(now or datetime.datetime.now(TAIPEI))
    issues = []
    recovered = {}
    for name, url in ENDPOINTS.items():
        observation = fetch_status(name, url, now)
        issues.extend(observation)
        recovered.update(getattr(observation, "recovered", {}))
    waiting = [issue for issue in issues if f" {WAITING_UPDATE_PREFIX}" in issue]
    issues = [issue for issue in issues if f" {WAITING_UPDATE_PREFIX}" not in issue]
    if waiting:
        print("Health watchdog: waiting for the current publication window:\n" + "\n".join(waiting))
    if issues:
        print("Health watchdog found issues:\n" + "\n".join(issues))
    if dry_run:
        print("Dry run: Telegram notification suppressed")
        return 0

    state = load_incident_state()
    due_issues, next_state = alert_plan(issues, state, now, recovered=recovered)
    intent_path = os.getenv("HEALTH_WATCHDOG_INTENT_FILE")
    if due_issues and not intent_path:
        raise RuntimeError("WATCHDOG_INTENT_PATH_MISSING")
    if due_issues:
        print(f"Telegram alert planned for {len(due_issues)} new or worsened incident(s)")
        for issue in due_issues:
            rank, actual = _impact(issue)
            record = next_state["active"][incident_key(issue)]
            record.update(
                delivery="DELIVERY_UNKNOWN", alertRank=max(rank, record["alertRank"]),
                alertActual=actual or record["alertActual"],
            )
    elif issues:
        print("Telegram suppressed; no new or worsened incident")
    due_keys = {incident_key(issue) for issue in due_issues}
    unresolved_delivery = sum(record["delivery"] == "DELIVERY_UNKNOWN" for key, record in next_state["active"].items()
                              if key not in due_keys)
    if unresolved_delivery:
        print(f"WATCHDOG_DELIVERY_UNKNOWN: {unresolved_delivery} prior incident(s) held from automatic resend")
    save_incident_state(next_state)
    if intent_path:
        with open(intent_path, "w", encoding="utf-8") as file:
            json.dump({"time": now.isoformat(), "issues": due_issues}, file)
    # A healthy watchdog execution may correctly observe an unhealthy data
    # source. Keep that incident in Telegram/state; fail the job only when
    # evaluation, notification, or state persistence itself raises.
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--deliver"]:
        deliver_intent(os.environ["HEALTH_WATCHDOG_INTENT_FILE"])
    else:
        sys.exit(main())
