"""Public service facade for M6 offer assembly with SQLite WAL version-keyed cache invalidation."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

from pet_rx_recall.calibration_version_gate.contracts import (
    CalibrationVersion,
    UnauthorizedCalibrationVersionError,
)
from pet_rx_recall.calibration_version_gate.dispatch import (
    bind_lot_claims,
    find_frozen_replay,
    resolve_replay_list,
)
from pet_rx_recall.calibration_version_gate.gate import CalibrationVersionGateService
from pet_rx_recall.core.vet_store_db import VetStoreDB, canonical_sha256
from pet_rx_recall.diet_score_calibrator.service import DietScoreCalibratorService
from pet_rx_recall.pet_offer_assembler.contracts import AssembledOfferResult
from pet_rx_recall.pet_offer_assembler.offer_synthesizer import (
    summarize_block_reasons,
    synthesize_offers,
)
from pet_rx_recall.quarantine_region_gate.service import QuarantineRegionGateService
from pet_rx_recall.symptom_channel_recall.contracts import PetDietRecord, PetSymptomQuery
from pet_rx_recall.symptom_channel_recall.service import SymptomChannelRecallService
from pet_rx_recall.vet_permit_checker.service import VetPermitCheckerService
from pet_rx_recall.warehouse_lot_guard.contracts import WarehouseLotSpec
from pet_rx_recall.warehouse_lot_guard.service import WarehouseLotGuardService


class PetOfferAssemblerService:
    """Assembles compliant offers and automatically invalidates stale cache on upstream version changes."""

    def __init__(
        self,
        store: VetStoreDB,
        recall_service: SymptomChannelRecallService,
        calibrator_service: DietScoreCalibratorService,
        permit_service: VetPermitCheckerService,
        quarantine_service: QuarantineRegionGateService,
        warehouse_service: WarehouseLotGuardService,
        policy: dict[str, Any] | None = None,
        version_gate: CalibrationVersionGateService | None = None,
        record_dispatch: bool = True,
    ) -> None:
        self._store = store
        self._recall = recall_service
        self._calibrator = calibrator_service
        self._permit = permit_service
        self._quarantine = quarantine_service
        self._warehouse = warehouse_service
        self._policy = dict(policy or {})
        self._code_version = str(self._policy.get("code_version", "0.1.0"))
        self._policy_hash = str(self._policy.get("_policy_hash") or canonical_sha256(self._policy))
        self._version_gate = version_gate
        self._record_dispatch = record_dispatch

    def _resolve_scoring_version(
        self, calibration_version_id: str | None, enforce_authorization: bool
    ) -> CalibrationVersion | None:
        """Resolve the effective governed version; unreviewed versions are never scored online."""
        if self._version_gate is None:
            return None
        version = self._version_gate.resolve_scoring_version(calibration_version_id)
        if enforce_authorization and not version.authorized:
            raise UnauthorizedCalibrationVersionError(version.version_id, version.review_status)
        if calibration_version_id is not None or version.is_active:
            self._calibrator.load_version(version.config)
        return version

    def _query_fingerprint(self, query: PetSymptomQuery, enable_ips: bool) -> str:
        """Version-independent fingerprint identifying the exact prescription request."""
        return canonical_sha256({"query": query.to_dict(), "enable_ips": enable_ips})

    def _query_signature(self, query: PetSymptomQuery, enable_ips: bool, version_id: str = "") -> str:
        return canonical_sha256(
            {
                "query": query.to_dict(),
                "enable_ips": enable_ips,
                "calibration_version_id": version_id,
            }
        )

    def _read_cache(self, query_signature: str) -> tuple[str, dict[str, Any]] | None:
        with self._store.transaction() as conn:
            row = conn.execute(
                """
                SELECT composite_version_hash, payload_json
                FROM recall_offer_cache
                WHERE query_signature = ?
                """,
                (query_signature,),
            ).fetchone()
        if row is None:
            return None
        return str(row["composite_version_hash"]), json.loads(str(row["payload_json"]))

    def _write_cache(self, query_signature: str, composite_hash: str, result: AssembledOfferResult) -> None:
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
        with self._store.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO recall_offer_cache (
                    query_signature, composite_version_hash, payload_json, updated_at
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    query_signature,
                    composite_hash,
                    json.dumps(result.to_dict(), ensure_ascii=False),
                    now_iso,
                ),
            )

    def assemble(
        self,
        query: PetSymptomQuery,
        run_id: str | None = None,
        use_cache: bool = True,
        enable_ips: bool = True,
        scale_override: dict[str, float] | None = None,
        calibration_version_id: str | None = None,
        enforce_authorization: bool = True,
        record_dispatch: bool | None = None,
    ) -> AssembledOfferResult:
        """Assemble compliant prescription diet offers with  cache invalidation."""
        scoring_version = self._resolve_scoring_version(calibration_version_id, enforce_authorization)
        if self._version_gate is not None and scale_override is None:
            frozen = find_frozen_replay(self._version_gate, self._query_fingerprint(query, enable_ips))
            if frozen is not None:
                # Retrying a prescription whose list is lot-locked or suspended must replay the
                # frozen prior-version verdict: no re-scoring, no new list, no second lot claim.
                frozen_result = AssembledOfferResult.from_dict(frozen)
                return AssembledOfferResult(
                    **{
                        **frozen_result.__dict__,
                        "cache_status": "FROZEN_REPLAY",
                        "run_id": run_id or frozen_result.run_id,
                        "replayed_frozen_verdict": True,
                    }
                )
        permit_epoch = self._permit.get_active_epoch()
        quarantine_epoch = self._quarantine.get_active_epoch()
        query_sig = self._query_signature(
            query,
            enable_ips=enable_ips,
            version_id=scoring_version.version_id if scoring_version is not None else "",
        )
        calibration_hash = scoring_version.content_hash if scoring_version is not None else ""
        composite_hash = self._quarantine.build_cache_key(
            code_version=self._code_version,
            policy_hash=self._policy_hash,
            permit_epoch_hash=permit_epoch.content_hash,
            quarantine_epoch_hash=quarantine_epoch.content_hash,
            query_signature=query_sig,
            calibration_version_hash=calibration_hash,
        )

        cache_status = "BYPASSED"
        if use_cache and scale_override is None:
            cached = self._read_cache(query_sig)
            if cached is not None:
                cached_hash, cached_payload = cached
                if cached_hash == composite_hash:
                    cached_payload["cache_status"] = "CACHE_HIT"
                    if run_id:
                        cached_payload["run_id"] = run_id
                    return AssembledOfferResult.from_dict(cached_payload)
                cache_status = "INVALIDATED_RECOMPUTED"
            else:
                cache_status = "CACHE_MISS_COMPUTED"

        effective_run_id = run_id or f"run-{query.query_id}-{composite_hash[:8]}"
        recall_bundle = self._recall.recall(query, scale_override=scale_override)
        calibration_result = self._calibrator.fuse_bundle(recall_bundle, enable_ips=enable_ips)

        diet_lookup: dict[str, PetDietRecord] = {}
        permit_results = {}
        warehouse_plans = {}

        if not calibration_result.ood_rejected and calibration_result.candidates:
            for cand in calibration_result.candidates:
                diet = self._recall.get_diet(cand.sku_id)
                if diet is not None:
                    diet_lookup[cand.sku_id] = diet
                adjudication = self._permit.adjudicate(
                    sku_id=cand.sku_id,
                    species=query.species,
                    eval_timestamp=query.eval_timestamp,
                )
                permit_results[cand.sku_id] = adjudication

                if adjudication.allowed and diet is not None:
                    lots = [WarehouseLotSpec.from_dict(lot) for lot in diet.warehouse_lots]
                    plan = self._warehouse.evaluate_and_allocate(
                        sku_id=cand.sku_id,
                        lots=lots,
                        destination_region=query.destination_region,
                        species=query.species,
                        protein_sources=diet.protein_sources,
                        requested_units=query.requested_units,
                        eval_timestamp=query.eval_timestamp,
                        run_id=effective_run_id,
                        epoch_override=quarantine_epoch,
                    )
                    warehouse_plans[cand.sku_id] = plan

        assembled = synthesize_offers(
            run_id=effective_run_id,
            query=query,
            recall_bundle=recall_bundle,
            calibration_result=calibration_result,
            diet_lookup=diet_lookup,
            permit_results=permit_results,
            warehouse_plans=warehouse_plans,
            permit_epoch=permit_epoch,
            quarantine_epoch=quarantine_epoch,
            composite_version_hash=composite_hash,
            cache_status=cache_status,
        )

        should_record = self._record_dispatch if record_dispatch is None else record_dispatch
        dispatch_list_id = ""
        dispatch_state = ""
        if self._version_gate is not None and scoring_version is not None and should_record and scale_override is None:
            dispatch_list_id, dispatch_state = self._record_dispatch_list(
                query_sig,
                self._query_fingerprint(query, enable_ips),
                effective_run_id,
                assembled,
                scoring_version,
            )

        assembled = AssembledOfferResult(
            **{
                **assembled.__dict__,
                "calibration_version_id": scoring_version.version_id if scoring_version is not None else "",
                "calibration_version_hash": calibration_hash,
                "dispatch_list_id": dispatch_list_id,
                "dispatch_state": dispatch_state,
                "version_status": scoring_version.review_status if scoring_version is not None else "",
            }
        )

        if use_cache and scale_override is None:
            self._write_cache(query_sig, composite_hash, assembled)
        return assembled

    def _record_dispatch_list(
        self,
        query_sig: str,
        query_fingerprint: str,
        run_id: str,
        assembled: AssembledOfferResult,
        version: CalibrationVersion,
    ) -> tuple[str, str]:
        """Record (once) the in-flight dispatch list and its lot claims for this query+version."""
        assert self._version_gate is not None
        verdict = assembled.to_dict()
        verdict["calibration_version_id"] = version.version_id
        verdict["calibration_version_hash"] = version.content_hash
        verdict["version_status"] = version.review_status
        list_id, _created = resolve_replay_list(
            self._version_gate,
            query_signature=query_sig,
            version_id=version.version_id,
            run_id=run_id,
            payload={
                "query_id": assembled.query_id,
                "query_fingerprint": query_fingerprint,
                "run_id": run_id,
                "status_code": assembled.status_code,
                "composite_version_hash": assembled.composite_version_hash,
                "calibration_version_id": version.version_id,
            },
            verdict=verdict,
        )
        claims: list[dict[str, Any]] = []
        for offer in assembled.compliant_offers:
            for line in offer.allocations:
                claims.append(
                    {
                        "query_signature": query_sig,
                        "calibration_version_id": version.version_id,
                        "sku_id": offer.sku_id,
                        "depot_id": str(line["depot_id"]),
                        "lot_code": str(line["lot_code"]),
                        "claimed_units": int(line["allocated_units"]),
                    }
                )
        if claims:
            bind_lot_claims(self._version_gate, list_id, claims)
        record = self._version_gate.get_dispatch_list(list_id)
        return record.list_id, record.state

    @staticmethod
    def block_breakdown(result: AssembledOfferResult) -> dict[str, int]:
        return summarize_block_reasons(result.blocked_items)
