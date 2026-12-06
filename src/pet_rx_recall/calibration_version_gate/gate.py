"""Governed calibration version registry, review authorization, and atomic version switch."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any, Callable, Sequence

from pet_rx_recall.calibration_version_gate.contracts import (
    DISPATCH_CANCELLED,
    DISPATCH_DISPATCHED,
    DISPATCH_LOT_LOCKED,
    DISPATCH_RESERVED,
    DISPATCH_SUSPENDED,
    SWITCH_CANCELLED_CLAIMS_RELEASED,
    SWITCH_SUSPENDED_MANUAL_REVIEW,
    SWITCH_UNTOUCHED_CURRENT,
    SWITCH_UNTOUCHED_DISPATCHED,
    VERSION_PENDING_REVIEW,
    VERSION_REVIEWED_AUTHORIZED,
    VERSION_REVIEW_REJECTED,
    CalibrationVersion,
    DispatchDisposition,
    DispatchListRecord,
    SwitchReport,
    UnauthorizedCalibrationVersionError,
    UnknownCalibrationVersionError,
)
from pet_rx_recall.core.vet_store_db import VetStoreDB, canonical_sha256
from pet_rx_recall.diet_score_calibrator.contracts import CalibrationConfig


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _row_to_version(row: Any) -> CalibrationVersion:
    return CalibrationVersion(
        version_id=str(row["version_id"]),
        config=CalibrationConfig.from_dict(json.loads(str(row["parameters_json"]))),
        content_hash=str(row["content_hash"]),
        review_status=str(row["review_status"]),
        reviewed_by=str(row["reviewed_by"]),
        reviewed_at=str(row["reviewed_at"]),
        review_note=str(row["review_note"]),
        created_at=str(row["created_at"]),
        is_active=bool(int(row["is_active"])),
        activated_at=str(row["activated_at"]),
        previous_version_id=row["previous_version_id"],
    )


class CalibrationVersionGateService:
    """Registers calibration parameter versions, enforces review authorization, and switches atomically."""

    def __init__(self, store: VetStoreDB) -> None:
        self._store = store

    # ------------------------------------------------------------------ registry
    def register_version(
        self,
        version_id: str,
        config: CalibrationConfig,
        created_at: str | None = None,
    ) -> CalibrationVersion:
        """Register a parameter version in PENDING_REVIEW state (never online-scoring eligible)."""
        if not version_id.strip():
            raise ValueError("校准参数版本号不能为空")
        ts = created_at or _now_iso()
        params = config.to_dict()
        content_hash = canonical_sha256({"version_id": version_id, "parameters": params})
        with self._store.transaction() as conn:
            existing = conn.execute(
                "SELECT content_hash FROM calibration_versions WHERE version_id = ?",
                (version_id,),
            ).fetchone()
            if existing is not None and str(existing["content_hash"]) != content_hash:
                raise ValueError(f"校准参数版本 {version_id} 已以不同参数注册，禁止静默覆盖")
            conn.execute(
                """
                INSERT OR IGNORE INTO calibration_versions (
                    version_id, parameters_json, content_hash, review_status,
                    created_at, is_active
                ) VALUES (?, ?, ?, ?, ?, 0)
                """,
                (
                    version_id,
                    json.dumps(params, ensure_ascii=False, sort_keys=True),
                    content_hash,
                    VERSION_PENDING_REVIEW,
                    ts,
                ),
            )
        return self.get_version(version_id)

    def get_version(self, version_id: str) -> CalibrationVersion:
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM calibration_versions WHERE version_id = ?", (version_id,)
            ).fetchone()
        if row is None:
            raise UnknownCalibrationVersionError(version_id)
        return _row_to_version(row)

    def list_versions(self) -> list[CalibrationVersion]:
        with self._store.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM calibration_versions ORDER BY created_at, version_id"
            ).fetchall()
        return [_row_to_version(row) for row in rows]

    def review_version(
        self,
        version_id: str,
        decision: str,
        reviewer: str,
        note: str = "",
        reviewed_at: str | None = None,
    ) -> CalibrationVersion:
        """Record an explicit review decision; only REVIEWED_AUTHORIZED unlocks online scoring."""
        decision_norm = decision.strip().upper()
        if decision_norm not in {VERSION_REVIEWED_AUTHORIZED, VERSION_REVIEW_REJECTED}:
            raise ValueError(f"不支持的评审结论: {decision}")
        if not reviewer.strip():
            raise ValueError("评审人不能为空，未评审授权版本不得生效")
        ts = reviewed_at or _now_iso()
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT version_id, is_active FROM calibration_versions WHERE version_id = ?",
                (version_id,),
            ).fetchone()
            if row is None:
                raise UnknownCalibrationVersionError(version_id)
            if decision_norm == VERSION_REVIEW_REJECTED and int(row["is_active"]) == 1:
                raise ValueError(f"活跃校准版本 {version_id} 不能直接评审驳回，请先切换/回滚")
            conn.execute(
                """
                UPDATE calibration_versions
                SET review_status = ?, reviewed_by = ?, reviewed_at = ?, review_note = ?
                WHERE version_id = ?
                """,
                (decision_norm, reviewer.strip(), ts, note, version_id),
            )
        return self.get_version(version_id)

    def active_version(self) -> CalibrationVersion | None:
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM calibration_versions WHERE is_active = 1 LIMIT 1"
            ).fetchone()
        return None if row is None else _row_to_version(row)

    def scoring_version(self, version_id: str) -> CalibrationVersion:
        """Return a version usable for live scoring, refusing unreviewed versions."""
        version = self.get_version(version_id)
        if not version.authorized:
            raise UnauthorizedCalibrationVersionError(version.version_id, version.review_status)
        return version

    def resolve_scoring_version(self, version_id: str | None) -> CalibrationVersion:
        """Resolve the effective scoring version; unreviewed versions are never online-scorable."""
        if version_id is None:
            active = self.active_version()
            if active is None:
                raise ValueError("尚未激活任何校准参数版本，线上评分不可用")
            return self.scoring_version(active.version_id)
        return self.scoring_version(version_id)

    # ------------------------------------------------------------- dispatch lists
    _OPEN_STATES = (DISPATCH_RESERVED, DISPATCH_LOT_LOCKED, DISPATCH_SUSPENDED)
    _SCOPED_STATES = _OPEN_STATES + (DISPATCH_DISPATCHED,)

    def list_open_dispatch_lists(self) -> list[DispatchListRecord]:
        return self._load_dispatch_lists(self._OPEN_STATES)

    def list_scoped_dispatch_lists(self) -> list[DispatchListRecord]:
        """All lists the switch must adjudicate: open ones plus already-dispatched ones (read-only)."""
        return self._load_dispatch_lists(self._SCOPED_STATES)

    def _load_dispatch_lists(self, states: Sequence[str]) -> list[DispatchListRecord]:
        with self._store.transaction() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM offer_dispatch_lists
                WHERE state IN ({",".join("?" for _ in states)})
                ORDER BY updated_at, list_id
                """,
                tuple(states),
            ).fetchall()
            claims_by_list = self._load_claims(conn, [str(r["list_id"]) for r in rows])
        return [self._row_to_dispatch(row, claims_by_list.get(str(row["list_id"]), ())) for row in rows]

    def get_dispatch_list(self, list_id: str) -> DispatchListRecord:
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM offer_dispatch_lists WHERE list_id = ?", (list_id,)
            ).fetchone()
            claims = self._load_claims(conn, [list_id]) if row is not None else {}
        if row is None:
            raise ValueError(f"未知配货清单: {list_id}")
        return self._row_to_dispatch(row, claims.get(list_id, ()))

    def _load_claims(self, conn: Any, list_ids: Sequence[str]) -> dict[str, tuple[dict[str, Any], ...]]:
        if not list_ids:
            return {}
        placeholders = ",".join("?" for _ in list_ids)
        rows = conn.execute(
            f"""
            SELECT list_id, sku_id, depot_id, lot_code, claimed_units
            FROM warehouse_lot_claims
            WHERE state = 'ACTIVE' AND list_id IN ({placeholders})
            ORDER BY list_id, sku_id, depot_id, lot_code
            """,
            tuple(list_ids),
        ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(str(row["list_id"]), []).append(
                {
                    "sku_id": str(row["sku_id"]),
                    "depot_id": str(row["depot_id"]),
                    "lot_code": str(row["lot_code"]),
                    "claimed_units": int(row["claimed_units"]),
                }
            )
        return {key: tuple(value) for key, value in grouped.items()}

    @staticmethod
    def _row_to_dispatch(row: Any, claims: tuple[dict[str, Any], ...]) -> DispatchListRecord:
        return DispatchListRecord(
            list_id=str(row["list_id"]),
            query_signature=str(row["query_signature"]),
            query_id=str(row["query_id"]),
            calibration_version_id=str(row["calibration_version_id"]),
            state=str(row["state"]),
            lot_locked=bool(int(row["lot_locked"])),
            run_id=str(row["run_id"]),
            payload=dict(json.loads(str(row["payload_json"]))),
            claims=claims,
            updated_at=str(row["updated_at"]),
            state_before_suspend=str(row["state_before_suspend"]),
            pending_version_id=str(row["pending_version_id"]),
        )

    @staticmethod
    def _classify(record: DispatchListRecord, incoming_id: str) -> tuple[str, str, str]:
        """Return (outcome, resulting_state, reason) for one in-flight list."""
        if record.state == DISPATCH_DISPATCHED:
            return (
                SWITCH_UNTOUCHED_DISPATCHED,
                DISPATCH_DISPATCHED,
                "清单已出库，保持原版本判定且不回收；新版本只影响后续新单",
            )
        if record.state == DISPATCH_SUSPENDED:
            return (
                SWITCH_SUSPENDED_MANUAL_REVIEW,
                DISPATCH_SUSPENDED,
                "清单已处于人工复核冻结状态，保持原版本判定等待复核结论",
            )
        if record.state == DISPATCH_LOT_LOCKED or record.lot_locked:
            return (
                SWITCH_SUSPENDED_MANUAL_REVIEW,
                DISPATCH_SUSPENDED,
                "仓批已锁定但未出库，冻结原版本判定并转人工复核；不重评、不重分配，避免同处方重抢仓批",
            )
        if record.calibration_version_id == incoming_id:
            return (
                SWITCH_UNTOUCHED_CURRENT,
                DISPATCH_RESERVED,
                "清单已绑定目标版本且仅预留未锁仓，无需迁移",
            )
        return (
            SWITCH_CANCELLED_CLAIMS_RELEASED,
            DISPATCH_CANCELLED,
            "清单仅预留未锁仓，作废旧版本清单并释放配额，由新版本对后续新单重算",
        )

    # --------------------------------------------------- one-shot switch execution
    def execute_switch_once(
        self,
        to_version_id: str,
        switched_at: str | None = None,
        fault_hook: Callable[[int], None] | None = None,
    ) -> SwitchReport:
        """Idempotent wrapper around :meth:`switch_version` keyed by the target version."""
        incoming = self.scoring_version(to_version_id)
        ts = switched_at or _now_iso()
        switch_id = canonical_sha256({"to_version_id": incoming.version_id, "executed_at": ts})[:24]
        prior = self._switch_event(switch_id)
        if prior is not None:
            return prior
        prior_active = self.active_version()
        try:
            return self.switch_version(
                to_version_id,
                switched_at=ts,
                fault_hook=fault_hook,
                switch_id=switch_id,
            )
        except Exception:
            # Defense in depth: an interrupted switch must leave the original version judging.
            current = self.active_version()
            if prior_active is not None and current is not None and current.version_id != prior_active.version_id:
                self.switch_version(prior_active.version_id)
            raise

    def _switch_event(self, switch_id: str) -> SwitchReport | None:
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT report_json FROM calibration_switch_events WHERE event_id = ?", (switch_id,)
            ).fetchone()
        if row is None:
            return None
        raw = json.loads(str(row["report_json"]))
        return SwitchReport(
            switch_id=str(raw["switch_id"]),
            from_version_id=raw.get("from_version_id"),
            to_version_id=str(raw["to_version_id"]),
            status=str(raw["status"]),
            dispositions=tuple(DispatchDisposition(**item) for item in raw.get("dispositions", [])),
            counts=dict(raw.get("counts", {})),
            executed_at=str(raw["executed_at"]),
        )

    # ---------------------------------------------------------------- adjudication
    def adjudicate_switch(self, to_version_id: str) -> list[DispatchDisposition]:
        """Classify every in-flight list's fate under the incoming version without mutating state."""
        incoming = self.scoring_version(to_version_id)
        dispositions: list[DispatchDisposition] = []
        for record in self.list_scoped_dispatch_lists():
            outcome, resulting, reason = self._classify(record, incoming.version_id)
            dispositions.append(
                DispatchDisposition(
                    list_id=record.list_id,
                    query_id=record.query_id,
                    previous_version_id=record.calibration_version_id,
                    previous_state=record.state,
                    new_version_id=incoming.version_id,
                    resulting_state=resulting,
                    outcome=outcome,
                    allowed=outcome != SWITCH_CANCELLED_CLAIMS_RELEASED,
                    reason=reason,
                )
            )
        return dispositions

    # ------------------------------------------------------------------- switch
    def switch_version(
        self,
        to_version_id: str,
        switched_at: str | None = None,
        fault_hook: Callable[[int], None] | None = None,
        switch_id: str | None = None,
    ) -> SwitchReport:
        """Atomically activate an authorized version and adjudicate all in-flight dispatch lists.

        The whole switch runs in one SQLite transaction: either the new version becomes active
        together with every list disposition and released claim, or nothing changes at all.
        ``fault_hook`` exists solely to inject an interruption point in failure-path tests.
        """
        incoming = self.scoring_version(to_version_id)
        ts = switched_at or _now_iso()
        with self._store.transaction() as conn:
            current_row = conn.execute(
                "SELECT version_id FROM calibration_versions WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            current_id = str(current_row["version_id"]) if current_row is not None else None

            list_rows = conn.execute(
                f"""
                SELECT * FROM offer_dispatch_lists
                WHERE state IN ({",".join("?" for _ in self._SCOPED_STATES)})
                ORDER BY updated_at, list_id
                """,
                self._SCOPED_STATES,
            ).fetchall()
            claims_by_list = self._load_claims(conn, [str(r["list_id"]) for r in list_rows])

            dispositions: list[DispatchDisposition] = []
            counts: dict[str, int] = {}
            step = 0
            for row in list_rows:
                record = self._row_to_dispatch(row, claims_by_list.get(str(row["list_id"]), ()))
                outcome, new_state, reason = self._classify(record, incoming.version_id)
                counts[outcome] = counts.get(outcome, 0) + 1

                if new_state != record.state:
                    if new_state == DISPATCH_SUSPENDED:
                        state_before = record.state
                        bound_version = record.calibration_version_id
                        pending_version = incoming.version_id
                        locked = 1
                    else:
                        state_before = ""
                        bound_version = incoming.version_id
                        pending_version = ""
                        locked = int(row["lot_locked"])
                    conn.execute(
                        """
                        UPDATE offer_dispatch_lists
                        SET state = ?, calibration_version_id = ?, lot_locked = ?,
                            state_before_suspend = ?, pending_version_id = ?, updated_at = ?
                        WHERE list_id = ?
                        """,
                        (
                            new_state,
                            bound_version,
                            locked,
                            state_before,
                            pending_version,
                            ts,
                            record.list_id,
                        ),
                    )
                if outcome == SWITCH_CANCELLED_CLAIMS_RELEASED:
                    conn.execute(
                        "UPDATE warehouse_lot_claims SET state = 'RELEASED', updated_at = ? "
                        "WHERE list_id = ? AND state = 'ACTIVE'",
                        (ts, record.list_id),
                    )
                dispositions.append(
                    DispatchDisposition(
                        list_id=record.list_id,
                        query_id=record.query_id,
                        previous_version_id=record.calibration_version_id,
                        previous_state=record.state,
                        new_version_id=incoming.version_id,
                        resulting_state=new_state,
                        outcome=outcome,
                        allowed=outcome != SWITCH_CANCELLED_CLAIMS_RELEASED,
                        reason=reason,
                    )
                )
                step += 1
                if fault_hook is not None:
                    fault_hook(step)

            conn.execute("UPDATE calibration_versions SET is_active = 0")
            conn.execute(
                """
                UPDATE calibration_versions
                SET is_active = 1, activated_at = ?, previous_version_id = ?
                WHERE version_id = ?
                """,
                (ts, current_id, incoming.version_id),
            )

            status = (
                "SUSPENDED_PARTIAL"
                if any(d.resulting_state == DISPATCH_SUSPENDED for d in dispositions)
                else "COMPLETED"
            )
            switch_basis = {
                "from_version_id": current_id,
                "to_version_id": incoming.version_id,
                "status": status,
                "counts": counts,
                "list_ids": [d.list_id for d in dispositions],
            }
            if switch_id is None:
                switch_id = canonical_sha256(switch_basis)[:24]
            report = SwitchReport(
                switch_id=switch_id,
                from_version_id=current_id,
                to_version_id=incoming.version_id,
                status=status,
                dispositions=tuple(dispositions),
                counts=counts,
                executed_at=ts,
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO calibration_switch_events (
                    event_id, from_version_id, to_version_id, status, report_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    switch_id,
                    current_id,
                    incoming.version_id,
                    status,
                    json.dumps(report.to_dict(), ensure_ascii=False),
                    ts,
                ),
            )
        return report

    def activate_baseline_version(
        self,
        version_id: str,
        config: CalibrationConfig,
        reviewer: str,
        note: str = "基线校准参数版本评审授权",
        switched_at: str | None = None,
    ) -> SwitchReport:
        """Register and activate the very first authorized baseline version (no prior active).

        This is the only path that can create an active version without a predecessor; it still
        requires an explicit reviewer because unreviewed versions must never score online.
        """
        existing = self.active_version()
        if existing is not None:
            raise ValueError(f"已存在活跃校准版本 {existing.version_id}，基线激活只能执行一次")
        self.register_version(version_id, config)
        version = self.review_version(version_id, VERSION_REVIEWED_AUTHORIZED, reviewer, note)
        if not version.authorized:
            raise UnauthorizedCalibrationVersionError(version.version_id, version.review_status)
        ts = switched_at or _now_iso()
        with self._store.transaction() as conn:
            conn.execute(
                """
                UPDATE calibration_versions
                SET is_active = 1, activated_at = ?, previous_version_id = NULL
                WHERE version_id = ?
                """,
                (ts, version_id),
            )
        active = self.get_version(version_id)
        return SwitchReport(
            switch_id=canonical_sha256(
                {"baseline": version_id, "activated_at": ts}
            )[:24],
            from_version_id=None,
            to_version_id=version_id,
            status="BASELINE_ACTIVATED",
            dispositions=(),
            counts={},
            executed_at=ts,
        )

    def rollback_switch(self, switched_at: str | None = None) -> SwitchReport:
        """Restore the previously active authorized version and re-adjudicate affected lists."""
        active = self.active_version()
        if active is None:
            raise ValueError("当前没有活跃校准版本，无法回滚")
        if not active.previous_version_id:
            raise ValueError("当前活跃校准版本无前序版本，无法回滚")
        return self.switch_version(active.previous_version_id, switched_at=switched_at)

    def last_switch_report(self) -> SwitchReport | None:
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT report_json FROM calibration_switch_events ORDER BY created_at DESC, event_id DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        raw = json.loads(str(row["report_json"]))
        return SwitchReport(
            switch_id=str(raw["switch_id"]),
            from_version_id=raw.get("from_version_id"),
            to_version_id=str(raw["to_version_id"]),
            status=str(raw["status"]),
            dispositions=tuple(DispatchDisposition(**item) for item in raw.get("dispositions", [])),
            counts=dict(raw.get("counts", {})),
            executed_at=str(raw["executed_at"]),
        )
