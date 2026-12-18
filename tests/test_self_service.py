"""Local Task 09 tests. Workload data below is synthetic and must never reach AWS."""
from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import app
from integration.benchmark import compare
from integration.developer import workload_snapshot
from integration.evidence import sign
from integration.pilot_window import PilotWindow, verified_window
from optimization.contracts import OptimizationInputSnapshot, OptimizationPlan
from optimization.gitops import prepare_intent, revalidate_intent
from optimization.solvers import solve, solve_for_deployment
from optimization.validator import validate
from test_optimization_contracts import DIGEST, NOW, SOLVERS, mocked_deployment_payload


def catalog_snapshot(*, quota=8, budget=90):
    data = mocked_deployment_payload()
    data["routing_profiles"] = [data["routing_profiles"][0]]
    data["budget_microusd"] = budget
    for cluster in data["clusters"]:
        if cluster["cluster_id"] == "singapore":
            cluster["quota_vcpu"] = quota
        else:
            cluster["max_add"] = 0
    return OptimizationInputSnapshot.seal(data)


def request_body(rps=1500):
    return dict(service_id="demo-work", image_digest=DIGEST, cpu_mcpu=500, cpu_limit_mcpu=700,
                memory_mib=512, memory_limit_mib=640, expected_milli_rps=rps, replica_floor=1,
                replica_ceiling=4, min_regions=1, slo_ms=100, budget_microusd=90)


def competing_services():
    raw = catalog_snapshot().model_dump(mode="python")
    raw["services"] = (*raw["services"], {**raw["services"][0], "service_id": "other-work"})
    for field in ("workload_profiles", "routing_profiles"):
        raw[field] = (*raw[field], *({**item, "service_id": "other-work"} for item in raw[field]))
    return OptimizationInputSnapshot.seal(raw)


