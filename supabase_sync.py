"""Upload the private snapshot to Supabase without exposing service credentials."""

import json
import hashlib
import math
import os
import re
from collections import Counter
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import requests
from ledger import transaction_payload
from transaction_schema import Action


class TransactionSyncResult(str):
    """String-compatible sync result with row-level quarantine details.

    Existing callers historically compared the return value with strings such
    as ``"uploaded"``.  Keeping this as a ``str`` subclass preserves that
    contract while allowing the pipeline to expose immutable conflicts as
    ingestion health details instead of aborting the whole build.
    """

    def __new__(cls, status: str, *, conflicts=(), replays=(), derived_price_replays=(), conflict_report=(), conflict_summary=None, uploaded=0, unchanged=0):
        instance = super().__new__(cls, status)
        instance.status = status
        instance.conflicts = tuple(conflicts)
        instance.replays = tuple(replays)
        instance.derived_price_replays = tuple(derived_price_replays)
        instance.conflict_report = tuple(conflict_report)
        instance.conflict_summary = dict(conflict_summary or {})
        instance.uploaded = int(uploaded)
        instance.unchanged = int(unchanged)
        return instance


_FINGERPRINT_KEYS = (
    "submitted_at", "transaction_date", "asset_type", "symbol", "action",
    "quantity", "unit", "currency", "price", "reversal_of",
)
_CORE_KEYS = (
    "transaction_date", "asset_type", "symbol", "action", "quantity",
    "unit", "currency", "price", "reversal_of",
)
_METADATA_KEYS = (
    "submitted_at", "submitter_email", "approved", "source_row_id",
    "compatibility_used", "reconciliation_delta", "source_fingerprint",
    "source_fingerprint_version",
)
_LEGACY_MARKERS = frozenset({
    "legacy_target_from_price_field",
    "legacy_mixed_form_row",
})
_FINGERPRINT_VERSION = "2"

_REQUIRED_INVENTORY_BUCKETS = frozenset({
    "台股", "美股", "基金", "現金_TWD", "現金_USD", "質押負債", "質押利率", "擔保品",
})


def _inventory_has_value(inventory: dict) -> bool:
    """Return whether a snapshot contains any positive portfolio state.

    A private snapshot with an empty inventory is not a recoverable LKG.  This
    deliberately ignores history arrays and metadata so a stale/empty payload
    cannot be mistaken for a valid portfolio merely because it has a schema.
    """
    # Debt and pledge-rate metadata are not assets.  Treating either as a
    # positive value would make a zero-portfolio snapshot look recoverable.
    asset_buckets = {"台股", "美股", "基金", "現金_TWD", "現金_USD", "擔保品"}
    for bucket in asset_buckets:
        values = inventory.get(bucket, {})
        candidates = list(values.values()) if isinstance(values, dict) else [values]
        for value in candidates:
            try:
                if float(value) > 0:
                    return True
            except (TypeError, ValueError):
                continue
    return False


def _valid_private_snapshot_payload(payload: dict, *, allow_incomplete_ingestion=False) -> bool:
    """Validate the minimum safety contract for LKG and snapshot writes."""
    if not isinstance(payload, dict):
        return False
    status = str(payload.get("status") or "").strip().lower()
    if status != "ok":
        return False
    inventory = payload.get("portfolio", {}).get("inventory") if isinstance(payload.get("portfolio"), dict) else None
    if inventory is None:
        inventory = payload.get("inventory")
    if not isinstance(inventory, dict) or not _REQUIRED_INVENTORY_BUCKETS.issubset(inventory):
        return False
    portfolio = payload.get("portfolio") if isinstance(payload.get("portfolio"), dict) else {}
    ingestion = portfolio.get("transactionIngestion")
    ingestion_health = ingestion.get("ingestionHealth") if isinstance(ingestion, dict) else None
    if (
        not allow_incomplete_ingestion
        and isinstance(ingestion_health, dict)
        and str(ingestion_health.get("status", "")).upper() == "DEGRADED"
    ):
        return False
    total_asset = portfolio.get("totalAsset")
    if total_asset is not None:
        try:
            if float(total_asset) <= 0:
                return False
        except (TypeError, ValueError):
            return False
    return _inventory_has_value(inventory)


def _read_complete_transaction_ledger(client, url, headers, *, page_size=1000):
    """Read the full immutable ledger or fail closed on an incomplete page set."""
    rows = []
    seen_ids = set()
    expected_total = None
    offset = 0
    for _ in range(10000):
        response = client.get(
            url,
            headers={
                **headers,
                "Range-Unit": "items",
                "Range": f"{offset}-{offset + page_size - 1}",
                "Prefer": "count=exact",
            },
            params={
                "user_id": f"eq.{os.getenv('SUPABASE_USER_ID', '').strip()}",
                "select": "transaction_id,source_row_id,payload",
                "order": "transaction_id.asc",
            },
            timeout=20,
        )
        response.raise_for_status()
        page = response.json()
        if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
            raise ValueError("Supabase transaction ledger response is malformed")
        content_range = getattr(response, "headers", {}).get("Content-Range", "")
        if str(content_range).strip() == "*/0":
            if offset != 0 or page:
                raise ValueError("Supabase transaction ledger empty range is inconsistent")
            return rows
        match = re.fullmatch(r"(\d+)-(\d+)/(\d+|\*)", str(content_range).strip())
        if match:
            start, end, total = match.groups()
            start, end = int(start), int(end)
            if start != offset or end - start + 1 != len(page):
                raise ValueError("Supabase transaction ledger page is incomplete")
            if total != "*":
                total = int(total)
                if expected_total is None:
                    expected_total = total
                elif expected_total != total:
                    raise RuntimeError("Supabase transaction ledger changed during preflight")
        elif content_range:
            raise ValueError("Supabase transaction ledger range is malformed")

        for row in page:
            transaction_id = str(row.get("transaction_id") or "")
            if not transaction_id or transaction_id in seen_ids:
                raise ValueError("Supabase transaction ledger contains a missing or duplicate identity")
            seen_ids.add(transaction_id)
        rows.extend(page)
        offset += len(page)
        if expected_total is not None:
            if offset >= expected_total:
                if offset != expected_total:
                    raise ValueError("Supabase transaction ledger exceeded its reported row count")
                return rows
            if not page:
                raise ValueError("Supabase transaction ledger ended before its reported row count")
        elif len(page) < page_size:
            return rows
    raise RuntimeError("Supabase transaction ledger exceeded the safe pagination limit")


