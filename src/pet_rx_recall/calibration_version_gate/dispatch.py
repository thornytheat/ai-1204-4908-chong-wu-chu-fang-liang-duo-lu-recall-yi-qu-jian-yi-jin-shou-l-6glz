"""Idempotent replay of prior version verdicts and dispatch-list lifecycle transitions."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any, Sequence

from pet_rx_recall.calibration_version_gate.contracts import (
    DISPATCH_CANCELLED,
    DISPATCH_DISPATCHED,
    DISPATCH_LOT_LOCKED,
    DISPATCH_RESERVED,
    DISPATCH_SUSPENDED,
    DispatchListStateError,
)
from pet_rx_recall.calibration_version_gate.gate import CalibrationVersionGateService
from pet_rx_recall.core.vet_store_db import VetStoreDB, canonical_sha256


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def find_frozen_replay(
    gate: CalibrationVersionGateService, query_fingerprint: str
) -> dict[str, Any] | None:
    """Return the stored prior verdict of a suspended list for the identical prescription.

    A switch freezes lot-locked lists so their original-version verdict can be restored without
    re-scoring or re-claiming the same warehouse lots. The match is keyed by a version-independent
    query fingerprint, so a genuinely different order sharing a query_id is never hijacked.
    """
    with gate._store.transaction() as conn:  # noqa: SLF001
        rows = conn.execute(
            "SELECT payload_json FROM offer_dispatch_lists WHERE state = ? ORDER BY updated_at DESC, list_id",
            (DISPATCH_SUSPENDED,),
        ).fetchall()
    for row in rows:
        payload = json.loads(str(row["payload_json"]) or "{}")
        if str(payload.get("query_fingerprint", "")) != query_fingerprint:
            continue
        verdict = payload.get("verdict")
        if isinstance(verdict, dict):
            return dict(verdict)
    return None


def resolve_replay_list(
    gate: CalibrationVersionGateService,
    query_signature: str,
    version_id: str,
    run_id: str,
    payload: dict[str, Any],
    verdict: dict[str, Any] | None = None,
) -> tuple[str, bool]:
    """Find or create the dispatch list for a query under one calibration version.

    Returns ``(list_id, created)``. Replaying the same query under the same version never
    creates a second list, so it can never double-claim warehouse lots.
    """
    list_id = canonical_sha256({"query_signature": query_signature, "version_id": version_id})[:24]
    now = _now_iso()
    payload_to_store = dict(payload)
    if verdict is not None:
        payload_to_store["verdict"] = dict(verdict)
    with gate._store.transaction() as conn:  # noqa: SLF001 - intentional single-transaction reuse
        existing = conn.execute(
            "SELECT payload_json FROM offer_dispatch_lists WHERE list_id = ?", (list_id,)
        ).fetchone()
        if existing is not None:
            # Never overwrite a stored verdict on replay; keep the frozen prior-version judgment.
            prior_payload = dict(json.loads(str(existing["payload_json"]) or "{}"))
            merged = {**prior_payload, **payload_to_store}
            if isinstance(prior_payload.get("verdict"), dict):
                merged["verdict"] = prior_payload["verdict"]
            conn.execute(
                """
                UPDATE offer_dispatch_lists
                SET run_id = ?, payload_json = ?, updated_at = ?
                WHERE list_id = ?
                """,
                (run_id, json.dumps(merged, ensure_ascii=False, sort_keys=True), now, list_id),
            )
            return list_id, False
        conn.execute(
            """
            INSERT INTO offer_dispatch_lists (
                list_id, query_signature, query_id, calibration_version_id,
                state, lot_locked, run_id, payload_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                list_id,
                query_signature,
                str(payload.get("query_id", "")),
                version_id,
                DISPATCH_RESERVED,
                run_id,
                json.dumps(payload_to_store, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
    return list_id, True


def bind_lot_claims(
    gate: CalibrationVersionGateService,
    list_id: str,
    sku_claims: Sequence[dict[str, Any]],
) -> None:
    """Reserve warehouse lot claims for a list, rebinding only while still RESERVED.

    Once a list is lot-locked, dispatched, or suspended its claims are frozen: a replay or
    re-evaluation can never release them and let the same prescription double-claim lots.
    """
    now = _now_iso()
    with gate._store.transaction() as conn:  # noqa: SLF001
        list_row = conn.execute(
            "SELECT state FROM offer_dispatch_lists WHERE list_id = ?", (list_id,)
        ).fetchone()
        state = str(list_row["state"]) if list_row is not None else ""
        existing = conn.execute(
            "SELECT COUNT(*) AS n FROM warehouse_lot_claims WHERE list_id = ? AND state = 'ACTIVE'",
            (list_id,),
        ).fetchone()
        has_active = int(existing["n"]) > 0 if existing is not None else False
        if has_active and state != DISPATCH_RESERVED:
            return
        if has_active:
            conn.execute(
                "UPDATE warehouse_lot_claims SET state = 'REBOUND', updated_at = ? "
                "WHERE list_id = ? AND state = 'ACTIVE'",
                (now, list_id),
            )
        for claim in sku_claims:
            conn.execute(
                """
                INSERT OR REPLACE INTO warehouse_lot_claims (
                    claim_id, list_id, query_signature, sku_id, calibration_version_id,
                    depot_id, lot_code, claimed_units, state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?)
                """,
                (
                    canonical_sha256(
                        {
                            "list_id": list_id,
                            "sku_id": claim["sku_id"],
                            "depot_id": claim["depot_id"],
                            "lot_code": claim["lot_code"],
                        }
                    )[:24],
                    list_id,
                    str(claim.get("query_signature", "")),
                    str(claim["sku_id"]),
                    str(claim["calibration_version_id"]),
                    str(claim["depot_id"]),
                    str(claim["lot_code"]),
                    int(claim["claimed_units"]),
                    now,
                    now,
                ),
            )
        conn.execute(
            "UPDATE offer_dispatch_lists SET state = IFNULL(NULLIF(state, ''), ?), updated_at = ? WHERE list_id = ?",
            (DISPATCH_RESERVED, now, list_id),
        )


def lock_dispatch_list(gate: CalibrationVersionGateService, list_id: str) -> None:
    """Mark a reserved list as lot-locked once picking has committed the reservation."""
    with gate._store.transaction() as conn:  # noqa: SLF001
        row = conn.execute(
            "SELECT state FROM offer_dispatch_lists WHERE list_id = ?", (list_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"未知配货清单: {list_id}")
        state = str(row["state"])
        if state in (DISPATCH_LOT_LOCKED, DISPATCH_DISPATCHED):
            return
        if state != DISPATCH_RESERVED:
            raise DispatchListStateError(list_id, state, "LOCK")
        conn.execute(
            "UPDATE offer_dispatch_lists SET state = ?, lot_locked = 1, updated_at = ? WHERE list_id = ?",
            (DISPATCH_LOT_LOCKED, _now_iso(), list_id),
        )


def dispatch_list(gate: CalibrationVersionGateService, list_id: str) -> None:
    """Mark a lot-locked list as dispatched (出库); dispatched lists are never recalled."""
    with gate._store.transaction() as conn:  # noqa: SLF001
        row = conn.execute(
            "SELECT state FROM offer_dispatch_lists WHERE list_id = ?", (list_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"未知配货清单: {list_id}")
        state = str(row["state"])
        if state == DISPATCH_DISPATCHED:
            return
        if state != DISPATCH_LOT_LOCKED:
            raise DispatchListStateError(list_id, state, "DISPATCH")
        conn.execute(
            "UPDATE offer_dispatch_lists SET state = ?, updated_at = ? WHERE list_id = ?",
            (DISPATCH_DISPATCHED, _now_iso(), list_id),
        )
        conn.execute(
            "UPDATE warehouse_lot_claims SET state = 'CONSUMED', updated_at = ? "
            "WHERE list_id = ? AND state = 'ACTIVE'",
            (_now_iso(), list_id),
        )


def resolve_suspended_list(
    gate: CalibrationVersionGateService,
    list_id: str,
    decision: str,
    reviewer: str,
) -> dict[str, Any]:
    """Resolve one manually-reviewed suspended list without re-running scoring or re-claiming lots.

    ``decision`` is either:
    - ``RELEASE``: cancel the list and release its claims (new version will recompute later);
    - ``RESTORE``: restore the exact pre-switch state and version binding.
    """
    decision_norm = decision.strip().upper()
    if decision_norm not in {"RELEASE", "RESTORE"}:
        raise ValueError(f"不支持的人工复核处置: {decision}")
    with gate._store.transaction() as conn:  # noqa: SLF001
        row = conn.execute(
            "SELECT * FROM offer_dispatch_lists WHERE list_id = ?", (list_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"未知配货清单: {list_id}")
        if str(row["state"]) != DISPATCH_SUSPENDED:
            raise DispatchListStateError(list_id, str(row["state"]), "RESOLVE")
        previous_state = str(row["state_before_suspend"]) or DISPATCH_LOT_LOCKED
        if decision_norm == "RELEASE":
            conn.execute(
                "UPDATE warehouse_lot_claims SET state = 'RELEASED', updated_at = ? "
                "WHERE list_id = ? AND state = 'ACTIVE'",
                (_now_iso(), list_id),
            )
            new_state = DISPATCH_CANCELLED
        else:
            new_state = previous_state
        conn.execute(
            """
            UPDATE offer_dispatch_lists
            SET state = ?, state_before_suspend = '', pending_version_id = '', updated_at = ?
            WHERE list_id = ?
            """,
            (new_state, _now_iso(), list_id),
        )
        version_id = str(row["calibration_version_id"])
    return {
        "list_id": list_id,
        "decision": decision_norm,
        "reviewer": reviewer,
        "resulting_state": new_state,
        "restored_version_id": version_id,
    }
