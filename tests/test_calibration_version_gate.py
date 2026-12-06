"""Unit tests for M8 governed calibration version switch and in-flight dispatch-list disposal."""

from __future__ import annotations

import unittest

from pet_rx_recall.calibration_version_gate.contracts import (
    DISPATCH_CANCELLED,
    DISPATCH_DISPATCHED,
    DISPATCH_LOT_LOCKED,
    DISPATCH_RESERVED,
    DISPATCH_SUSPENDED,
    SWITCH_CANCELLED_CLAIMS_RELEASED,
    SWITCH_SUSPENDED_MANUAL_REVIEW,
    SWITCH_UNTOUCHED_DISPATCHED,
    UnauthorizedCalibrationVersionError,
    VERSION_REVIEWED_AUTHORIZED,
)
from pet_rx_recall.calibration_version_gate.dispatch import (
    bind_lot_claims,
    dispatch_list,
    find_frozen_replay,
    lock_dispatch_list,
    resolve_replay_list,
    resolve_suspended_list,
)
from pet_rx_recall.calibration_version_gate.gate import CalibrationVersionGateService
from pet_rx_recall.core.vet_store_db import VetStoreDB, load_policy_config
from pet_rx_recall.diet_score_calibrator.contracts import CalibrationConfig

POLICY_PATH = "configs/vet_recall_policy.json"


def _variant_config(rrf_k: float) -> CalibrationConfig:
    base = CalibrationConfig.from_policy(load_policy_config(POLICY_PATH))
    return CalibrationConfig(
        rrf_k=rrf_k,
        channel_weights=dict(base.channel_weights),
        quantile_blend_alpha=base.quantile_blend_alpha,
        ips_position_gamma=base.ips_position_gamma,
        ips_min_propensity=base.ips_min_propensity,
        temperature=base.temperature,
        ood_energy_threshold=base.ood_energy_threshold,
        ood_min_coverage=base.ood_min_coverage,
        ece_bins=base.ece_bins,
    )


def _claim(sig: str, version: str, sku: str, depot: str, lot: str, units: int) -> dict:
    return {
        "query_signature": sig,
        "calibration_version_id": version,
        "sku_id": sku,
        "depot_id": depot,
        "lot_code": lot,
        "claimed_units": units,
    }