def _is_derived_price(payload: dict) -> bool:
    """Return whether price was supplied by settlement quote enrichment.

    Legacy mixed-form BUY/SELL rows are emitted without a成交價 and enriched
    later, while retaining their compatibility marker. A price-bearing row
    with that marker is therefore derived by construction; explicit price
    rows use a different parser path and do not receive this marker.
    """
    marker = _marker_class(payload.get("compatibility_used"))
    if marker == "settlement_quote_estimate":
        return True
    return (
        marker == "legacy_mixed_form_row"
        and _canonical_action(payload.get("action")) in {"BUY", "SELL"}
        and payload.get("price") not in (None, "")
    )


def _price_provenance(payload: dict) -> str:
    """Return a non-sensitive price provenance category for diagnostics."""
    if payload.get("price") in (None, ""):
        return "missing"
    return "derived" if _is_derived_price(payload) else "explicit"


def _marker_class(value) -> str:
    """Return a non-sensitive compatibility category for diagnostics."""
    marker = str(value or "").strip().lower()
    if not marker:
        return "none"
    if marker.startswith("settlement_quote_estimate:"):
        return "settlement_quote_estimate"
    if marker.startswith("settlement_quote_pending:"):
        return "settlement_quote_pending"
    if marker in _LEGACY_MARKERS:
        return marker
    return "other"


def _canonical_action(value) -> str:
    """Map current and legacy action labels to one comparison value."""
    text = str(value or "").strip().upper()
    if text in {"BUY", "買入"} or "買入" in text:
        return "BUY"
    if text in {"SELL", "賣出"} or "賣出" in text:
        return "SELL"
    return text


def _action_class(value) -> str:
    """Return a non-sensitive action category for conflict forensics."""
    canonical = _canonical_action(value)
    if canonical in {"BUY", "SELL"}:
        return canonical
    text = str(value or "").strip().upper()
    if "SET_BALANCE" in text or any(token in text for token in ("取代", "覆蓋", "更新")):
        return "SET_BALANCE"
    if "DEPOSIT" in text or "存入" in text:
        return "DEPOSIT"
    if "WITHDRAWAL" in text or "提領" in text:
        return "WITHDRAWAL"
    if "BORROW" in text or "借款" in text:
        return "BORROW"
    if "REPAY" in text or "還款" in text:
        return "REPAY"
    return canonical or "UNKNOWN"


def _normalise_value(value):
    """Canonicalise payload values without changing their financial meaning."""
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value).strip()
    # Decimal serialisation is deliberately normalised so 100 and 100.0 are
    # treated as the same replay, while non-numeric values remain exact.
    try:
        from decimal import Decimal
        number = Decimal(text.replace(",", ""))
        if number.is_finite():
            normalised = format(number, "f")
            if "." in normalised:
                normalised = normalised.rstrip("0").rstrip(".")
            return normalised or "0"
    except Exception:
        pass
    return text


def _canonical_event(payload: dict, *, include_submitted_at=True, include_price=True) -> dict:
    keys = _FINGERPRINT_KEYS if include_submitted_at else _CORE_KEYS
    if not include_price:
        keys = tuple(key for key in keys if key != "price")
    event = {key: _canonical_field_value(key, payload.get(key)) for key in keys}
    event["price_mode"] = "derived" if _is_derived_price(payload) else "explicit"
    return event


def _canonical_field_value(key, value):
    """Canonicalise equivalent legacy representations for comparisons only."""
    if key == "action":
        return _action_class(value)
    if key in {"unit", "currency"}:
        return str(value or "").strip().upper() or None
    if key == "transaction_date":
        text = str(value or "").strip()
        match = re.match(r"^(\d{4})[/-](\d{1,2})[/-](\d{1,2})", text)
        if match:
            return f"{int(match.group(1)):04d}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
    return _normalise_value(value)


def transaction_fingerprint(payload: dict) -> str:
    """Return a stable identity for one financial event.

    Source row numbers and transaction UUIDs are intentionally excluded. This
    lets a reordered Sheet row be recognised as a replay while the timestamp
    and financial fields still distinguish two otherwise identical trades.
    """
    existing = payload.get("source_fingerprint")
    if existing and str(payload.get("source_fingerprint_version")) == _FINGERPRINT_VERSION:
        return str(existing)
    canonical = _canonical_event(payload, include_price=not _is_derived_price(payload))
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _changed_fields(previous: dict, current: dict) -> list[str]:
    """List immutable financial fields changed by a candidate replay."""
    changed = []
    for key in _CORE_KEYS:
        if _normalise_value(previous.get(key)) != _normalise_value(current.get(key)):
            changed.append(key)
    return changed


def _replay_record(payload: dict, previous_id: str | None = None) -> dict:
    return {
        "transaction_id": str(payload.get("transaction_id") or ""),
        "source_row_id": str(payload.get("source_row_id") or ""),
        "matched_existing_transaction_id": str(previous_id or payload.get("transaction_id") or ""),
        "classification": "REPLAY",
        "reason": "same_financial_event",
    }


def _derived_price_replay(previous: dict, current: dict) -> bool:
    """Allow only system-estimate price changes to replay safely."""
    if not _is_derived_price(current) or not _is_derived_price(previous):
        return False
    return _canonical_event(previous, include_price=False) == _canonical_event(current, include_price=False)