class SelfServiceTests(unittest.TestCase):
    def test_resources_without_traffic_profiles_and_fresh_promotion(self):
        raw = catalog_snapshot().model_dump(mode="json")
        service = raw["services"][0]
        service.update(demand={}, slo_ms=None, replica_ceiling=4, current_replicas={})
        for cluster in raw["clusters"]:
            for node in cluster["nodes"]:
                node.update(cpu_mcpu=1000, reserved_cpu_mcpu=0)
        raw["sources"].pop("demand")
        raw.update(planning_mode="resources", workload_profiles=[], routing_profiles=[],
                   resource_policies={"demo-work": {"max_cpu_limit_mcpu": 1000, "max_memory_limit_mib": 640,
                                                      "min_replicas": 1, "max_replicas": 4, "min_regions": 1}})
        base = OptimizationInputSnapshot.seal(raw)
        request = {key: value for key, value in request_body().items() if key not in {"slo_ms", "expected_milli_rps"}}
        request.update(mode="resources", cpu_mcpu=600, cpu_limit_mcpu=900, min_regions=3)
        for replicas, extra in ((3, 0), (4, 1)):
            with self.subTest(replicas=replicas):
                request["replica_floor"] = request["replica_ceiling"] = replicas
                snapshot = workload_snapshot(base, request, now=NOW)
                result = compare(snapshot, now=NOW, deployment_policy=True)["results"]
                self.assertTrue(all(case["additional_workers"] == extra for case in result.values()))
                self.assertTrue(all(case["predicted_mean_latency_ms"] is None for case in result.values()))
                if extra:
                    self.assertEqual(solve(snapshot, "ilp", now=NOW, additional_limit=0).status, "INFEASIBLE_PROVEN")
                plan = solve_for_deployment(snapshot, "ilp", now=NOW).plan
                intent = prepare_intent(snapshot, plan, now=NOW)
                self.assertEqual(intent.routing, {})
                tampered = OptimizationPlan.seal({**plan.model_dump(mode="json"), "routes": {"demo-work": "fake-route"}})
                self.assertEqual(validate(snapshot, tampered, now=NOW).status, "CONSTRAINT_VIOLATION")
                fresh_raw = base.model_dump(mode="json")
                revised = "b" * 40
                later = NOW + timedelta(seconds=1)
                fresh_raw.update(created_at=later, base_revision=revised)
                fresh = workload_snapshot(OptimizationInputSnapshot.seal(fresh_raw), request, now=later)
                self.assertEqual(revalidate_intent(snapshot, fresh, intent, revised, now=later).snapshot_id,
                                 fresh.snapshot_id)
        with self.assertRaisesRegex(ValueError, "resource mode does not accept"):
            workload_snapshot(base, {**request, "slo_ms": 2000}, now=NOW)
        with self.assertRaisesRegex(ValueError, "must satisfy catalog policy"):
            workload_snapshot(base, {**request, "cpu_limit_mcpu": 1001}, now=NOW)
        with self.assertRaisesRegex(ValueError, "selected service or mode"):
            workload_snapshot(base, request_body(), now=NOW)
    def test_three_solvers_reuse_expand_and_infeasible(self):
        for rps, expected in ((1500, 0), (2900, 1), (5500, None)):
            snap = workload_snapshot(catalog_snapshot(), request_body(rps), now=NOW)
            outcomes = compare(snap, now=NOW, deployment_policy=True)
            for name, result in outcomes["results"].items():
                with self.subTest(rps=rps, solver=name):
                    self.assertEqual(result["additional_workers"], expected)
                    if expected == 1:
                        self.assertEqual(result["worker_count_by_cluster"], {"singapore": 2, "mumbai": 1, "tokyo": 1})
                    elif expected is None:
                        self.assertEqual(result["status"], "INFEASIBLE_PROVEN")

    def test_quota_budget_and_untrusted_calibration(self):
        for base, payload in ((catalog_snapshot(quota=4), request_body(2900)),
                              (catalog_snapshot(), {**request_body(2900), "budget_microusd": 60})):
            snap = workload_snapshot(base, payload, now=NOW)
            self.assertEqual(solve_for_deployment(snap, "ilp", now=NOW).status, "INFEASIBLE_PROVEN")
        for change, message in (({"cpu_mcpu": 550}, "compatible sustainable workload"),
                                ({"slo_ms": 90}, "missing routing evidence"),
                                ({"budget_microusd": 91}, "outside approved"),
                                ({"image_digest": "sha256:" + "3" * 64}, "approved in the measured catalog")):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, message):
                workload_snapshot(catalog_snapshot(), {**request_body(), **change}, now=NOW)
        with self.assertRaisesRegex(ValueError, "stale or future"):
            workload_snapshot(catalog_snapshot(), request_body(), now=NOW + timedelta(hours=1))

    def test_approved_digest_and_measured_resource_variant(self):
        payload = catalog_snapshot().model_dump(mode="python")
        digest = "sha256:" + "7" * 64
        resources = {"cpu_mcpu": 400, "cpu_limit_mcpu": 600, "memory_mib": 384, "memory_limit_mib": 512}
        payload["workload_profiles"] = (*payload["workload_profiles"], *(
            {**profile, **resources, "image_digest": digest} for profile in payload["workload_profiles"]))
        payload["routing_profiles"] = (*payload["routing_profiles"], *(
            {**profile, "image_digest": digest, "profile_id": "alternate-" + profile["profile_id"]}
            for profile in payload["routing_profiles"]))
        base = OptimizationInputSnapshot.seal(payload)
        change = workload_snapshot(base, {**request_body(), **resources, "image_digest": digest}, now=NOW)
        intent = prepare_intent(change, solve_for_deployment(change, "ilp", now=NOW).plan, now=NOW)
        workload = intent.workloads["singapore"]["demo-work"]
        self.assertEqual((workload.image_digest, workload.cpu_mcpu, workload.memory_mib), (digest, 400, 384))

    def test_reuses_fit_despite_cheaper_expansion_and_slo_route(self):
        raw = mocked_deployment_payload()
        raw["routing_profiles"][1]["paths"]["normal"]["vietnam"]["mumbai"]["tail_bp"] = 1000
        tokyo = raw["clusters"][2]
        tokyo["nodes"][0]["cpu_mcpu"] = 500
        tokyo["worker_cost_microusd"] = 1
        tokyo["add_cost_microusd"] = 0
        snap = OptimizationInputSnapshot.seal(raw)
        for solver in SOLVERS:
            result = solve_for_deployment(snap, solver, now=NOW)
            self.assertEqual(result.plan.worker_counts, dict.fromkeys(("singapore", "mumbai", "tokyo"), 1))
            self.assertEqual(result.plan.routes, {"demo-work": "singapore"})

    def test_services_compete_for_the_same_node_and_unknown_stays_blocked(self):
        snap = competing_services()
        for solver in SOLVERS:
            result = solve_for_deployment(snap, solver, now=NOW)
            self.assertEqual(result.plan.worker_counts["singapore"], 2)
        from optimization.solvers import SolveResult
        with patch("optimization.solvers.solve", return_value=SolveResult("TIME_LIMIT_NO_INCUMBENT")) as mocked:
            result = solve_for_deployment(snap, "greedy", now=NOW)
            self.assertEqual(result.status, "UNDETERMINED")
            self.assertTrue(all(call.kwargs["additional_limit"] == 0 for call in mocked.call_args_list))

    def test_preview_submit_idempotency_without_deploying(self):
        snapshot = competing_services()
        token = "test-only-token-" + "x" * 32
        headers = {"Authorization": "Bearer " + token}
        request = "/api/v1/requests/offline-scale-test"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "snapshot.json").write_text(snapshot.model_dump_json())
            (root / "settings.json").write_text(json.dumps({"snapshot": str(root / "snapshot.json"),
                "status_db": str(root / "journal.db"), "repository": "offline/fixture",
                "identities": [{"id": "developer", "services": ["demo-work"],
                                "token_sha256": sha256(token.encode()).hexdigest()}]}))
            with patch.dict(os.environ, {"NT548_PORTAL_POLICY": str(root / "settings.json"),
                                         "NT548_GITHUB_APP_INSTALLATION_TOKEN": ""}), patch(
                "integration.portal.datetime", wraps=datetime,
            ) as clock, patch("integration.portal.prepare_intent") as prepare, patch("integration.portal.PullRequests") as remote:
                from optimization.gitops import prepare_intent

                clock.now.return_value = NOW
                prepare.side_effect = lambda snap, plan: prepare_intent(snap, plan, now=NOW)
                client = app.test_client()
                payload = {"solver": "ilp", "workload": request_body(2900), "source_snapshot_id": snapshot.snapshot_id}
                self.assertEqual(client.post(request + "/preview", json=payload).status_code, 401)
                listing = client.get("/api/v1/regional-services", headers=headers).json
                self.assertEqual([item["service_id"] for item in listing["services"]], ["demo-work"])
                unauthorized = {**payload, "workload": {**payload["workload"], "service_id": "other-work"}}
                self.assertEqual(client.post(request + "/preview", json=unauthorized, headers=headers).status_code, 403)
                seen = client.post(request + "/preview", json=payload, headers=headers)
                self.assertEqual(seen.status_code, 200, seen.json)
                self.assertEqual(seen.json["result"]["decision"], "SCALE_OUT")
                self.assertEqual(client.get(request, headers=headers).status_code, 404)
                plan = seen.json["plan_id"]
                self.assertEqual(client.put(request, json={"preview_plan_id": "other"}, headers=headers).status_code, 409)
                for _ in range(2):
                    self.assertEqual(client.put(request, json={"preview_plan_id": plan}, headers=headers).json["plan_id"], plan)
                saved = client.get(request + "/intent", headers=headers).json
                self.assertEqual(saved["developer_request"]["source_snapshot_id"], snapshot.snapshot_id)
                self.assertEqual(saved["intent"]["snapshot_id"], seen.json["snapshot_id"])
                remote.assert_not_called()

    def test_signed_window_reserves_cleanup(self):
        fields = dict(run_id="offline-demo", aws_account_id="123456780336", t0_utc=NOW.isoformat(),
                      provisioning_until=(NOW + timedelta(hours=3)).isoformat(),
                      calibration_until=(NOW + timedelta(hours=3)).isoformat(),
                      snapshot_until=(NOW + timedelta(hours=4)).isoformat(),
                      observation_until=(NOW + timedelta(hours=4)).isoformat(),
                      cleanup_start_by=(NOW + timedelta(hours=4)).isoformat(),
                      expires_utc=(NOW + timedelta(hours=7)).isoformat(), budget_microusd=6_000_000,
                      max_additional_workers=1, expansion_region="ap-southeast-1")
        key = b"x" * 32
        envelope = sign(fields, kind="pilot-window", key=key, now=NOW, expires=NOW + timedelta(hours=7))
        identity = {"run_id": fields["run_id"], "aws_account_id": fields["aws_account_id"]}
        verified_window(envelope, key=key, now=NOW + timedelta(hours=5), stage="cleanup", identity=identity)
        with self.assertRaises(ValueError):
            verified_window(envelope, key=key, now=NOW + timedelta(hours=4), stage="provisioning", identity=identity)
        with self.assertRaises(ValueError):
            PilotWindow.model_validate({**fields, "expires_utc": (NOW + timedelta(hours=5)).isoformat()})

    def test_worker_join_must_be_ready_before_promotion(self):
        from integration.operations import command

        snap = workload_snapshot(catalog_snapshot(), request_body(2900), now=NOW)
        plan = solve_for_deployment(snap, "ilp", now=NOW).plan
        intent = prepare_intent(snap, plan, now=NOW)
        region = "ap-southeast-1"
        inventory = {"cluster_id": "singapore", "aws_region": region}
        payloads = {"intent": intent.model_dump(mode="json"), "inventory": inventory}
        nodes = [node.model_dump(mode="json") for node in snap.clusters[0].nodes]
        config = {"clusters": {region: "singapore"}, "kubernetes": {region: {}}}
        with patch("integration.operations.datetime", wraps=datetime) as clock, patch(
            "integration.operations.read", side_effect=payloads.__getitem__,
        ), patch("integration.operations.api"), patch("integration.operations.kube_capacity", return_value=nodes):
            clock.now.return_value = NOW
            with self.assertRaisesRegex(ValueError, "not ready"):
                command("ready", config, {"intent": "intent", "inventory": "inventory", "region": region})

    def test_reuse_path_skips_terraform_even_when_plan_command_is_called(self):
        from integration.operations import command

        snap = workload_snapshot(catalog_snapshot(), request_body(), now=NOW)
        intent = prepare_intent(snap, solve_for_deployment(snap, "ilp", now=NOW).plan, now=NOW)
        region = "ap-southeast-1"
        request = {"aws_region": region, "tfvars": {"approval": {"add": None, "remove": None}}}
        checkout = Path.cwd() / "offline-checkout"
        root = checkout / "infra/multi-region/roots/singapore"
        config = {"config_checkout": str(checkout), "clusters": {region: "singapore"}}
        with patch("integration.operations.datetime", wraps=datetime) as clock, patch(
            "integration.operations.read", side_effect={"intent": intent.model_dump(mode="json"), "request": request}.__getitem__,
        ), patch("integration.operations.binding"), patch("integration.operations.run_tool") as tool:
            clock.now.return_value = NOW
            result = command("plan-regional", config, {"intent": "intent", "request": "request", "root": str(root)})
            self.assertFalse(result["apply_required"])
            tool.assert_not_called()