class TestCalibrationVersionGate(unittest.TestCase):
    def setUp(self) -> None:
        self.store = VetStoreDB(":memory:")
        self.gate = CalibrationVersionGateService(self.store)
        self.gate.activate_baseline_version(
            "cal-v1", _variant_config(45.0), reviewer="dr-baseline"
        )
        self.gate.register_version("cal-v2", _variant_config(52.0))

    def tearDown(self) -> None:
        self.store.close()

    def test_unreviewed_version_cannot_be_activated_or_scored(self) -> None:
        """A PENDING_REVIEW version is rejected for both switching and online scoring."""
        with self.assertRaises(UnauthorizedCalibrationVersionError):
            self.gate.switch_version("cal-v2")
        self.assertEqual(self.gate.active_version().version_id, "cal-v1")
        with self.assertRaises(UnauthorizedCalibrationVersionError):
            self.gate.scoring_version("cal-v2")

        # Rejected review also never unlocks scoring
        self.gate.review_version("cal-v2", "REVIEW_REJECTED", reviewer="dr-x", note="指标未达标")
        with self.assertRaises(UnauthorizedCalibrationVersionError):
            self.gate.switch_version("cal-v2")

        self.gate.review_version("cal-v2", VERSION_REVIEWED_AUTHORIZED, reviewer="dr-y")
        report = self.gate.switch_version("cal-v2")
        self.assertEqual(self.gate.active_version().version_id, "cal-v2")
        self.assertEqual(report.to_version_id, "cal-v2")

    def test_switch_scope_suspends_locked_dispatches_untouched_and_releases_reserved(self) -> None:
        """Switch adjudicates all three in-flight archetypes without invalidating locked lists."""
        locked_id, _ = resolve_replay_list(self.gate, "sig-locked", "cal-v1", "run-1", {"query_id": "Q1"})
        bind_lot_claims(self.gate, locked_id, [_claim("sig-locked", "cal-v1", "RX-CAN-RENAL-01", "WH-SH-01", "LOT-1", 6)])
        lock_dispatch_list(self.gate, locked_id)

        reserved_id, _ = resolve_replay_list(self.gate, "sig-reserved", "cal-v1", "run-2", {"query_id": "Q2"})
        bind_lot_claims(self.gate, reserved_id, [_claim("sig-reserved", "cal-v1", "RX-CAN-RENAL-02", "WH-SH-01", "LOT-2", 3)])

        dispatched_id, _ = resolve_replay_list(self.gate, "sig-dispatched", "cal-v1", "run-3", {"query_id": "Q3"})
        bind_lot_claims(self.gate, dispatched_id, [_claim("sig-dispatched", "cal-v1", "RX-FEL-URINARY-01", "WH-SH-01", "LOT-3", 4)])
        lock_dispatch_list(self.gate, dispatched_id)
        dispatch_list(self.gate, dispatched_id)

        self.gate.review_version("cal-v2", VERSION_REVIEWED_AUTHORIZED, reviewer="dr-y")
        report = self.gate.switch_version("cal-v2")

        by_list = {item.list_id: item for item in report.dispositions}
        self.assertEqual(by_list[locked_id].outcome, SWITCH_SUSPENDED_MANUAL_REVIEW)
        self.assertEqual(by_list[locked_id].resulting_state, DISPATCH_SUSPENDED)
        self.assertEqual(by_list[reserved_id].outcome, SWITCH_CANCELLED_CLAIMS_RELEASED)
        self.assertEqual(by_list[reserved_id].resulting_state, DISPATCH_CANCELLED)
        self.assertEqual(by_list[dispatched_id].outcome, SWITCH_UNTOUCHED_DISPATCHED)
        self.assertEqual(by_list[dispatched_id].resulting_state, DISPATCH_DISPATCHED)

        locked_record = self.gate.get_dispatch_list(locked_id)
        self.assertEqual(locked_record.calibration_version_id, "cal-v1")
        self.assertEqual(locked_record.pending_version_id, "cal-v2")
        self.assertEqual(len(locked_record.claims), 1)
        self.assertEqual(locked_record.claims[0]["claimed_units"], 6)

        reserved_record = self.gate.get_dispatch_list(reserved_id)
        self.assertEqual(reserved_record.claims, ())

        dispatched_record = self.gate.get_dispatch_list(dispatched_id)
        self.assertEqual(dispatched_record.state, DISPATCH_DISPATCHED)

    def test_switch_interruption_rolls_back_to_original_version_and_lists(self) -> None:
        """A fault mid-switch leaves the original active version and no half-migrated list."""
        locked_id, _ = resolve_replay_list(self.gate, "sig-locked", "cal-v1", "run-1", {"query_id": "Q1"})
        bind_lot_claims(self.gate, locked_id, [_claim("sig-locked", "cal-v1", "RX-CAN-RENAL-01", "WH-SH-01", "LOT-1", 6)])
        lock_dispatch_list(self.gate, locked_id)
        reserved_id, _ = resolve_replay_list(self.gate, "sig-reserved", "cal-v1", "run-2", {"query_id": "Q2"})
        bind_lot_claims(self.gate, reserved_id, [_claim("sig-reserved", "cal-v1", "RX-CAN-RENAL-02", "WH-SH-01", "LOT-2", 3)])

        self.gate.review_version("cal-v2", VERSION_REVIEWED_AUTHORIZED, reviewer="dr-y")
        before_state = {r.list_id: r.state for r in self.gate.list_open_dispatch_lists()}

        def boom(step: int) -> None:
            if step == 2:
                raise RuntimeError("switch interrupted")

        with self.assertRaises(RuntimeError):
            self.gate.execute_switch_once("cal-v2", fault_hook=boom)

        self.assertEqual(self.gate.active_version().version_id, "cal-v1")
        after_state = {r.list_id: r.state for r in self.gate.list_open_dispatch_lists()}
        self.assertEqual(before_state, after_state)
        self.assertEqual(self.gate.get_dispatch_list(reserved_id).calibration_version_id, "cal-v1")

        # Retrying after the interruption completes cleanly exactly once
        report = self.gate.execute_switch_once("cal-v2")
        self.assertEqual(self.gate.active_version().version_id, "cal-v2")
        self.assertEqual(report.to_version_id, "cal-v2")
        self.assertEqual(report.counts[SWITCH_SUSPENDED_MANUAL_REVIEW], 1)
        self.assertEqual(report.counts[SWITCH_CANCELLED_CLAIMS_RELEASED], 1)

    def test_rollback_restores_prior_version_and_keeps_suspended_prior_verdict(self) -> None:
        """Rolling back to the previous version restores its scoring parameters."""
        locked_id, _ = resolve_replay_list(self.gate, "sig-locked", "cal-v1", "run-1", {"query_id": "Q1"})
        bind_lot_claims(self.gate, locked_id, [_claim("sig-locked", "cal-v1", "RX-CAN-RENAL-01", "WH-SH-01", "LOT-1", 6)])
        lock_dispatch_list(self.gate, locked_id)
        self.gate.review_version("cal-v2", VERSION_REVIEWED_AUTHORIZED, reviewer="dr-y")
        self.gate.switch_version("cal-v2")

        rollback = self.gate.rollback_switch()
        self.assertEqual(rollback.to_version_id, "cal-v1")
        self.assertEqual(self.gate.active_version().version_id, "cal-v1")
        self.assertEqual(self.gate.active_version().config.rrf_k, 45.0)

        frozen = self.gate.get_dispatch_list(locked_id)
        self.assertEqual(frozen.calibration_version_id, "cal-v1")
        self.assertEqual(frozen.state, DISPATCH_SUSPENDED)

    def test_retry_review_reuses_list_and_never_double_claims_lots(self) -> None:
        """Re-running the same prescription under the same version is fully idempotent."""
        list_id, created = resolve_replay_list(self.gate, "sig-1", "cal-v1", "run-1", {"query_id": "Q1"})
        self.assertTrue(created)
        bind_lot_claims(self.gate, list_id, [_claim("sig-1", "cal-v1", "RX-CAN-RENAL-01", "WH-SH-01", "LOT-1", 6)])
        lock_dispatch_list(self.gate, list_id)

        same_id, created_again = resolve_replay_list(self.gate, "sig-1", "cal-v1", "run-1-retry", {"query_id": "Q1"})
        self.assertFalse(created_again)
        self.assertEqual(same_id, list_id)
        bind_lot_claims(self.gate, list_id, [_claim("sig-1", "cal-v1", "RX-CAN-RENAL-01", "WH-SH-01", "LOT-1", 6)])
        record = self.gate.get_dispatch_list(list_id)
        self.assertEqual(len(record.claims), 1)
        self.assertEqual(sum(c["claimed_units"] for c in record.claims), 6)
        self.assertEqual(record.state, DISPATCH_LOT_LOCKED)

    def test_suspended_list_replays_frozen_verdict_then_manual_release_or_restore(self) -> None:
        """Suspended lists replay the stored prior-version verdict and resolve only by review."""
        list_id, _ = resolve_replay_list(self.gate, "sig-1", "cal-v1", "run-1", {"query_id": "Q1"})
        verdict = {"run_id": "run-1", "query_id": "Q1", "status_code": "OK", "compliant_offers": [], "blocked_items": []}
        resolve_replay_list(
            self.gate, "sig-1", "cal-v1", "run-1",
            {"query_id": "Q1", "query_fingerprint": "fp-1"}, verdict=verdict,
        )
        bind_lot_claims(self.gate, list_id, [_claim("sig-1", "cal-v1", "RX-CAN-RENAL-01", "WH-SH-01", "LOT-1", 6)])
        lock_dispatch_list(self.gate, list_id)
        self.gate.review_version("cal-v2", VERSION_REVIEWED_AUTHORIZED, reviewer="dr-y")
        self.gate.switch_version("cal-v2")

        self.assertEqual(find_frozen_replay(self.gate, "fp-1"), verdict)

        restored = resolve_suspended_list(self.gate, list_id, "RESTORE", reviewer="dr-z")
        self.assertEqual(restored["resulting_state"], DISPATCH_LOT_LOCKED)
        self.assertEqual(restored["restored_version_id"], "cal-v1")
        self.assertEqual(len(self.gate.get_dispatch_list(list_id).claims), 1)

        list_id2, _ = resolve_replay_list(self.gate, "sig-2", "cal-v1", "run-2", {"query_id": "Q2"})
        bind_lot_claims(self.gate, list_id2, [_claim("sig-2", "cal-v1", "RX-CAN-RENAL-02", "WH-SH-01", "LOT-2", 3)])
        lock_dispatch_list(self.gate, list_id2)
        self.gate.switch_version("cal-v1")
        released = resolve_suspended_list(self.gate, list_id2, "RELEASE", reviewer="dr-z")
        self.assertEqual(released["resulting_state"], DISPATCH_CANCELLED)
        self.assertEqual(self.gate.get_dispatch_list(list_id2).claims, ())

    def test_registry_rejects_silent_parameter_overwrite(self) -> None:
        with self.assertRaises(ValueError):
            self.gate.register_version("cal-v2", _variant_config(60.0))


if __name__ == "__main__":
    unittest.main()