def _unpriced_current_trade_replay(previous: dict, current: dict) -> bool:
    """Restore an existing ledger price for a V3 trade whose form omits price.

    Form V3 intentionally carries no成交價. If the immutable row identity and
    every other transaction fact match, its stored price is canonical and must
    be restored before reducers instead of fetching a newer close.
    """
    if (
        _canonical_action(current.get("action")) not in {"BUY", "SELL"}
        or current.get("price") not in (None, "")
        or previous.get("price") in (None, "")
    ):
        return False
    prior_event = _canonical_event(previous, include_price=False)
    current_event = _canonical_event(current, include_price=False)
    prior_event.pop("price_mode", None)
    current_event.pop("price_mode", None)
    return prior_event == current_event


def _legacy_mixed_derived_price_replay(previous: dict, current: dict) -> bool:
    """Recognise prices enriched on legacy mixed-form trade rows.

    The legacy mixed-form parser intentionally emits BUY/SELL rows without a
    price.  Settlement enrichment then attaches a quote while preserving the
    compatibility marker, so those payloads still carry
    ``legacy_mixed_form_row`` instead of the newer settlement marker.  Only a
    price-only change on an otherwise identical trade is eligible here; all
    other core-field changes continue through the strict conflict path.
    """
    if _marker_class(previous.get("compatibility_used")) != "legacy_mixed_form_row":
        return False
    if _marker_class(current.get("compatibility_used")) != "legacy_mixed_form_row":
        return False
    if _canonical_action(previous.get("action")) not in {"BUY", "SELL"}:
        return False
    if current.get("price") in (None, "") or not _is_derived_price(current):
        return False
    if (
        previous.get("price") not in (None, "")
        and _normalise_value(previous.get("price")) == _normalise_value(current.get("price"))
    ):
        return False
    changed = _changed_fields(previous, current)
    return changed == ["price"]


def _metadata_only_replay(previous: dict, current: dict) -> bool:
    """Accept non-financial serialization changes without weakening core guards.

    This is intentionally checked only after an existing transaction ID has
    matched.  A source-row reorder still goes through the fingerprint and
    legacy matching paths, so two legitimate identical trades are not merged
    merely because their financial fields happen to match.
    """
    if not previous or _is_derived_price(previous) != _is_derived_price(current):
        return False
    return not _changed_fields(previous, current)


def _metadata_changed_fields(previous: dict, current: dict) -> list[str]:
    return [
        key for key in _METADATA_KEYS
        if _normalise_value(previous.get(key)) != _normalise_value(current.get(key))
    ]


def _conflict_record(payload: dict, previous: dict | None = None, *, matched_id: str | None = None) -> dict:
    previous = previous or {}
    return {
        "transaction_id": str(payload.get("transaction_id") or ""),
        "source_row_id": str(payload.get("source_row_id") or ""),
        "reason": "immutable_ledger_conflict",
        "detail": "既有 Supabase immutable ledger payload 與本次解析結果不同；已隔離，未覆寫歷史事件。",
        "classification": "CONFLICT",
        "matched_existing_transaction_id": str(matched_id or payload.get("transaction_id") or ""),
        "changed_fields": _changed_fields(previous, payload),
        "metadata_changed_fields": _metadata_changed_fields(previous, payload),
        "source_row_id_changed": _normalise_value(previous.get("source_row_id")) != _normalise_value(payload.get("source_row_id")),
        "compatibility_marker_previous": _marker_class(previous.get("compatibility_used")),
        "compatibility_marker_current": _marker_class(payload.get("compatibility_used")),
        "existing_payload": previous,
        "current_payload": payload,
    }


def _conflict_summary(conflicts, replays=()) -> dict:
    """Summarize conflicts without exposing private financial values."""
    field_counts = Counter()
    marker_pairs = Counter()
    metadata_only = 0
    source_row_drifts = 0
    action_pairs = Counter()
    price_provenance_pairs = Counter()
    price_only_conflicts = 0
    legacy_price_only_candidates = 0
    legacy_price_only_non_trade = 0
    for item in conflicts:
        changed = tuple(sorted(str(field) for field in (item.get("changed_fields") or [])))
        if not changed:
            metadata_only += 1
        if changed == ("price",):
            price_only_conflicts += 1
            previous_payload = item.get("existing_payload") or {}
            current_payload = item.get("current_payload") or {}
            previous_action = _action_class(previous_payload.get("action"))
            current_action = _action_class(current_payload.get("action"))
            action_pairs[f"{previous_action}->{current_action}"] += 1
            previous_provenance = _price_provenance(previous_payload)
            current_provenance = _price_provenance(current_payload)
            price_provenance_pairs[f"{previous_provenance}->{current_provenance}"] += 1
            if (
                _marker_class(previous_payload.get("compatibility_used")) == "legacy_mixed_form_row"
                and _marker_class(current_payload.get("compatibility_used")) == "legacy_mixed_form_row"
            ):
                legacy_price_only_candidates += 1
                if previous_action not in {"BUY", "SELL"} or current_action not in {"BUY", "SELL"}:
                    legacy_price_only_non_trade += 1
        for field in changed:
            field_counts[field] += 1
        if item.get("source_row_id_changed"):
            source_row_drifts += 1
        previous_marker = item.get("compatibility_marker_previous") or _marker_class(
            (item.get("existing_payload") or {}).get("compatibility_used")
        )
        current_marker = item.get("compatibility_marker_current") or _marker_class(
            (item.get("current_payload") or {}).get("compatibility_used")
        )
        marker_pairs[f"{previous_marker}->{current_marker}"] += 1
    replay_classes = Counter(str(item.get("classification") or "REPLAY") for item in replays)
    return {
        "conflictCount": len(conflicts),
        "transactionConflictCount": len(conflicts),
        "coreConflictCount": len(conflicts) - metadata_only,
        "metadataOnlyConflictCount": metadata_only,
        "metadataReplayCount": replay_classes.get("REPLAY_METADATA", 0),
        "sourceFingerprintReplayCount": replay_classes.get("REPLAY_SOURCE_FINGERPRINT", 0),
        "derivedPriceReplayCount": replay_classes.get("REPLAY_DERIVED_PRICE", 0),
        "sourceRowIdDriftCount": source_row_drifts,
        "priceOnlyConflictCount": price_only_conflicts,
        "legacyPriceOnlyCandidateCount": legacy_price_only_candidates,
        "legacyPriceOnlyNonTradeCount": legacy_price_only_non_trade,
        "conflictActionPairs": dict(sorted(action_pairs.items())),
        "priceProvenancePairs": dict(sorted(price_provenance_pairs.items())),
        "changedFieldCounts": dict(sorted(field_counts.items())),
        "compatibilityMarkerPairs": dict(sorted(marker_pairs.items())),
    }


