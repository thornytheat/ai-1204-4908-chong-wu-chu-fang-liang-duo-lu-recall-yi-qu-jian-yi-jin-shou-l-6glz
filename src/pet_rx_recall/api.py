"""Stdlib ThreadingHTTPServer API and pure dispatch router for pet_rx_recall."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from pet_rx_recall.calibration_version_gate.contracts import (
    VERSION_REVIEWED_AUTHORIZED,
    VERSION_REVIEW_REJECTED,
    UnauthorizedCalibrationVersionError,
)
from pet_rx_recall.calibration_version_gate.dispatch import (
    dispatch_list,
    lock_dispatch_list,
    resolve_suspended_list,
)
from pet_rx_recall.calibration_version_gate.gate import CalibrationVersionGateService
from pet_rx_recall.core.vet_store_db import (
    DEFAULT_DATA_DIR,
    DEFAULT_POLICY_PATH,
    VetStoreDB,
    load_calibration_versions,
    load_policy_config,
)
from pet_rx_recall.diet_score_calibrator.contracts import CalibrationConfig
from pet_rx_recall.diet_score_calibrator.service import DietScoreCalibratorService
from pet_rx_recall.pet_offer_assembler.contracts import AssembledOfferResult
from pet_rx_recall.pet_offer_assembler.service import PetOfferAssemblerService
from pet_rx_recall.quarantine_region_gate.contracts import QuarantineRestriction
from pet_rx_recall.quarantine_region_gate.service import QuarantineRegionGateService
from pet_rx_recall.symptom_channel_recall.contracts import PetSymptomQuery
from pet_rx_recall.symptom_channel_recall.service import SymptomChannelRecallService
from pet_rx_recall.vet_permit_checker.service import VetPermitCheckerService
from pet_rx_recall.vet_recall_audit.service import VetRecallAuditService
from pet_rx_recall.warehouse_lot_guard.contracts import WarehouseLotSpec
from pet_rx_recall.warehouse_lot_guard.service import WarehouseLotGuardService


ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness probe and active SQLite epoch digest"},
    {"method": "GET", "path": "/routes", "summary": "List all registered veterinary recall HTTP endpoints"},
    {"method": "POST", "path": "/api/recall/channels", "summary": "M1 multi-channel symptom/nutrient/clinic recall"},
    {"method": "POST", "path": "/api/calibrator/fuse", "summary": "M2 RRF/quantile fusion, temperature calibration, and OOD gate"},
    {"method": "POST", "path": "/api/permits/adjudicate", "summary": "M3 veterinary permit rule priority & window overlap check"},
    {"method": "GET", "path": "/api/quarantine/active", "summary": "M4 active epidemic quarantine restriction epoch"},
    {"method": "POST", "path": "/api/quarantine/publish", "summary": "M4 publish new epidemic quarantine epoch to SQLite WAL"},
    {"method": "POST", "path": "/api/warehouse/allocate", "summary": "M5 near-expiry filter & Largest Remainder quota allocation"},
    {"method": "POST", "path": "/api/offers/assemble", "summary": "M6 full compliance offer assembly with cache invalidation"},
    {"method": "POST", "path": "/api/audit/reconcile", "summary": "M7 reconcile candidate conservation and optionally export JSON"},
    {"method": "GET", "path": "/api/audit/ledger", "summary": "M7 query persisted SQLite WAL audit reconciliation ledger"},
    {"method": "GET", "path": "/api/calibration/versions", "summary": "M8 list governed calibration parameter versions and review status"},
    {"method": "POST", "path": "/api/calibration/versions", "summary": "M8 register a pending-review calibration parameter version"},
    {"method": "POST", "path": "/api/calibration/review", "summary": "M8 record review authorization/rejection for a version"},
    {"method": "GET", "path": "/api/calibration/switch/plan", "summary": "M8 dry-run adjudication of every in-flight dispatch list"},
    {"method": "POST", "path": "/api/calibration/switch", "summary": "M8 atomically switch active version and dispose in-flight lists"},
    {"method": "POST", "path": "/api/calibration/rollback", "summary": "M8 restore prior active version after an interrupted switch"},
    {"method": "GET", "path": "/api/dispatch/lists", "summary": "M8 query in-flight dispatch lists, their version binding, and lot claims"},
    {"method": "POST", "path": "/api/dispatch/transition", "summary": "M8 lock or dispatch a list so switches never double-claim lots"},
    {"method": "POST", "path": "/api/dispatch/resolve", "summary": "M8 manually restore or release a suspended list"},
)


@dataclass
class PetRxRuntime:
    """Wired runtime container holding all seven domain services and SQLite WAL store."""

    store: VetStoreDB
    policy: dict[str, Any]
    data_dir: Path
    recall_svc: SymptomChannelRecallService
    calibrator_svc: DietScoreCalibratorService
    permit_svc: VetPermitCheckerService
    quarantine_svc: QuarantineRegionGateService
    warehouse_svc: WarehouseLotGuardService
    assembler_svc: PetOfferAssemblerService
    audit_svc: VetRecallAuditService
    version_gate_svc: CalibrationVersionGateService

    @classmethod
    def bootstrap(
        cls,
        db_path: str | Path = ":memory:",
        policy_path: str | Path | None = None,
        data_dir: str | Path | None = None,
        quarantine_section: str = "initial_epoch",
    ) -> PetRxRuntime:
        resolved_data = Path(data_dir) if data_dir else Path(os.environ.get("PET_RX_DATA_DIR", DEFAULT_DATA_DIR))
        resolved_policy = policy_path or os.environ.get("PET_RX_POLICY_PATH", DEFAULT_POLICY_PATH)
        policy = load_policy_config(resolved_policy)
        store = VetStoreDB(db_path=db_path)
        version_gate_svc = CalibrationVersionGateService(store)
        _bootstrap_calibration_versions(version_gate_svc, resolved_policy)

        recall_svc = SymptomChannelRecallService.from_catalog_file(
            resolved_data / "rx_diet_catalog.json", policy=policy
        )
        calibrator_svc = DietScoreCalibratorService.from_policy(policy=policy)
        permit_svc = VetPermitCheckerService.from_policy(store=store, policy=policy)
        quarantine_svc = QuarantineRegionGateService(store=store)
        warehouse_svc = WarehouseLotGuardService.from_policy(
            store=store, quarantine_service=quarantine_svc, policy=policy
        )
        assembler_svc = PetOfferAssemblerService(
            store=store,
            recall_service=recall_svc,
            calibrator_service=calibrator_svc,
            permit_service=permit_svc,
            quarantine_service=quarantine_svc,
            warehouse_service=warehouse_svc,
            policy=policy,
            version_gate=version_gate_svc,
        )
        audit_svc = VetRecallAuditService(store=store)

        permit_svc.load_registry_file(resolved_data / "vet_permit_registry.json")
        quarantine_svc.load_epoch_from_file(
            resolved_data / "quarantine_restrictions.json", section=quarantine_section
        )

        active = version_gate_svc.active_version()
        if active is not None and active.authorized:
            calibrator_svc.load_version(active.config)

        return cls(
            store=store,
            policy=policy,
            data_dir=resolved_data,
            recall_svc=recall_svc,
            calibrator_svc=calibrator_svc,
            permit_svc=permit_svc,
            quarantine_svc=quarantine_svc,
            warehouse_svc=warehouse_svc,
            assembler_svc=assembler_svc,
            audit_svc=audit_svc,
            version_gate_svc=version_gate_svc,
        )

    def close(self) -> None:
        self.store.close()


def _bootstrap_calibration_versions(
    gate: CalibrationVersionGateService, policy_path: str | Path
) -> None:
    """Register declared calibration versions; activate the authorized baseline only once.

    A version missing a review authorization can never become active, so bootstrap activates at
    most one ``REVIEWED_AUTHORIZED`` version and leaves all others pending for explicit review.
    """
    declared = load_calibration_versions(policy_path)
    if not declared:
        return
    if gate.active_version() is not None:
        for item in declared:
            version_id = str(item["version_id"])
            config = CalibrationConfig.from_dict(dict(item.get("parameters", {})))
            gate.register_version(version_id, config, created_at=item.get("created_at"))
        return

    baseline_candidates = [
        item for item in declared if str(item.get("review_status", "")).upper() == VERSION_REVIEWED_AUTHORIZED
    ]
    if not baseline_candidates:
        for item in declared:
            gate.register_version(
                str(item["version_id"]),
                CalibrationConfig.from_dict(dict(item.get("parameters", {}))),
                created_at=item.get("created_at"),
            )
        return

    baseline = baseline_candidates[0]
    gate.activate_baseline_version(
        str(baseline["version_id"]),
        CalibrationConfig.from_dict(dict(baseline.get("parameters", {}))),
        reviewer=str(baseline.get("reviewed_by") or "bootstrap"),
        note=str(baseline.get("review_note") or ""),
    )
    for item in declared:
        version_id = str(item["version_id"])
        if version_id == str(baseline["version_id"]):
            continue
        gate.register_version(
            version_id,
            CalibrationConfig.from_dict(dict(item.get("parameters", {}))),
            created_at=item.get("created_at"),
        )
        declared_status = str(item.get("review_status", "")).upper()
        if declared_status == VERSION_REVIEW_REJECTED:
            gate.review_version(
                version_id,
                VERSION_REVIEW_REJECTED,
                reviewer=str(item.get("reviewed_by") or "bootstrap"),
                note=str(item.get("review_note") or ""),
            )
        elif declared_status == VERSION_REVIEWED_AUTHORIZED:
            gate.review_version(
                version_id,
                VERSION_REVIEWED_AUTHORIZED,
                reviewer=str(item.get("reviewed_by") or "bootstrap"),
                note=str(item.get("review_note") or ""),
            )


def _count_outcomes(dispositions: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in dispositions:
        counts[item.outcome] = counts.get(item.outcome, 0) + 1
    return counts


def dispatch(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    runtime: PetRxRuntime | None = None,
) -> tuple[int, dict[str, Any]]:
    """Pure HTTP route dispatcher callable directly in tests or by ThreadingHTTPServer."""
    verb = method.upper().strip()
    parsed = urlparse(path)
    route = parsed.path.rstrip("/") or "/"
    query_params = parse_qs(parsed.query)
    body = dict(payload or {})

    owned_runtime = runtime is None
    rt = runtime if runtime is not None else PetRxRuntime.bootstrap(db_path=":memory:")
    try:
        if verb == "GET" and route == "/healthz":
            permit_ep = rt.permit_svc.get_active_epoch()
            quarantine_ep = rt.quarantine_svc.get_active_epoch()
            return 200, {
                "status": "ok",
                "service": "pet_rx_recall",
                "journal_mode": rt.store.journal_mode(),
                "policy_version": rt.policy.get("policy_version", "unknown"),
                "permit_epoch": permit_ep.epoch_id,
                "quarantine_epoch": quarantine_ep.epoch_id,
            }

        if verb == "GET" and route == "/routes":
            return 200, {"routes": list(ROUTE_CATALOG), "count": len(ROUTE_CATALOG)}

        if verb == "POST" and route == "/api/recall/channels":
            query = PetSymptomQuery.from_dict(body)
            top_k = int(body["top_k"]) if "top_k" in body else None
            scale_override = body.get("scale_override")
            bundle = rt.recall_svc.recall(query, top_k=top_k, scale_override=scale_override)
            return 200, bundle.to_dict()

        if verb == "POST" and route == "/api/calibrator/fuse":
            query = PetSymptomQuery.from_dict(body)
            enable_ips = bool(body.get("enable_ips", True))
            scale_override = body.get("scale_override")
            bundle = rt.recall_svc.recall(query, scale_override=scale_override)
            fused = rt.calibrator_svc.fuse_bundle(bundle, enable_ips=enable_ips)
            return 200, fused.to_dict()

        if verb == "POST" and route == "/api/permits/adjudicate":
            sku_id = str(body["sku_id"])
            species = str(body.get("species", "canine"))
            eval_ts = str(body.get("eval_timestamp", "2026-12-04T08:00:00Z"))
            verdict = rt.permit_svc.adjudicate(sku_id=sku_id, species=species, eval_timestamp=eval_ts)
            return 200, verdict.to_dict()

        if verb == "GET" and route == "/api/quarantine/active":
            return 200, rt.quarantine_svc.get_active_epoch().to_dict()

        if verb == "POST" and route == "/api/quarantine/publish":
            epoch_id = str(body["epoch_id"])
            hierarchy = dict(body.get("region_hierarchy", {}))
            restrictions = [
                QuarantineRestriction.from_dict(item) for item in body.get("restrictions", [])
            ]
            published = rt.quarantine_svc.publish_epoch(
                epoch_id=epoch_id,
                region_hierarchy=hierarchy,
                restrictions=restrictions,
                published_at=body.get("published_at"),
            )
            return 200, published.to_dict()

        if verb == "POST" and route == "/api/warehouse/allocate":
            sku_id = str(body["sku_id"])
            diet = rt.recall_svc.get_diet(sku_id)
            raw_lots = body.get("lots")
            if raw_lots is not None:
                lots = [WarehouseLotSpec.from_dict(item) for item in raw_lots]
            elif diet is not None:
                lots = [WarehouseLotSpec.from_dict(item) for item in diet.warehouse_lots]
            else:
                lots = []
            proteins = body.get("protein_sources")
            if proteins is None:
                proteins = list(diet.protein_sources) if diet is not None else []
            plan = rt.warehouse_svc.evaluate_and_allocate(
                sku_id=sku_id,
                lots=lots,
                destination_region=str(body.get("destination_region", "CN-310000")),
                species=str(body.get("species", "canine")),
                protein_sources=proteins,
                requested_units=int(body.get("requested_units", 5)),
                eval_timestamp=str(body.get("eval_timestamp", "2026-12-04T08:00:00Z")),
                run_id=str(body.get("run_id", "api-alloc")),
            )
            return 200, plan.to_dict()

        if verb == "POST" and route == "/api/offers/assemble":
            query = PetSymptomQuery.from_dict(body)
            use_cache = bool(body.get("use_cache", True))
            enable_ips = bool(body.get("enable_ips", True))
            assembled = rt.assembler_svc.assemble(
                query=query,
                run_id=body.get("run_id"),
                use_cache=use_cache,
                enable_ips=enable_ips,
            )
            return 200, assembled.to_dict()

        if verb == "POST" and route == "/api/audit/reconcile":
            if "assembled_offers" in body:
                assembled = AssembledOfferResult.from_dict(body["assembled_offers"])
            else:
                query = PetSymptomQuery.from_dict(body)
                assembled = rt.assembler_svc.assemble(query=query, run_id=body.get("run_id"))
            report = rt.audit_svc.reconcile_and_record(assembled)
            response: dict[str, Any] = {"audit_report": report.to_dict()}
            if body.get("export_path"):
                manifest = rt.audit_svc.export_report_atomic(
                    report=report,
                    export_path=str(body["export_path"]),
                    assembled=assembled,
                )
                response["export_manifest"] = manifest.to_dict()
            return 200, response

        if verb == "GET" and route == "/api/audit/ledger":
            run_id_vals = query_params.get("run_id")
            if run_id_vals:
                entry = rt.audit_svc.get_ledger_entry(run_id_vals[0])
                if entry is None:
                    return 404, {"error": "AUDIT_RUN_NOT_FOUND", "run_id": run_id_vals[0]}
                return 200, entry
            limit = int(query_params.get("limit", ["20"])[0])
            return 200, {"entries": rt.audit_svc.list_ledger_entries(limit=limit)}

        if verb == "GET" and route == "/api/calibration/versions":
            versions = [item.to_dict() for item in rt.version_gate_svc.list_versions()]
            active = rt.version_gate_svc.active_version()
            return 200, {
                "versions": versions,
                "active_version_id": active.version_id if active else None,
            }

        if verb == "POST" and route == "/api/calibration/versions":
            version_id = str(body["version_id"])
            parameters = dict(body.get("parameters", {}))
            registered = rt.version_gate_svc.register_version(
                version_id, CalibrationConfig.from_dict(parameters)
            )
            return 200, registered.to_dict()

        if verb == "POST" and route == "/api/calibration/review":
            decision = str(body["decision"])
            version = rt.version_gate_svc.review_version(
                str(body["version_id"]),
                decision=decision,
                reviewer=str(body.get("reviewer", "")),
                note=str(body.get("note", "")),
            )
            return 200, version.to_dict()

        if verb == "GET" and route == "/api/calibration/switch/plan":
            target_vals = query_params.get("to_version_id")
            if not target_vals:
                raise KeyError("to_version_id")
            dispositions = rt.version_gate_svc.adjudicate_switch(target_vals[0])
            return 200, {
                "to_version_id": target_vals[0],
                "dispositions": [item.to_dict() for item in dispositions],
                "counts": _count_outcomes(dispositions),
            }

        if verb == "POST" and route == "/api/calibration/switch":
            report = rt.version_gate_svc.switch_version(str(body["to_version_id"]))
            active = rt.version_gate_svc.active_version()
            if active is not None:
                rt.calibrator_svc.load_version(active.config)
            return 200, report.to_dict()

        if verb == "POST" and route == "/api/calibration/rollback":
            report = rt.version_gate_svc.rollback_switch()
            active = rt.version_gate_svc.active_version()
            if active is not None:
                rt.calibrator_svc.load_version(active.config)
            return 200, report.to_dict()

        if verb == "GET" and route == "/api/dispatch/lists":
            include_dispatched = query_params.get("include_dispatched", ["false"])[0].lower() in {
                "1",
                "true",
                "yes",
            }
            records = (
                rt.version_gate_svc.list_scoped_dispatch_lists()
                if include_dispatched
                else rt.version_gate_svc.list_open_dispatch_lists()
            )
            return 200, {"lists": [record.to_dict() for record in records], "count": len(records)}

        if verb == "POST" and route == "/api/dispatch/transition":
            list_id = str(body["list_id"])
            action = str(body["action"]).upper()
            if action == "LOCK":
                lock_dispatch_list(rt.version_gate_svc, list_id)
            elif action == "DISPATCH":
                dispatch_list(rt.version_gate_svc, list_id)
            else:
                raise ValueError(f"不支持的清单状态迁移: {action}")
            return 200, rt.version_gate_svc.get_dispatch_list(list_id).to_dict()

        if verb == "POST" and route == "/api/dispatch/resolve":
            result = resolve_suspended_list(
                rt.version_gate_svc,
                str(body["list_id"]),
                decision=str(body["decision"]),
                reviewer=str(body.get("reviewer", "")),
            )
            return 200, result

        return 404, {"error": "ROUTE_NOT_FOUND", "method": verb, "path": route}
    except UnauthorizedCalibrationVersionError as exc:
        return 403, {
            "error": "UNAUTHORIZED_CALIBRATION_VERSION",
            "version_id": exc.version_id,
            "review_status": exc.review_status,
            "detail": str(exc),
        }
    except (KeyError, ValueError, TypeError) as exc:
        return 400, {"error": "INVALID_REQUEST", "detail": str(exc)}
    finally:
        if owned_runtime:
            rt.close()


def create_http_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    runtime: PetRxRuntime | None = None,
) -> ThreadingHTTPServer:
    """Create a stdlib ThreadingHTTPServer bound to the PetRxRuntime instance."""
    shared_rt = runtime or PetRxRuntime.bootstrap(
        db_path=os.environ.get("PET_RX_DB_PATH", ":memory:")
    )

    class PetRxRequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            status, payload = dispatch("GET", self.path, None, runtime=shared_rt)
            self._send_json(status, payload)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                parsed_body = json.loads(raw.decode("utf-8")) if raw else {}
            except json.JSONDecodeError as exc:
                self._send_json(400, {"error": "MALFORMED_JSON", "detail": str(exc)})
                return
            status, payload = dispatch("POST", self.path, parsed_body, runtime=shared_rt)
            self._send_json(status, payload)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer((host, port), PetRxRequestHandler)
    return server


def main() -> None:
    host = os.environ.get("PET_RX_HOST", "0.0.0.0")
    port = int(os.environ.get("PET_RX_PORT", "8000"))
    db_path = os.environ.get("PET_RX_DB_PATH", ":memory:")
    runtime = PetRxRuntime.bootstrap(db_path=db_path)
    server = create_http_server(host=host, port=port, runtime=runtime)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        runtime.close()


if __name__ == "__main__":
    main()
