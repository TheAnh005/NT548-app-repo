"""Offline synthetic fixtures and regression tests for the regional optimizer."""
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from demo.main import make_server
from optimization.contracts import OptimizationInputSnapshot, OptimizationPlan
from optimization.gitops import prepare_intent
from optimization.solvers import solve
from optimization.validator import validate

NOW = datetime(2026, 12, 17, 8, tzinfo=timezone.utc)
DIGEST = "sha256:" + "2" * 64
REGIONS = {"singapore": "ap-southeast-1", "mumbai": "ap-south-1", "tokyo": "ap-northeast-1"}
SOLVERS = ("ilp", "greedy", "exhaustive")


def node(key, *, existing=True, cpu=1000, memory=1024):
    return dict(node_id=key, existing=existing, ready=existing, removable=False,
                cpu_mcpu=cpu, memory_mib=memory, pod_slots=4,
                reserved_cpu_mcpu=0, reserved_memory_mib=0, reserved_pod_slots=0)


def evidence(classification="SIMULATED"):
    return dict(classification=classification, source_ref="offline-test-fixture", artifact_hash="a" * 64,
                collected_at=NOW - timedelta(seconds=30), valid_until=NOW + timedelta(minutes=20))


def fixture():
    clusters = []
    profiles = []
    routes = []
    for index, (key, region) in enumerate(REGIONS.items()):
        clusters.append(dict(
            cluster_id=key, aws_region=region, architecture="amd64", worker_type="t3.small",
            worker_selector={"platform.nt548/pool": key},
            nodes=[node(key + "-a"), node(key + "-b", existing=False)],
            worker_vcpu=2, quota_vcpu=8, other_vcpu=2, reserved_vcpu=0, worker_floor=1, max_add=1,
            max_remove=0, worker_cost_microusd=10, add_cost_microusd=2, remove_cost_microusd=1,
        ))
        profiles.append(dict(
            service_id="demo-work", image_digest=DIGEST, cluster_id=key, worker_type="t3.small",
            architecture="amd64", cpu_mcpu=500, memory_mib=512, cpu_limit_mcpu=700, memory_limit_mib=640,
            sustainable_milli_rps=1000, evidence=evidence(),
        ))
        routes.append(dict(
            profile_id=key, service_id="demo-work", image_digest=DIGEST, slo_threshold_ms=100,
            weights={key: 100}, required_clusters=[key],
            paths={"normal": {"vietnam": {key: dict(share_bp=10000, upper_share_bp=10000,
                                                    mean_latency_ms=(20, 25, 60)[index],
                                                    tail_bp=20, error_bp=2)}}},
            usage_cost_microusd=(5, 1, 3)[index], evidence=evidence(),
        ))
    return dict(
        mode="offline", created_at=NOW, valid_until=NOW + timedelta(minutes=10),
        base_revision="7" * 40, horizon_seconds=3600, fixed_cost_microusd=20,
        baseline_cost_microusd=50, budget_microusd=90, clusters=clusters,
        services=[dict(
            service_id="demo-work", image_repository="ghcr.io/example/nt548-workload", image_digest=DIGEST,
            architecture="amd64", cpu_mcpu=500, memory_mib=512, cpu_limit_mcpu=700, memory_limit_mib=640,
            allowed_clusters=list(REGIONS), replica_floor=1, replica_ceiling=4, min_regions=1, slo_ms=100,
            max_tail_bp=500, max_error_bp=100, current_replicas={},
            demand={"normal": {"milli_rps_by_origin": {"vietnam": 1500}}},
        )],
        workload_profiles=profiles, routing_profiles=routes, failed_clusters={"normal": []},
        sources={name: evidence() for name in ("inventory", "quota", "demand", "pricing", "policy")},
    )


def mocked_deployment_payload():
    # Simulate the interface of a future trusted collector. This is test-only data,
    # isolated from checked-in GitOps paths, never evidence of a real measurement.
    payload = fixture()
    payload["mode"] = "deployment"
    payload["services"][0]["image_repository"] = "ghcr.io/theanh005/nt548-workload"
    for key, label in dict(inventory="OBSERVED", quota="OBSERVED", demand="MEASURED",
                           pricing="OBSERVED", policy="POLICY").items():
        payload["sources"][key] = evidence(label)
    for profile in payload["workload_profiles"]:
        profile["evidence"] = evidence("PROFILED")
    for profile in payload["routing_profiles"]:
        profile["evidence"] = evidence("MEASURED")
    return payload