def _same_legacy_reconciliation(previous: dict, current: dict) -> bool:
    """Allow a safe replay after the Form V2 compatibility migration.

    The first production run may have persisted a legacy cash correction with
    ``legacy_target_from_price_field``.  The V2 parser emits the same financial
    event with the real submitter and without that compatibility marker.  The
    ledger remains immutable: this helper only accepts the replay when every
    financial/source field is identical and never mutates the stored row.
    """
    # Legacy mixed-form snapshot rows (including securities, funds, and
    # pledge debt) were historically serialized with a derived adjustment.
    # The compatibility marker is the allow-list boundary; ordinary UUID
    # conflicts must still fail closed.
    legacy_markers = _LEGACY_MARKERS
    previous_marker = _marker_class(previous.get("compatibility_used"))
    current_marker = _marker_class(current.get("compatibility_used"))
    if previous_marker not in legacy_markers:
        return False
    if current_marker not in legacy_markers | {"none"}:
        return False
    stable_keys = (
        "source_row_id", "action", "symbol", "currency", "asset_type", "unit",
        "quantity", "price", "reversal_of", "transaction_date",
    )
    for key in stable_keys:
        before = _canonical_field_value(key, previous.get(key))
        after = _canonical_field_value(key, current.get(key))
        if key in {"quantity", "price"}:
            try:
                from decimal import Decimal
                if Decimal(str(before)) != Decimal(str(after)):
                    return False
                continue
            except Exception:
                pass
        if before != after:
            return False
    # ``reconciliation_delta`` is derived from the replay state immediately
    # before this command.  It can legitimately change when a migration
    # restores historical deposits/withdrawals that were previously omitted
    # from the legacy inventory stream.  It must therefore not turn an
    # otherwise identical immutable command into a UUID conflict.  The
    # immutable facts above (source, action, cash target, currency and date)
    # remain strict; the current run records its own derived adjustment in the
    # audit payload without mutating the stored transaction row.
    return True


