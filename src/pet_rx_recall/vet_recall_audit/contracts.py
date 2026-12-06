"""Data contracts for M7 veterinary recall reconciliation ledger and atomic export."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ConservationCheckDetail:
    """Line-by-line conservation and disjointness verification diagnostics."""

    recalled_count: int
    compliant_count: int
    blocked_count: int
    count_equation_holds: bool
    disjoint_skus_hold: bool
    quota_lines_consistent: bool
    duplicate_skus: tuple[str, ...]
    overlapping_skus: tuple[str, ...]
    quota_mismatch_skus: tuple[str, ...]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ConservationCheckDetail:
        return cls(
            recalled_count=int(raw["recalled_count"]),
            compliant_count=int(raw["compliant_count"]),
            blocked_count=int(raw["blocked_count"]),
            count_equation_holds=bool(raw["count_equation_holds"]),
            disjoint_skus_hold=bool(raw["disjoint_skus_hold"]),
            quota_lines_consistent=bool(raw["quota_lines_consistent"]),
            duplicate_skus=tuple(str(item) for item in raw.get("duplicate_skus", [])),
            overlapping_skus=tuple(str(item) for item in raw.get("overlapping_skus", [])),
            quota_mismatch_skus=tuple(str(item) for item in raw.get("quota_mismatch_skus", [])),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "recalled_count": self.recalled_count,
            "compliant_count": self.compliant_count,
            "blocked_count": self.blocked_count,
            "count_equation_holds": self.count_equation_holds,
            "disjoint_skus_hold": self.disjoint_skus_hold,
            "quota_lines_consistent": self.quota_lines_consistent,
            "duplicate_skus": list(self.duplicate_skus),
            "overlapping_skus": list(self.overlapping_skus),
            "quota_mismatch_skus": list(self.quota_mismatch_skus),
        }


@dataclass(frozen=True)
class AuditReconciliationReport:
    """Persisted reconciliation ledger entry for one assembled recall run."""

    run_id: str
    query_id: str
    status_code: str
    permit_epoch_id: str
    permit_epoch_hash: str
    quarantine_epoch_id: str
    quarantine_epoch_hash: str
    composite_version_hash: str
    cache_status: str
    conserved: bool
    conservation: ConservationCheckDetail
    block_stage_counts: dict[str, int]
    block_code_counts: dict[str, int]
    total_allocated_units: int
    ledger_hash: str
    created_at: str
    calibration_version_id: str = ""
    replayed_existing: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AuditReconciliationReport:
        return cls(
            run_id=str(raw["run_id"]),
            query_id=str(raw["query_id"]),
            status_code=str(raw["status_code"]),
            permit_epoch_id=str(raw["permit_epoch_id"]),
            permit_epoch_hash=str(raw["permit_epoch_hash"]),
            quarantine_epoch_id=str(raw["quarantine_epoch_id"]),
            quarantine_epoch_hash=str(raw["quarantine_epoch_hash"]),
            composite_version_hash=str(raw["composite_version_hash"]),
            cache_status=str(raw["cache_status"]),
            conserved=bool(raw["conserved"]),
            conservation=ConservationCheckDetail.from_dict(raw["conservation"]),
            block_stage_counts={str(k): int(v) for k, v in raw.get("block_stage_counts", {}).items()},
            block_code_counts={str(k): int(v) for k, v in raw.get("block_code_counts", {}).items()},
            total_allocated_units=int(raw["total_allocated_units"]),
            ledger_hash=str(raw["ledger_hash"]),
            created_at=str(raw["created_at"]),
            calibration_version_id=str(raw.get("calibration_version_id", "")),
            replayed_existing=bool(raw.get("replayed_existing", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "query_id": self.query_id,
            "status_code": self.status_code,
            "permit_epoch_id": self.permit_epoch_id,
            "permit_epoch_hash": self.permit_epoch_hash,
            "quarantine_epoch_id": self.quarantine_epoch_id,
            "quarantine_epoch_hash": self.quarantine_epoch_hash,
            "composite_version_hash": self.composite_version_hash,
            "cache_status": self.cache_status,
            "conserved": self.conserved,
            "conservation": self.conservation.to_dict(),
            "block_stage_counts": dict(self.block_stage_counts),
            "block_code_counts": dict(self.block_code_counts),
            "total_allocated_units": self.total_allocated_units,
            "ledger_hash": self.ledger_hash,
            "created_at": self.created_at,
            "calibration_version_id": self.calibration_version_id,
            "replayed_existing": self.replayed_existing,
        }


@dataclass(frozen=True)
class AuditExportManifest:
    """Receipt emitted after atomically exporting the audit ledger to JSON."""

    run_id: str
    export_path: str
    file_sha256: str
    ledger_hash: str
    conserved: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "export_path": self.export_path,
            "file_sha256": self.file_sha256,
            "ledger_hash": self.ledger_hash,
            "conserved": self.conserved,
        }