class OptimizerTests(unittest.TestCase):
    def runs(self, payload):
        snap = OptimizationInputSnapshot.seal(payload)
        return snap, {name: solve(snap, name, now=NOW) for name in SOLVERS}

    def test_small_independent_oracle_and_shared_cost(self):
        snap, outcomes = self.runs(fixture())
        for name, result in outcomes.items():
            with self.subTest(name=name):
                self.assertIsNotNone(result.plan, result)
                self.assertEqual(result.plan.routes, {"demo-work": "mumbai"})
                self.assertEqual(result.plan.objective, (1, 375_000_000, 2))
                self.assertEqual(result.plan.cost.total_microusd, 51)
                self.assertEqual(result.plan.cost.fixed_microusd, 20)
                self.assertEqual(result.plan.cost.usage_microusd, 1)
                self.assertEqual(validate(snap, result.plan, now=NOW, deployment=False).status, "VALIDATED")
        self.assertEqual(outcomes["exhaustive"].status, "OPTIMAL")
        self.assertEqual(outcomes["ilp"].status, "OPTIMAL")
        self.assertEqual(outcomes["greedy"].status, "FEASIBLE_HEURISTIC")

    def test_scale_out_and_independent_quota_rejection(self):
        payload = fixture()
        payload["routing_profiles"] = payload["routing_profiles"][1:2]
        payload["services"][0]["demand"]["normal"]["milli_rps_by_origin"]["vietnam"] = 2800
        snap, outcomes = self.runs(payload)
        for result in outcomes.values():
            self.assertIsNotNone(result.plan, result)
            self.assertEqual(result.plan.worker_counts["mumbai"], 2)
            self.assertEqual(result.plan.cost.added_workers_microusd, 10)
            self.assertEqual(result.plan.cost.transition_microusd, 2)
        payload["clusters"][1]["quota_vcpu"] = 4
        restricted, outcomes = self.runs(payload)
        self.assertEqual(outcomes["exhaustive"].status, "INFEASIBLE_PROVEN")
        good = solve(snap, "exhaustive", now=NOW).plan
        tampered = OptimizationPlan.seal({**good.model_dump(), "snapshot_id": restricted.snapshot_id})
        self.assertTrue(any("AWS quota" in msg for msg in
                            validate(restricted, tampered, now=NOW, deployment=False).errors))

    def test_insufficient_cpu_ram_and_fragmentation(self):
        for title, nodes in (
            ("cpu", [node("mumbai-a", cpu=499, memory=2048)]),
            ("ram", [node("mumbai-a", cpu=2000, memory=511)]),
            ("fragmentation", [node("mumbai-a", cpu=1000, memory=256),
                               node("mumbai-b", cpu=250, memory=1024)]),
        ):
            with self.subTest(title=title):
                payload = fixture()
                payload["routing_profiles"] = payload["routing_profiles"][1:2]
                payload["clusters"][1].update(nodes=nodes, max_add=0)
                _, outcomes = self.runs(payload)
                self.assertEqual(outcomes["ilp"].status, "INFEASIBLE_PROVEN")
                self.assertEqual(outcomes["exhaustive"].status, "INFEASIBLE_PROVEN")
                self.assertEqual(outcomes["greedy"].status, "NO_FEASIBLE_FOUND")

    def test_over_budget(self):
        payload = fixture()
        payload["budget_microusd"] = 50
        _, outcomes = self.runs(payload)
        self.assertEqual(outcomes["ilp"].status, "INFEASIBLE_PROVEN")
        self.assertEqual(outcomes["exhaustive"].status, "INFEASIBLE_PROVEN")
        self.assertEqual(outcomes["greedy"].status, "NO_FEASIBLE_FOUND")

    def test_scale_in_respects_protected_worker_and_floor(self):
        payload = fixture()
        payload["routing_profiles"] = payload["routing_profiles"][1:2]
        mumbai = payload["clusters"][1]
        mumbai.update(max_add=0, max_remove=1,
                      nodes=[node("mumbai-a"), {**node("mumbai-b"), "removable": True}])
        _, outcomes = self.runs(payload)
        for result in outcomes.values():
            self.assertIsNotNone(result.plan, result)
            self.assertEqual(result.plan.worker_counts["mumbai"], 1)
            self.assertEqual(result.plan.cost.transition_microusd, 1)
        mumbai["nodes"][1]["removable"] = False
        _, outcomes = self.runs(payload)
        for result in outcomes.values():
            self.assertEqual(result.plan.worker_counts["mumbai"], 2)

    def test_incompatible_routing_and_failure_case(self):
        payload = fixture()
        payload["routing_profiles"] = payload["routing_profiles"][1:2]
        payload["failed_clusters"]["loss"] = ["mumbai"]
        payload["services"][0]["demand"]["loss"] = copy.deepcopy(payload["services"][0]["demand"]["normal"])
        payload["routing_profiles"][0]["paths"]["loss"] = copy.deepcopy(payload["routing_profiles"][0]["paths"]["normal"])
        _, outcomes = self.runs(payload)
        self.assertEqual(outcomes["ilp"].status, "INFEASIBLE_PROVEN")
        self.assertEqual(outcomes["greedy"].status, "NO_FEASIBLE_FOUND")
        route = payload["routing_profiles"][0]
        route["required_clusters"].append("tokyo")
        route["paths"]["loss"]["vietnam"]["tokyo"] = route["paths"]["loss"]["vietnam"].pop("mumbai")
        _, outcomes = self.runs(payload)
        for outcome in outcomes.values():
            self.assertIsNotNone(outcome.plan, outcome)
            self.assertEqual(sum(outcome.plan.allocations["demo-work"]["tokyo"].values()), 2)

        payload = fixture()
        route = payload["routing_profiles"][1]
        route.update(weights={"mumbai": 75, "tokyo": 25})
        destinations = route["paths"]["normal"]["vietnam"]
        destinations["mumbai"].update(share_bp=6000, upper_share_bp=8000)
        destinations["tokyo"] = {**destinations["mumbai"], "share_bp": 4000, "upper_share_bp": 5000}
        payload["routing_profiles"] = [route]
        _, outcomes = self.runs(payload)
        for outcome in outcomes.values():
            self.assertIsNotNone(outcome.plan, outcome)
            regions = outcome.plan.allocations["demo-work"]
            self.assertEqual(sum(regions["mumbai"].values()), 2)
            self.assertEqual(sum(regions["tokyo"].values()), 1)

    def test_missing_stale_and_synthetic_deployment(self):
        payload = fixture()
        snapshot = OptimizationInputSnapshot.seal(payload)
        self.assertEqual(solve(snapshot, "ilp", now=NOW + timedelta(hours=2)).status, "DATA_BLOCKED")
        del payload["sources"]["quota"]
        self.assertIn("missing quota provenance", solve(
            OptimizationInputSnapshot.seal(payload), "greedy", now=NOW,
        ).reasons)
        payload = mocked_deployment_payload()
        payload["sources"]["quota"] = evidence()
        self.assertEqual(solve(OptimizationInputSnapshot.seal(payload), "greedy", now=NOW).status, "DATA_BLOCKED")
        self.assertEqual(solve(OptimizationInputSnapshot.seal(mocked_deployment_payload()), "greedy",
                               now=NOW + timedelta(minutes=5)).status, "DATA_BLOCKED")

    def test_reject_resealed_plan_and_offline_export(self):
        snapshot = OptimizationInputSnapshot.seal(fixture())
        good = solve(snapshot, "exhaustive", now=NOW).plan
        with self.assertRaisesRegex(ValueError, "offline snapshots"):
            prepare_intent(snapshot, good, now=NOW)
        tampered = OptimizationPlan.seal({**good.model_dump(), "allocations": {"demo-work": {"mumbai": {"mumbai-a": 3}}}})
        checked = validate(snapshot, tampered, now=NOW, deployment=False)
        self.assertEqual(checked.status, "CONSTRAINT_VIOLATION")
        self.assertTrue(any("per-node CPU" in msg for msg in checked.errors), checked.errors)
        payload = mocked_deployment_payload()
        deployed = OptimizationInputSnapshot.seal(payload)
        proposed = solve(deployed, "ilp", now=NOW).plan
        with self.assertRaisesRegex(ValueError, "cost ledger or objective"):
            prepare_intent(deployed, OptimizationPlan.seal({
                **proposed.model_dump(), "objective": (0, 0, 0),
            }), now=NOW)

    def test_deterministic_replay_and_bounded_exact_search(self):
        payload = fixture()
        a = OptimizationInputSnapshot.seal(payload)
        b = OptimizationInputSnapshot.seal(dict(reversed(list(payload.items()))))
        self.assertEqual(a.snapshot_id, b.snapshot_id)
        for name in SOLVERS:
            self.assertEqual(solve(a, name, now=NOW).plan.plan_id, solve(b, name, now=NOW).plan.plan_id)
        self.assertEqual(solve(a, "exhaustive", now=NOW, max_candidates=1).status, "TIME_LIMIT_NO_INCUMBENT")


class DemoHttpTests(unittest.TestCase):
    def test_http_probe_workload_and_prometheus(self):
        with make_server(("127.0.0.1", 0), region="ap-southeast-1", cluster="singapore") as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            get = build_opener(ProxyHandler({})).open
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                with get(base + "/readyz", timeout=2) as reply:
                    self.assertEqual(reply.headers["X-Served-Region"], "ap-southeast-1")
                body = json.load(get(base + "/work?seed=nt548&rounds=128", timeout=2))
                self.assertEqual(body["served_region"], "ap-southeast-1")
                self.assertEqual(len(body["checksum"]), 64)
                with self.assertRaises(HTTPError) as error:
                    get(base + "/work?rounds=4100", timeout=2)
                self.assertEqual(error.exception.code, 400)
                self.assertIn('mode="calibration",status="2xx"} 1',
                              get(base + "/metrics", timeout=2).read().decode())
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()

