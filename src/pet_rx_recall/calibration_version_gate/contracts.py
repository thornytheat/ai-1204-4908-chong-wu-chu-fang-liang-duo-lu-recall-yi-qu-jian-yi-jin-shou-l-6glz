"""Data contracts for governed calibration version review, activation, and switch scope."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pet_rx_recall.diet_score_calibrator.contracts import CalibrationConfig


VERSION_PENDING_REVIEW = "PENDING_REVIEW"
VERSION_REVIEWED_AUTHORIZED = "REVIEWED_AUTHORIZED"
VERSION_REVIEW_REJECTED = "REVIEW_REJECTED"

DISPATCH_RESERVED = "RESERVED"
DISPATCH_LOT_LOCKED = "LOT_LOCKED"
DISPATCH_DISPATCHED = "DISPATCHED"
DISPATCH_CANCELLED = "CANCELLED"
DISPATCH_SUSPENDED = "SUSPENDED"

SWITCH_MIGRATED = "MIGRATED"
SWITCH_CANCELLED_CLAIMS_RELEASED = "CANCELLED_CLAIMS_RELEASED"
SWITCH_SUSPENDED_MANUAL_REVIEW = "SUSPENDED_MANUAL_REVIEW"
SWITCH_UNTOUCHED_DISPATCHED = "UNTOUCHED_DISPATCHED"
SWITCH_UNTOUCHED_CURRENT = "UNTOUCHED_CURRENT"
SWITCH_ROLLED_BACK_IMMUTABLE = "ROLLED_BACK_IMMUTABLE"
SWITCH_RESTORED_PRIOR_STATE = "RESTORED_PRIOR_STATE"


class UnauthorizedCalibrationVersionError(PermissionError):
    """Raised when a version without review authorization is asked to score online."""

    def __init__(self, version_id: str, review_status: str) -> None:
        self.version_id = version_id
        self.review_status = review_status
        super().__init__(
            f"校准参数版本 {version_id} 未通过评审授权（当前状态 {review_status}），禁止参与线上评分"
        )


class UnknownCalibrationVersionError(ValueError):
    """Raised when a version id is not present in the governed registry."""

    def __init__(self, version_id: str) -> None:
        self.version_id = version_id
        super().__init__(f"未知校准参数版本: {version_id}")


class DispatchListStateError(ValueError):
    """Raised when an illegal dispatch-list lifecycle transition is attempted."""

    def __init__(self, list_id: str, current_state: str, action: str) -> None:
        self.list_id = list_id
        self.current_state = current_state
        self.action = action
        super().__init__(f"配货清单 {list_id} 当前状态 {current_state} 不允许执行 {action}")


@dataclass(frozen=True)
class CalibrationVersion:
    """Registered calibration parameter version with review and activation provenance."""

    version_id: str
    config: CalibrationConfig
    content_hash: str
    review_status: str
    reviewed_by: str
    reviewed_at: str
    review_note: str
    created_at: str
    is_active: bool
    activated_at: str
    previous_version_id: str | None

    @property
    def authorized(self) -> bool:
        return self.review_status == VERSION_REVIEWED_AUTHORIZED

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "parameters": self.config.to_dict(),
            "content_hash": self.content_hash,
            "review_status": self.review_status,
            "authorized": self.authorized,
            "reviewed_by": self.reviewed_by,
            "reviewed_at": self.reviewed_at,
            "review_note": self.review_note,
            "created_at": self.created_at,
            "is_active": self.is_active,
            "activated_at": self.activated_at,
            "previous_version_id": self.previous_version_id,
        }


@dataclass(frozen=True)
class LotClaim:
    """One reserved warehouse lot quantity bound to a dispatch list."""

    sku_id: str
    depot_id: str
    lot_code: str
    claimed_units: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "depot_id": self.depot_id,
            "lot_code": self.lot_code,
            "claimed_units": self.claimed_units,
        }


@dataclass(frozen=True)
class DispatchListRecord:
    """In-flight dispatch list carrying its bound calibration version and lot claims."""

    list_id: str
    query_signature: str
    query_id: str
    calibration_version_id: str
    state: str
    lot_locked: bool
    run_id: str
    payload: dict[str, Any]
    claims: tuple[dict[str, Any], ...]
    updated_at: str
    state_before_suspend: str = ""
    pending_version_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "list_id": self.list_id,
            "query_signature": self.query_signature,
            "query_id": self.query_id,
            "calibration_version_id": self.calibration_version_id,
            "state": self.state,
            "lot_locked": self.lot_locked,
            "run_id": self.run_id,
            "payload": dict(self.payload),
            "claims": [dict(item) for item in self.claims],
            "updated_at": self.updated_at,
            "state_before_suspend": self.state_before_suspend,
            "pending_version_id": self.pending_version_id,
        }


@dataclass(frozen=True)
class DispatchDisposition:
    """Per-list adjudication produced by one calibration version switch."""

    list_id: str
    query_id: str
    previous_version_id: str
    previous_state: str
    new_version_id: str
    resulting_state: str
    outcome: str
    allowed: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "list_id": self.list_id,
            "query_id": self.query_id,
            "previous_version_id": self.previous_version_id,
            "previous_state": self.previous_state,
            "new_version_id": self.new_version_id,
            "resulting_state": self.resulting_state,
            "outcome": self.outcome,
            "allowed": self.allowed,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SwitchReport:
    """Complete adjudicated scope of one calibration version switch."""

    switch_id: str
    from_version_id: str | None
    to_version_id: str
    status: str
    dispositions: tuple[DispatchDisposition, ...]
    counts: dict[str, int]
    executed_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "switch_id": self.switch_id,
            "from_version_id": self.from_version_id,
            "to_version_id": self.to_version_id,
            "status": self.status,
            "dispositions": [item.to_dict() for item in self.dispositions],
            "counts": dict(self.counts),
            "executed_at": self.executed_at,
        }