def _finite_json(value):
    """Convert non-finite floats to JSON null before external writes."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _finite_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_finite_json(item) for item in value]
    return value


def _required_config():
    return {
        "url": os.getenv("SUPABASE_URL", "").strip().rstrip("/"),
        "service_role_key": os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip(),
        "user_id": os.getenv("SUPABASE_USER_ID", "").strip(),
    }


def load_goal_state(*, session=None) -> dict | None:
    """Load the private monotonic Goal Ladder state through the service boundary."""
    config = _required_config()
    if not all(config.values()):
        return None
    headers = {"apikey": config["service_role_key"], "Authorization": f"Bearer {config['service_role_key']}"}
    http = session or requests
    response = http.get(
        f"{config['url']}/rest/v1/goal_ladder_states",
        headers=headers,
        params={"user_id": f"eq.{config['user_id']}", "select": "state", "limit": "1"},
        timeout=20,
    )
    if getattr(response, "status_code", 200) == 404:
        required = os.getenv("SUPABASE_PRIVATE_SYNC_REQUIRED", "false").lower() in {"1", "true", "yes", "on"}
        if required:
            response.raise_for_status()
        print("Supabase goal state table is not migrated; using initial Goal Ladder state")
        return None
    response.raise_for_status()
    rows = response.json()
    return rows[0].get("state") if rows else None


def save_goal_state(state: dict, *, session=None) -> str:
    """Upsert private Goal state; service role never reaches browser code."""
    config = _required_config()
    required = os.getenv("SUPABASE_PRIVATE_SYNC_REQUIRED", "false").lower() in {"1", "true", "yes", "on"}
    if not all(config.values()):
        if required:
            raise RuntimeError("Supabase goal state sync is required but credentials are missing")
        return "skipped"
    headers = {
        "apikey": config["service_role_key"],
        "Authorization": f"Bearer {config['service_role_key']}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    }
    http = session or requests
    response = http.post(
        f"{config['url']}/rest/v1/goal_ladder_states?on_conflict=user_id",
        headers=headers,
        json={"user_id": config["user_id"], "state": _finite_json(state)},
        timeout=20,
    )
    if getattr(response, "status_code", 200) == 404:
        if required:
            response.raise_for_status()
        print("Supabase goal state table is not migrated; state persistence skipped")
        return "skipped"
    response.raise_for_status()
    return "uploaded"


def upload_private_snapshot(path: str, *, session=None) -> str:
    """Upsert one private snapshot; return ``uploaded`` or ``skipped``.

    The default is non-blocking so the public Demo can still be built before
    Supabase secrets are configured. Set SUPABASE_PRIVATE_SYNC_REQUIRED=true
    in production to fail closed when the private sync is unavailable.
    """
    config = _required_config()
    configured = all(config.values())
    required = os.getenv("SUPABASE_PRIVATE_SYNC_REQUIRED", "false").lower() in {"1", "true", "yes", "on"}
    if not configured:
        if required:
            raise RuntimeError("Supabase private sync is required but SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, or SUPABASE_USER_ID is missing")
        print("Supabase private sync skipped; credentials are not configured")
        return "skipped"

    snapshot = _finite_json(json.loads(Path(path).read_text(encoding="utf-8")))
    generated_at = snapshot.get("generatedAt")
    if not generated_at:
        raise ValueError("Private snapshot is missing generatedAt")
    if not _valid_private_snapshot_payload(snapshot, allow_incomplete_ingestion=True):
        # Never replace a known-good row with an empty/degraded result.  This
        # is intentionally non-fatal so the public Demo can still deploy and
        # the caller can emit a deduplicated operational warning.
        print("Supabase private snapshot write blocked; invalid or zero portfolio")
        return "blocked"
    body = {"user_id": config["user_id"], "generated_at": generated_at, "payload": snapshot}
    headers = {
        "apikey": config["service_role_key"],
        "Authorization": f"Bearer {config['service_role_key']}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    }
    http = session or requests
    response = http.post(
        f"{config['url']}/rest/v1/portfolio_snapshots?on_conflict=user_id",
        headers=headers,
        json=body,
        timeout=20,
    )
    response.raise_for_status()
    print("Supabase private snapshot uploaded")
    return "uploaded"


def load_private_snapshot(*, session=None) -> dict | None:
    """Load the latest private snapshot for LKG recovery inside the worker.

    This endpoint is never called by the public site.  It is only used when a
    whole Form header is invalid, so the pipeline can publish a fresh health
    status while retaining the last validated portfolio state.
    """
    config = _required_config()
    if not all(config.values()):
        return None
    headers = {
        "apikey": config["service_role_key"],
        "Authorization": f"Bearer {config['service_role_key']}",
    }
    http = session or requests
    response = http.get(
        f"{config['url']}/rest/v1/portfolio_snapshots",
        headers=headers,
        params={
            "user_id": f"eq.{config['user_id']}",
            "select": "generated_at,payload",
            "order": "generated_at.desc",
            # Normally the table is one row per user.  Read a small history
            # window as a recovery fallback so an invalid/zero latest row
            # cannot hide an older validated LKG if legacy rows exist.
            "limit": "25",
        },
        timeout=20,
    )
    if getattr(response, "status_code", 200) == 404:
        return None
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, dict):
            continue
        payload = row.get("payload")
        if not isinstance(payload, dict) or not _valid_private_snapshot_payload(payload):
            continue
        return {
            "generated_at": row.get("generated_at") or payload.get("generatedAt"),
            "payload": payload,
        }
    return None


def load_private_transaction_ledger(*, session=None):
    """Read the immutable ledger before rebuilding cash and holdings.

    ``None`` means private synchronization is intentionally unconfigured. If
    credentials are configured, a read error propagates so historical trades
    cannot silently be re-priced from today's quote.
    """
    config = _required_config()
    required = os.getenv("SUPABASE_PRIVATE_SYNC_REQUIRED", "false").lower() in {"1", "true", "yes", "on"}
    if not all(config.values()):
        if required:
            raise RuntimeError("Supabase transaction ledger is required but credentials are missing")
        return None
    headers = {"apikey": config["service_role_key"], "Authorization": f"Bearer {config['service_role_key']}"}
    return _read_complete_transaction_ledger(
        session or requests,
        f"{config['url']}/rest/v1/portfolio_transactions",
        headers,
    )


def _resolve_current_form_positions(transactions, existing):
    """Separate proven Form V3 submissions without changing historical ledger IDs."""
    timestamps = Counter(str(tx.submitted_at).strip() for tx in transactions)
    ledger_timestamps = {
        str(event.get("submitted_at") or "").strip() for event in existing.values()
    }
    ledger_positions = Counter(event.get("source_row_id") for event in existing.values())
    current_by_fingerprint = {}
    for tx in transactions:
        current_by_fingerprint.setdefault(transaction_fingerprint(transaction_payload(tx)), []).append(tx)

    for tx in transactions:
        sheet, separator, position = tx.source_row_id.rpartition(":")
        submitted = str(tx.submitted_at).strip()
        if (not sheet or not separator or not position.isdecimal() or not submitted
                or tx.transaction_id != str(uuid5(NAMESPACE_URL, f"form-v3:{tx.source_row_id}"))):
            yield tx
            continue

        stable_id = str(uuid5(NAMESPACE_URL, json.dumps(
            ["growth-form-v3-displaced-submission", sheet, submitted], separators=(",", ":"),
        )))
        if stable_id in existing:
            # Restore must still compare the immutable payload, including when
            # this submission has since moved or its financial fields changed.
            yield replace(tx, transaction_id=stable_id)
            continue

        occupant = existing.get(tx.transaction_id)
        if (isinstance(occupant, dict) and occupant.get("source_row_id") == tx.source_row_id
                and ledger_positions[tx.source_row_id] == 1
                and occupant.get("submitted_at") and submitted not in ledger_timestamps
                and timestamps[submitted] == 1):
            matches = current_by_fingerprint.get(transaction_fingerprint(occupant), [])
            if len(matches) == 1 and matches[0].source_row_id != tx.source_row_id:
                moved_sheet, _, moved_position = matches[0].source_row_id.rpartition(":")
                if moved_sheet == sheet and moved_position.isdecimal():
                    yield replace(tx, transaction_id=stable_id)
                    continue
        yield tx


def restore_canonical_ledger_transactions(transactions, existing_rows, *, current_form_v3=False):
    """Restore canonical prices before reducer application and quarantine conflicts."""
    rows = list(existing_rows or [])
    existing = {
        str(row.get("transaction_id") or ""): row.get("payload") or {}
        for row in rows if row.get("transaction_id")
    }
    existing_by_source = {
        str(row.get("source_row_id")): row.get("payload") or {}
        for row in rows if row.get("source_row_id")
    }
    existing_by_fingerprint = {}
    for existing_id, prior in existing.items():
        if isinstance(prior, dict):
            existing_by_fingerprint.setdefault(transaction_fingerprint(prior), (existing_id, prior))

    safe, conflicts = [], []
    current = tuple(transactions)
    original_ids = {tx.transaction_id for tx in current}
    if current_form_v3:
        current = tuple(_resolve_current_form_positions(current, existing))
    resolved_counts = Counter(tx.transaction_id for tx in current)
    for transaction in current:
        payload = transaction_payload(transaction)
        payload["source_fingerprint_version"] = _FINGERPRINT_VERSION
        payload["source_fingerprint"] = transaction_fingerprint(payload)
        previous = existing.get(str(transaction.transaction_id))
        if current_form_v3 and resolved_counts[transaction.transaction_id] > 1:
            conflicts.append(_conflict_record(payload, previous or {}))
            continue
        matched = None
        if isinstance(previous, dict):
            if (
                previous == payload
                or _metadata_only_replay(previous, payload)
                or _unpriced_current_trade_replay(previous, payload)
                or _derived_price_replay(previous, payload)
                or _legacy_mixed_derived_price_replay(previous, payload)
                or transaction_fingerprint(previous) == payload["source_fingerprint"]
                or _same_legacy_reconciliation(previous, payload)
            ):
                matched = previous
            else:
                fingerprint_match = existing_by_fingerprint.get(payload["source_fingerprint"])
                if fingerprint_match and fingerprint_match[0] != str(transaction.transaction_id):
                    matched = fingerprint_match[1]
                else:
                    conflicts.append(_conflict_record(payload, previous))
                    continue
        else:
            fingerprint_match = existing_by_fingerprint.get(payload["source_fingerprint"])
            if fingerprint_match:
                matched = fingerprint_match[1]
            else:
                source_match = existing_by_source.get(str(transaction.source_row_id))
                if source_match is not None and not (
                    current_form_v3 and transaction.transaction_id not in original_ids
                ):
                    conflicts.append(_conflict_record(payload, source_match))
                    continue

        if matched is not None:
            raw_price = matched.get("price")
            if raw_price not in (None, ""):
                try:
                    canonical_price = Decimal(str(raw_price))
                except (InvalidOperation, TypeError, ValueError):
                    conflicts.append(_conflict_record(payload, matched))
                    continue
                if not canonical_price.is_finite() or canonical_price <= 0:
                    conflicts.append(_conflict_record(payload, matched))
                    continue
                transaction = replace(
                    transaction,
                    price=canonical_price,
                    compatibility_used=matched.get("compatibility_used") or transaction.compatibility_used,
                )
            elif transaction.action in {Action.BUY, Action.SELL} and transaction.price is not None:
                conflicts.append(_conflict_record(payload, matched))
                continue
        safe.append(transaction)
    return tuple(safe), tuple(conflicts)


def upload_private_transactions(transactions, *, session=None, existing_rows=None) -> str:
    """Append transactions without overwriting existing ledger entries.

    Existing UUIDs are compared before inserts. A matching replay is ignored.
    Reusing a UUID with different content is quarantined as an immutable-ledger
    conflict; valid rows still upload and the caller receives a degraded result
    with the conflict details. The service-role key is only read inside this
    server-side job.
    """
    config = _required_config()
    required = os.getenv("SUPABASE_PRIVATE_SYNC_REQUIRED", "false").lower() in {"1", "true", "yes", "on"}
    if not transactions:
        return TransactionSyncResult("skipped")
    if not all(config.values()):
        if required:
            raise RuntimeError("Supabase transaction sync is required but credentials are missing")
        print("Supabase transaction sync skipped; credentials are not configured")
        return TransactionSyncResult("skipped")

    payloads = [transaction_payload(transaction) for transaction in transactions]
    for payload in payloads:
        # Stored privately with the ledger row. It is never included in the
        # public Demo contract and makes row-number changes replay-safe.
        payload["source_fingerprint_version"] = _FINGERPRINT_VERSION
        payload["source_fingerprint"] = transaction_fingerprint(payload)
    ids = [payload["transaction_id"] for payload in payloads]
    headers = {
        "apikey": config["service_role_key"],
        "Authorization": f"Bearer {config['service_role_key']}",
        "Content-Type": "application/json",
    }
    http = session or requests
    if existing_rows is None:
        existing_rows = _read_complete_transaction_ledger(
            http,
            f"{config['url']}/rest/v1/portfolio_transactions",
            headers,
        )
    if not isinstance(existing_rows, list):
        raise ValueError("Supabase transaction ledger snapshot is malformed")
    existing = {
        str(row["transaction_id"]): row.get("payload", {})
        for row in existing_rows if row.get("transaction_id")
    }
    existing_source_rows = {
        str(row.get("source_row_id")): row.get("payload", {})
        for row in existing_rows if row.get("source_row_id")
    }
    existing_by_fingerprint = {}
    existing_by_derived_core = {}
    existing_by_legacy_derived_core = {}
    for existing_id, existing_payload in existing.items():
        if isinstance(existing_payload, dict):
            existing_by_fingerprint.setdefault(transaction_fingerprint(existing_payload), (existing_id, existing_payload))
            if _is_derived_price(existing_payload):
                derived_key = json.dumps(
                    _canonical_event(existing_payload, include_price=False),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                existing_by_derived_core.setdefault(derived_key, (existing_id, existing_payload))
            if existing_payload.get("compatibility_used") == "legacy_mixed_form_row":
                legacy_key = json.dumps(
                    _canonical_event(existing_payload, include_price=False),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                existing_by_legacy_derived_core.setdefault(legacy_key, (existing_id, existing_payload))
    conflicts = []
    conflict_report = []
    replays = []
    derived_price_replays = []
    for payload in payloads:
        previous = existing.get(payload["transaction_id"])
        if previous is not None:
            if previous == payload:
                replays.append(_replay_record(payload, payload["transaction_id"]))
                continue
            fingerprint_match = existing_by_fingerprint.get(payload["source_fingerprint"])
            if fingerprint_match and fingerprint_match[0] != payload["transaction_id"]:
                # Google Forms row numbers are not stable: inserting a new
                # response can reuse an old UUID5(row-number) for a different
                # event.  A full source fingerprint match to another
                # immutable row proves this is the original event, so retain
                # that row and quarantine neither event.  No field is
                # normalised or overwritten here; unmatched core changes
                # continue through the strict CONFLICT path below.
                replay = _replay_record(payload, fingerprint_match[0])
                replay.update({
                    "classification": "REPLAY_SOURCE_FINGERPRINT",
                    "reason": "source_row_id_reused_after_sheet_row_shift",
                    "ignored_identity_fields": ["transaction_id", "source_row_id"],
                })
                replays.append(replay)
                continue
            if _derived_price_replay(previous, payload):
                if _normalise_value(previous.get("price")) != _normalise_value(payload.get("price")):
                    replay = _replay_record(payload, payload["transaction_id"])
                    replay.update({
                        "classification": "REPLAY_DERIVED_PRICE",
                        "reason": "settlement_quote_changed",
                        "ignored_derived_fields": ["price"],
                        "previous_price": previous.get("price"),
                        "current_price": payload.get("price"),
                    })
                    derived_price_replays.append(replay)
                    replays.append(replay)
                    continue
                replays.append(_replay_record(payload, payload["transaction_id"]))
                continue
            if _legacy_mixed_derived_price_replay(previous, payload):
                replay = _replay_record(payload, payload["transaction_id"])
                replay.update({
                    "classification": "REPLAY_DERIVED_PRICE",
                    "reason": "legacy_mixed_form_settlement_quote_changed",
                    "ignored_derived_fields": ["price"],
                })
                derived_price_replays.append(replay)
                replays.append(replay)
                continue
            if _metadata_only_replay(previous, payload):
                replay = _replay_record(payload, payload["transaction_id"])
                replay.update({
                    "classification": "REPLAY_METADATA",
                    "reason": "non_financial_serialization_changed",
                    "ignored_metadata_fields": _metadata_changed_fields(previous, payload),
                })
                replays.append(replay)
                continue
            if transaction_fingerprint(previous) == payload["source_fingerprint"] or _same_legacy_reconciliation(previous, payload):
                replays.append(_replay_record(payload, payload["transaction_id"]))
                continue
            record = _conflict_record(payload, previous)
            conflicts.append(record)
            conflict_report.append(record)
            continue
        matched = existing_by_fingerprint.get(payload["source_fingerprint"])
        if matched:
            # The source row/UUID changed, but immutable financial facts did
            # not. Keep the original ledger row and classify this as REPLAY.
            if _derived_price_replay(matched[1], payload) and _normalise_value(matched[1].get("price")) != _normalise_value(payload.get("price")):
                replay = _replay_record(payload, matched[0])
                replay.update({
                    "classification": "REPLAY_DERIVED_PRICE",
                    "reason": "settlement_quote_changed",
                    "ignored_derived_fields": ["price"],
                    "previous_price": matched[1].get("price"),
                    "current_price": payload.get("price"),
                })
                derived_price_replays.append(replay)
                replays.append(replay)
            else:
                replays.append(_replay_record(payload, matched[0]))
            continue
        if payload.get("compatibility_used") == "legacy_mixed_form_row":
            legacy_key = json.dumps(
                _canonical_event(payload, include_price=False),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            legacy_match = existing_by_legacy_derived_core.get(legacy_key)
            if legacy_match and _legacy_mixed_derived_price_replay(legacy_match[1], payload):
                replay = _replay_record(payload, legacy_match[0])
                replay.update({
                    "classification": "REPLAY_DERIVED_PRICE",
                    "reason": "legacy_mixed_form_settlement_quote_changed",
                    "ignored_derived_fields": ["price"],
                })
                derived_price_replays.append(replay)
                replays.append(replay)
                continue
        if _is_derived_price(payload):
            derived_key = json.dumps(
                _canonical_event(payload, include_price=False),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            matched = existing_by_derived_core.get(derived_key)
            if matched:
                replay = _replay_record(payload, matched[0])
                replay.update({
                    "classification": "REPLAY_DERIVED_PRICE",
                    "reason": "settlement_quote_changed",
                    "ignored_derived_fields": ["price"],
                    "previous_price": matched[1].get("price"),
                    "current_price": payload.get("price"),
                })
                derived_price_replays.append(replay)
                replays.append(replay)

    conflict_summary = _conflict_summary(conflict_report, replays)
    conflict_ids = {item["transaction_id"] for item in conflicts}
    replay_ids = {item["transaction_id"] for item in replays}
    if conflicts:
        print(f"Supabase immutable ledger conflicts quarantined: {len(conflicts)}")
        fields = ",".join(
            f"{key}={value}" for key, value in conflict_summary["changedFieldCounts"].items()
        ) or "none"
        markers = ",".join(
            f"{key}={value}" for key, value in conflict_summary["compatibilityMarkerPairs"].items()
        ) or "none"
        print(
            "Supabase conflict summary: "
            f"core={conflict_summary['coreConflictCount']}, "
            f"metadata_only={conflict_summary['metadataOnlyConflictCount']}, "
            f"source_row_drift={conflict_summary['sourceRowIdDriftCount']}, "
            f"fields={fields}, markers={markers}"
        )
        print(
            "Supabase conflict provenance: "
            f"price_only={conflict_summary['priceOnlyConflictCount']}, "
            f"legacy_price_candidates={conflict_summary['legacyPriceOnlyCandidateCount']}, "
            f"legacy_price_non_trade={conflict_summary['legacyPriceOnlyNonTradeCount']}, "
            f"actions={json.dumps(conflict_summary['conflictActionPairs'], ensure_ascii=False, sort_keys=True)}, "
            f"price_provenance={json.dumps(conflict_summary['priceProvenancePairs'], ensure_ascii=False, sort_keys=True)}"
        )
    if replays:
        print(f"Supabase ledger replays accepted: {len(replays)}")
    if derived_price_replays:
        print(f"Supabase derived price replays accepted: {len(derived_price_replays)}")

    missing = [
        payload
        for payload in payloads
        if payload["transaction_id"] not in existing
        and payload["transaction_id"] not in conflict_ids
        and payload["transaction_id"] not in replay_ids
    ]
    if missing:
        rows = [
            {
                "user_id": config["user_id"],
                "transaction_id": payload["transaction_id"],
                "source_row_id": payload["source_row_id"],
                "reversal_of": payload.get("reversal_of"),
                "payload": payload,
            }
            for payload in missing
        ]
        insert_headers = {**headers, "Prefer": "resolution=ignore-duplicates,return=minimal"}
        insert_response = http.post(
            f"{config['url']}/rest/v1/portfolio_transactions",
            headers=insert_headers,
            json=rows,
            timeout=20,
        )
        if getattr(insert_response, "status_code", 200) == 409:
            # PostgREST can reject a mixed batch when one row collides with a
            # remote unique/immutable constraint.  A batch-level 409 must not
            # discard otherwise valid rows (nor abort the dashboard build).
            # Retry one row at a time and quarantine only the row that still
            # cannot be appended.  No existing ledger payload is overwritten.
            print("Supabase batch append returned HTTP 409; retrying rows individually")
            uploaded_count = 0

            def resolve_remote_row(row):
                row_payload = row["payload"]
                tx_id = str(row["transaction_id"])
                source_id = str(row["source_row_id"])
                lookup = existing.get(tx_id) or existing_source_rows.get(source_id)
                if lookup is None:
                    # A 409 without a readable matching row is still safely
                    # quarantined.  Keep the full payload private for audit,
                    # but never pretend it was accepted.
                    return None
                if lookup == row_payload or transaction_fingerprint(lookup) == row_payload.get("source_fingerprint"):
                    return _replay_record(row_payload, tx_id)
                if _derived_price_replay(lookup, row_payload) or _legacy_mixed_derived_price_replay(lookup, row_payload):
                    replay = _replay_record(row_payload, tx_id)
                    replay.update({
                        "classification": "REPLAY_DERIVED_PRICE",
                        "reason": "remote_duplicate_settlement_quote",
                        "ignored_derived_fields": ["price"],
                    })
                    return replay
                return _conflict_record(row_payload, lookup, matched_id=tx_id)

            for row in rows:
                single_response = http.post(
                    f"{config['url']}/rest/v1/portfolio_transactions",
                    headers=insert_headers,
                    json=[row],
                    timeout=20,
                )
                status_code = getattr(single_response, "status_code", 200)
                if status_code != 409:
                    single_response.raise_for_status()
                    uploaded_count += 1
                    continue
                resolved = resolve_remote_row(row)
                if resolved is None:
                    conflicts.append({
                        "transaction_id": str(row["transaction_id"]),
                        "source_row_id": str(row["source_row_id"]),
                        "reason": "immutable_ledger_insert_conflict",
                        "detail": "Supabase 拒絕追加該列；既有資料未覆寫，該列已隔離。",
                        "classification": "CONFLICT",
                        "matched_existing_transaction_id": str(row["transaction_id"]),
                        "changed_fields": [],
                        "metadata_changed_fields": [],
                        "source_row_id_changed": False,
                        "compatibility_marker_previous": "unknown",
                        "compatibility_marker_current": _marker_class(row["payload"].get("compatibility_used")),
                        "existing_payload": {},
                        "current_payload": row["payload"],
                    })
                    conflict_report.append(conflicts[-1])
                elif resolved.get("classification") == "CONFLICT":
                    conflicts.append(resolved)
                    conflict_report.append(resolved)
                else:
                    replays.append(resolved)
                    if resolved.get("classification") == "REPLAY_DERIVED_PRICE":
                        derived_price_replays.append(resolved)
            conflict_summary = _conflict_summary(conflict_report, replays)
            if conflicts:
                print(f"Supabase immutable ledger conflicts quarantined: {len(conflicts)}")
            if replays:
                print(f"Supabase ledger replays accepted: {len(replays)}")
            if derived_price_replays:
                print(f"Supabase derived price replays accepted: {len(derived_price_replays)}")
            status = "degraded" if conflicts else "uploaded"
            return TransactionSyncResult(
                status,
                conflicts=conflicts,
                replays=replays,
                derived_price_replays=derived_price_replays,
                conflict_report=conflict_report,
                conflict_summary=conflict_summary,
                uploaded=uploaded_count,
                unchanged=len(replays),
            )
        insert_response.raise_for_status()
        print(f"Supabase transactions appended: {len(missing)}")
        status = "degraded" if conflicts else "uploaded"
        return TransactionSyncResult(
            status,
            conflicts=conflicts,
            replays=replays,
            derived_price_replays=derived_price_replays,
            conflict_report=conflict_report,
            conflict_summary=conflict_summary,
            uploaded=len(missing),
            unchanged=len(replays),
        )
    print("Supabase transactions already synchronized")
    return TransactionSyncResult(
        "degraded" if conflicts else "unchanged",
        conflicts=conflicts,
        replays=replays,
        derived_price_replays=derived_price_replays,
        conflict_report=conflict_report,
        conflict_summary=conflict_summary,
        unchanged=len(replays),
    )
