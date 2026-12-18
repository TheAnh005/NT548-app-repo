"""Synthetic fixtures for Task 07. These tests never call AWS, Argo, Terraform or GitHub."""
from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_optimization_contracts import NOW, REGIONS, mocked_deployment_payload
import test_regional_infrastructure as regional
from optimization.contracts import OptimizationInputSnapshot
from optimization.gitops import prepare_intent
from optimization.infrastructure import regional_request
from optimization.solvers import solve

from integration.argo import project
from integration.benchmark import compare
from integration.collectors import ec2_quota, kube_capacity, pod_request, prices, prometheus
from integration.control import advance, apply_saved, approval, region_lock, release_reconciled, status
from integration.evidence import digest, sign, verify
from integration.github import FORK_CONFIG_REPOSITORY, FORK_CONFIG_URL, PullRequests
from integration.routing import capacity_for_release, changes, desired_records, verify_distribution
from integration.snapshot import build
from integration.telemetry import k6_profile, k6_summary

KEY = b"x" * 32


def signed(payload, kind, minutes=2):
    return sign(payload, kind=kind, key=KEY, now=NOW, expires=NOW + timedelta(minutes=minutes))


class Client:
    def __init__(self, answers):
        self.answers = answers

    def request(self, path, **kwargs):
        return self.answers[path]


class CollectorTests(unittest.TestCase):
    def test_k6_v2_flat_export_and_threshold_failure(self):
        raw = {"checks": {"thresholds": {"rate==1": False}}, "http_req_duration": {"p(95)": 2.97},
               "http_req_failed": {"value": 0}, "http_reqs": {"count": 496, "rate": 7.9995},
               "dropped_iterations": {"count": 0, "thresholds": {"count==0": False}}}
        self.assertEqual(k6_summary({"metrics": raw})["total"], 496)
        raw["checks"]["thresholds"]["rate==1"] = True
        with self.assertRaisesRegex(ValueError, "checks"):
            k6_summary({"metrics": raw})

    def test_ec2_quota_counts_server_and_other_instances(self):
        from types import SimpleNamespace
        tags = [{"Key": key, "Value": value} for key, value in
                {"Project": "NT548", "Cluster": "singapore", "Name": "singapore-worker-01", "Role": "worker"}.items()]
        row = {"InstanceId": "i-0123456789abcdef0", "InstanceType": "t3.medium", "State": {"Name": "running"},
               "PrivateIpAddress": "10.64.16.11", "Placement": {"AvailabilityZone": "ap-southeast-1a"}, "Tags": tags}
        class Reader:
            meta = SimpleNamespace(region_name="ap-southeast-1")
            def get_paginator(self, method):
                return self
            def paginate(self, **kwargs):
                yield {"Reservations": [{"Instances": [row, {**row, "InstanceId": "i-00000000000000000"}]}]}
            def describe_instance_types(self, **kwargs):
                return {"InstanceTypes": [{"InstanceType": "t3.medium", "VCpuInfo": {"DefaultVCpus": 2}}]}
            def get_service_quota(self, **kwargs):
                return {"Quota": {"QuotaCode": "L-1216C47A", "Value": 5}}
        tf = {"aws_region": "ap-southeast-1", "cluster_id": "singapore", "worker_type": "t3.medium",
              "nodes": {"singapore-worker-01": {"instance_id": row["InstanceId"], "role": "worker",
                        "instance_type": "t3.medium", "private_ip": "10.64.16.11", "availability_zone": "ap-southeast-1a"}}}
        quota = ec2_quota(Reader(), Reader(), tf, reserved_vcpu=1)
        self.assertEqual((quota["used_vcpu"], quota["other_vcpu"], quota["headroom_vcpu"]), (4, 2, 0))

    def test_price_and_prometheus_fixtures_fail_closed(self):
        spec = {"sku": "fixture", "service": "AmazonEC2", "unit": "Hrs", "rate_code": "r",
                "filters": {"regionCode": "ap-southeast-1"}}
        dimension = {"unit": "Hrs", "rateCode": "r", "beginRange": "0", "endRange": "Inf",
                     "pricePerUnit": {"USD": "0.03"}}
        doc = {"product": {"sku": "fixture", "attributes": spec["filters"]},
               "terms": {"OnDemand": {"a": {"effectiveDate": "2026-12-16T00:00:00Z",
                                          "priceDimensions": {"r": dimension}}}}}
        class Pricing:
            def get_paginator(self, method):
                return self
            def paginate(self, **kwargs):
                yield {"PriceList": [json.dumps(doc)]}
        self.assertEqual(prices(Pricing(), {"rate": spec}, NOW)["rate"]["usd"], "0.03")
        dimension["unit"] = "GB"
        with self.assertRaisesRegex(ValueError, "AWS rate"):
            prices(Pricing(), {"rate": spec}, NOW)
        response = {"status": "success", "data": {"resultType": "vector",
                    "result": [{"metric": {}, "value": [NOW.timestamp(), "2.5"]}]}}
        self.assertEqual(prometheus(Client({"/api/v1/query": response}), {"d": "rate(x[5m])"}, NOW)["d"]["value"], "2.5")
        response["data"]["result"][0]["value"][0] -= 90
        with self.assertRaisesRegex(ValueError, "stale"):
            prometheus(Client({"/api/v1/query": response}), {"d": "rate(x[5m])"}, NOW)

    def test_kubernetes_pod_overhead_and_identity(self):
        def req(cpu):
            return {"resources": {"requests": {"cpu": cpu, "memory": "32Mi"}}}
        pod = {"containers": [req("100m")], "initContainers": [
            {**req("50m"), "restartPolicy": "Always"}, req("200m"),
        ], "overhead": {"cpu": "10m"}}
        self.assertEqual(pod_request(pod, "cpu"), 260)
        tf = {"cluster_id": "singapore", "aws_region": REGIONS["singapore"],
              "worker_selector": {"platform.nt548/pool": "singapore"},
              "nodes": {"singapore-worker-01": {"availability_zone": "ap-southeast-1a", "role": "worker",
                                                 "instance_id": "i-0123456789abcdef0", "protected": True}}}
        node = {"metadata": {"name": "singapore-worker-01", "uid": "fixture", "labels": {
            "topology.kubernetes.io/region": "ap-southeast-1", "topology.kubernetes.io/zone": "ap-southeast-1a",
            "platform.nt548/cluster-id": "singapore", "platform.nt548/pool": "singapore"}},
            "spec": {"providerID": "aws:///ap-southeast-1a/i-0123456789abcdef0"},
            "status": {"conditions": [{"type": "Ready", "status": "True"}],
                       "allocatable": {"cpu": "1500m", "memory": "1048576Ki", "pods": "30"}}}
        actor = Client({"/api/v1/nodes": {"metadata": {}, "items": [node]},
                        "/api/v1/pods": {"metadata": {}, "items": [{"spec": {**pod, "nodeName": "singapore-worker-01"}}]}})
        options = {"reserve_mcpu": 10, "reserve_mib": 10, "reserve_slots": 1, "removable": ["singapore-worker-01"]}
        result = kube_capacity(actor, tf, **options)[0]
        self.assertEqual(result["reserved_cpu_mcpu"], 270)
        self.assertFalse(result["removable"])
        node["spec"]["providerID"] = "unknown"
        with self.assertRaisesRegex(ValueError, "identity"):
            kube_capacity(actor, tf, **options)

    def test_k6_and_evidence_authentication(self):
        metrics = {name: {"values": values} for name, values in {
            "http_req_duration": {"p(95)": 30}, "http_req_failed": {"rate": 0.01},
            "http_reqs": {"count": 600, "rate": 10}, "dropped_iterations": {"count": 0},
        }.items()}
        metrics["checks"] = {"thresholds": {"rate==1": {"ok": True}}}
        metrics["dropped_iterations"]["thresholds"] = {"count==0": {"ok": True}}
        profile = k6_profile({"metrics": metrics}, {}, evidence={}, slo_ms=50, minimum_seconds=60,
                             min_requests=200, max_error_bp=100, monitoring={"cpu_pct": 60, "memory_pct": 50})
        self.assertEqual(profile["sustainable_milli_rps"], 7920)
        record = signed({"digest": "one"}, "sample")
        self.assertEqual(verify(record, kind="sample", key=KEY, now=NOW, max_age=timedelta(minutes=3))["digest"], "one")
        with self.assertRaisesRegex(ValueError, "expired"):
            verify(record, kind="sample", key=KEY, now=NOW + timedelta(minutes=3), max_age=timedelta(minutes=3))
        record["payload"]["digest"] = "tampered"
        with self.assertRaisesRegex(ValueError, "untrusted"):
            verify(record, kind="sample", key=KEY, now=NOW, max_age=timedelta(minutes=3))

    def test_deployment_snapshot_builder_through_solver(self):
        raw = mocked_deployment_payload()
        service = raw["services"][0]
        route = raw["routing_profiles"][0]
        candidate = {**{k: route[k] for k in ("profile_id", "service_id", "image_digest", "weights", "required_clusters")},
                     "destinations": {"normal": ["ap-southeast-1"]}, "uncertainty_bp": 0, "charges": {"test": "1"}}
        route_data = {"identity": {k: candidate[k] for k in ("profile_id", "service_id", "image_digest", "weights")},
                      "samples": {"normal": {"vietnam": [{"origin": "vietnam", "region": "ap-southeast-1",
                                                         "status": 200, "elapsed_ms": 12,
                                                         "observed_at": NOW.isoformat()}] * 20}}}
        policy = {"base_revision": raw["base_revision"], "horizon_seconds": 3600, "budget_microusd": 100_000,
                  "regions": {}, "services": [{"spec": service, "demand_queries": {
                      "normal": {"vietnam": ["ap-southeast-1/rps", "ap-southeast-1/age"]}}}],
                  "route_candidates": {candidate["profile_id"]: candidate}, "rates": {"test": {}},
                  "fixed_charges": {"test": "1"}, "baseline_charges": {"test": "1"}, "failed_clusters": {"normal": []}}
        artifacts = {"inventory": {}, "k6": [], "routes": [signed(route_data, "route-samples")]}
        for cluster, region in REGIONS.items():
            policy["regions"][region] = {"cluster_id": cluster, "reserved_vcpu": 0, "kube_capacity": {}, "queries": {},
                                         "max_add": 0, "max_remove": 0, "worker_usage_per_hour": {"test": "1"},
                                         "transition_charges": {"add": {"test": "1"}, "remove": {"test": "1"}}}
            artifacts["inventory"][region] = {"aws_region": region, "cluster_id": cluster, "architecture": "amd64",
                                              "worker_type": "t3.small", "worker_selector": {"platform.nt548/pool": cluster},
                                              "worker_floor": 1}
        for profile in raw["workload_profiles"]:
            identity = {k: v for k, v in profile.items() if k not in {"evidence", "sustainable_milli_rps"}}
            summary = {"metrics": {n: {"values": v} for n, v in {
                "http_req_duration": {"p(95)": 12}, "http_req_failed": {"rate": 0},
                "http_reqs": {"count": 400, "rate": 5}, "dropped_iterations": {"count": 0},
            }.items()}}
            summary["metrics"]["checks"] = {"thresholds": {"rate==1": {"ok": True}}}
            summary["metrics"]["dropped_iterations"]["thresholds"] = {"count==0": {"ok": True}}
            artifacts["k6"].append(signed({"identity": identity, "summary": summary,
                                           "monitoring": {"cpu_pct": 40, "memory_pct": 30}}, "k6-profile"))
        rate = {"test": {"usd": "0.001", "begin": "0", "end": "Inf"}}
        class AWS:
            def client(self, name, **kwargs):
                return object()
        def capacity(client, tf):
            original = next(c for c in raw["clusters"] if c["cluster_id"] == tf["cluster_id"])
            return original["nodes"][:1]
        clients = {region: object() for region in REGIONS.values()}
        with tempfile.TemporaryDirectory() as tmp, patch.multiple(
            "integration.snapshot", prices=lambda *args: rate, kube_capacity=capacity,
            ec2_quota=lambda *args, **kw: {"quota_vcpu": 16, "other_vcpu": 2, "reserved_vcpu": 0, "worker_vcpu": 2},
            deployment_replicas=lambda *args: 0,
            prometheus=lambda *args: {"rps": {"value": "1.5"}, "age": {"value": "5"}},
        ):
            args = dict(aws=AWS(), kube=clients, prom=clients, keys={"profiler": KEY, "prober": KEY},
                        root=Path(tmp), now=NOW)
            snapshot = build(policy, artifacts, **args)
            self.assertEqual(snapshot.mode, "deployment")
            self.assertTrue((Path(tmp) / (snapshot.sources["pricing"].artifact_hash + ".json")).exists())
            result = solve(snapshot, "ilp", now=NOW)
            self.assertIsNotNone(result.plan, result)
            plan = prepare_intent(snapshot, result.plan, now=NOW)
            self.assertEqual(plan.routing["demo-work"], {"singapore": 100})
            artifacts["k6"].pop()
            with self.assertRaisesRegex(ValueError, "missing compatible"):
                build(policy, artifacts, **args)


class IntegrationTests(unittest.TestCase):
    def test_binary_and_state_binding_and_mock_apply(self):
        snap, intent, scoped = regional.InfraTests().inputs()
        request = regional_request(snap, intent, scoped, now=NOW)
        plan = regional.fixture_plan(request)
        binary = b"synthetic-plan-bytes"
        revision = "a" * 40
        receipt = signed({"plan_id": intent.plan_id, "snapshot_id": intent.snapshot_id,
                          "base_revision": intent.base_revision, "revision": revision, "region": REGIONS["singapore"],
                          "state_serial": 3, "state_lineage": "offline", "binary_sha256": sha256(binary).hexdigest(),
                          "plan_json_sha256": digest(plan), "request_sha256": digest(request)}, "terraform-approval")
        identity = dict(key=KEY, now=NOW, intent=intent, revision=revision, region=REGIONS["singapore"],
                        serial=3, lineage="offline", binary=binary, plan_json=plan, request=request)
        approval(receipt, **identity)
        for patch_data in ({"binary": b"changed"}, {"serial": 4}, {"revision": "b" * 40}):
            with self.assertRaisesRegex(ValueError, "exact plan"):
                approval(receipt, **{**identity, **patch_data})
        calls = []
        def local(root, args, **options):
            calls.append(args)
            if "rev-parse" in args:
                return revision.encode()
            if "status" in args:
                return b""
            if args[1] == "state":
                return b'{"serial":3,"lineage":"offline"}'
            if args[1] == "show":
                return json.dumps(plan).encode()
            if args[1] == "apply":
                self.assertEqual(Path(args[-1]).read_bytes(), binary)
                return b"mock only"
            raise AssertionError(args)
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"NT548_LIVE_APPROVED_PLAN_ID": intent.plan_id}):
            config = Path(tmp)
            root = config / "infra/multi-region/roots/singapore"
            root.mkdir(parents=True)
            binary_path = config / "fixture.bin"
            binary_path.write_bytes(binary)
            result = apply_saved(config=config, root=root, plan_path=binary_path, request=request, intent=intent,
                                 envelope=receipt, key=KEY, database=config / "journal", gate=regional.GATE.gate, now=NOW,
                                 runner=local, quota=lambda: {"quota_vcpu": 16, "other_vcpu": 2, "reserved_vcpu": 0})
            self.assertTrue(result["apply_required"])
            self.assertEqual(sum(call[1] == "apply" for call in calls), 1)

            def interrupted(root, args, **options):
                if args[:2] == ["terraform", "apply"]:
                    raise RuntimeError("fixture: partial provisioning failure")
                return local(root, args, **options)

            journal = config / "failed-journal"
            with self.assertRaisesRegex(RuntimeError, "partial provisioning failure"):
                apply_saved(config=config, root=root, plan_path=binary_path, request=request, intent=intent,
                            envelope=receipt, key=KEY, database=journal, gate=regional.GATE.gate, now=NOW,
                            runner=interrupted, quota=lambda: {"quota_vcpu": 16, "other_vcpu": 2, "reserved_vcpu": 0})
            region = REGIONS["singapore"]
            with self.assertRaisesRegex(ValueError, "holds a lock"):
                with region_lock(journal, region, intent.plan_id):
                    self.fail("a partial apply must keep the regional lock")
            observed = {"serial": 4, "lineage": "offline"}
            reconciliation = signed({"region": region, "ticket": intent.plan_id,
                                     "observed_state_sha256": digest(observed)}, "regional-reconciliation")
            with self.assertRaisesRegex(ValueError, "current state"):
                release_reconciled(journal, region=region, ticket=intent.plan_id, observed={"serial": 5},
                                   receipt=reconciliation, key=KEY, now=NOW)
            release_reconciled(journal, region=region, ticket=intent.plan_id, observed=observed,
                               receipt=reconciliation, key=KEY, now=NOW)
            with region_lock(journal, region, intent.plan_id):
                pass

    def test_protected_journal_rejects_skipped_stages_and_double_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "status.db"
            with region_lock(db, "singapore", "one"):
                with self.assertRaisesRegex(ValueError, "holds a lock"):
                    with region_lock(db, "singapore", "two"):
                        pass
            options = dict(ticket="one", region="singapore", key=KEY, now=NOW)
            def event(stage):
                return signed({"ticket": "one", "region": "singapore", "stage": stage}, "stage")
            with self.assertRaisesRegex(ValueError, "prerequisite"):
                advance(db, event=event("ROUTED"), **options)
            for stage in ("APPROVED", "INFRA_APPLIED", "REGIONAL_READY", "PROMOTION_PR", "ARGO_SYNCED",
                          "WORKLOAD_HEALTHY", "ROUTED"):
                record = event(stage)
                self.assertEqual(advance(db, event=record, **options), stage)
                self.assertEqual(advance(db, event=record, **options), stage)
            self.assertEqual(status(db, ticket="one"), {"singapore": "ROUTED"})

    def test_health_gate_distribution_and_atomic_rollback_diff(self):
        raw = mocked_deployment_payload()
        snap = OptimizationInputSnapshot.seal(raw)
        intent = prepare_intent(snap, solve(snap, "ilp", now=NOW).plan, now=NOW)
        cluster = next(k for k, v in intent.routing["demo-work"].items() if v)
        workload = intent.workloads[cluster]["demo-work"]
        regional = {c: {"origin": f"https://{c}.example.invalid", "ipv4": f"198.51.100.{i}",
                        "health_check_id": f"offline-{i}"} for i, c in enumerate(REGIONS, 1)}
        config = {"name": "demo.example.invalid", "regions": regional, "ttl": 60}
        health = {"plan_id": intent.plan_id, "cluster_id": cluster, "service_id": "demo-work",
                  "image_digest": workload.image_digest, "ready_replicas": workload.replicas,
                  "https_origin": regional[cluster]["origin"], "ipv4": regional[cluster]["ipv4"],
                  "global_host": "demo.example.invalid.", "tls_verified": True}
        desired = desired_records(intent, "demo-work", config, {cluster: signed(health, "workload-health")},
                                  key=KEY, now=NOW)
        direct_plan = intent.plan.model_copy(update={"routes": {"demo-work": "regional-direct-" + cluster}})
        direct = intent.model_copy(update={"plan": direct_plan})
        with self.assertRaisesRegex(ValueError, "cannot publish weighted"):
            desired_records(direct, "demo-work", {}, {}, key=KEY, now=NOW)
        with self.assertRaisesRegex(ValueError, "sustainable capacity"):
            capacity_for_release(snap, intent, "demo-work", now=NOW)
        raw["services"][0]["current_replicas"] = {cluster: workload.replicas}
        capacity_for_release(OptimizationInputSnapshot.seal(raw), intent, "demo-work", now=NOW)
        with self.assertRaisesRegex(ValueError, "readiness"):
            desired_records(intent, "demo-work", config,
                            {cluster: signed({**health, "ready_replicas": 0}, "workload-health")}, key=KEY, now=NOW)
        original = {"rollback": {**next(iter(desired.values())), "SetIdentifier": "rollback"}}
        self.assertEqual([change["Action"] for change in changes(desired, original)], ["DELETE", "UPSERT"])
        rows = [{"region": cluster, "status": 200}] * 20
        self.assertEqual(verify_distribution(rows, {cluster: 1.0}, minimum=20, tolerance=0.05), {cluster: 1.0})
        with self.assertRaisesRegex(ValueError, "calibrated"):
            verify_distribution(rows, {cluster: 0.5, "other": 0.5}, minimum=20, tolerance=0.05)

    def test_regional_only_evidence_has_exact_single_endpoint(self):
        from integration.snapshot import regional_target

        route = {"profile_id": "regional-direct-singapore", "weights": {"singapore": 100},
                 "required_clusters": ["singapore"], "destinations": {"normal": ["ap-southeast-1"]}}
        regions = {"ap-southeast-1": {"cluster_id": "singapore", "https_origin": "https://demo.example.org"}}
        self.assertEqual(regional_target(route, regions), "https://demo.example.org")
        with self.assertRaisesRegex(ValueError, "without failover"):
            regional_target({**route, "destinations": {**route["destinations"], "failure": ["ap-south-1"]}}, regions)
        with self.assertRaisesRegex(ValueError, "disagree"):
            regional_target({**route, "weights": {"tokyo": 100}, "required_clusters": ["tokyo"]}, regions)

    def test_gitops_scope_and_three_private_destinations(self):
        for wrong in ("QuanTran2510/NT548-config-repo", "fixture/config"):
            with self.assertRaisesRegex(ValueError, "personal config fork"):
                PullRequests(wrong, "not-a-real-token", client=Client({}))
        repo = PullRequests(FORK_CONFIG_REPOSITORY, "not-a-real-token", client=Client({}))
        with self.assertRaisesRegex(ValueError, "subtree"):
            repo.submit("a" * 64, "b" * 40, {"infra/some.tf": {}}, promotion=True)
        targets = {key: f"https://10.1.0.{i}:6443" for i, key in enumerate(REGIONS, start=10)}
        with self.assertRaisesRegex(ValueError, "personal config fork"):
            project("https://github.com/QuanTran2510/NT548-config-repo.git", targets, ["demo-work"])
        approved = project(FORK_CONFIG_URL, targets, ["demo-work"])
        self.assertEqual(len(approved["spec"]["destinations"]), 3)
        targets["mumbai"] = "https://8.8.8.8:6443"
        with self.assertRaisesRegex(ValueError, "private"):
            project(FORK_CONFIG_URL, targets, ["demo-work"])

    def test_request_authorization_and_idempotency_without_remote_pr(self):
        from app import app
        from datetime import datetime
        token = "offline-only-bearer-token-" + "x" * 32
        snapshot = OptimizationInputSnapshot.seal(mocked_deployment_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "snapshot.json"
            source.write_text(snapshot.model_dump_json())
            settings = root / "request-settings.json"
            settings.write_text(json.dumps({
                "snapshot": str(source), "status_db": str(root / "journal.db"), "repository": "fixture/config",
                "identities": [{"id": "owner", "services": ["demo-work"], "token_sha256": sha256(token.encode()).hexdigest()}],
            }))
            with patch.dict("os.environ", {"NT548_PORTAL_POLICY": str(settings), "NT548_GITHUB_APP_INSTALLATION_TOKEN": ""}), patch(
                "integration.portal.solve", side_effect=lambda snap, solver: solve(snap, solver, now=NOW),
            ), patch("integration.portal.prepare_intent", side_effect=lambda snap, plan: prepare_intent(snap, plan, now=NOW)), patch(
                "integration.portal.datetime", wraps=datetime,
            ) as clock:
                clock.now.return_value = NOW
                client = app.test_client()
                path = "/api/v1/requests/regional-fixture"
                bod = {"services": ["demo-work"], "solver": "ilp"}
                headers = {"Authorization": "Bearer " + token}
                page = client.get("/regional-portal")
                self.assertEqual(page.status_code, 200)
                self.assertIn(b"Load approved services", page.data)
                self.assertEqual(client.get("/api/v1/regional-services").status_code, 401)
                catalog = client.get("/api/v1/regional-services", headers=headers)
                self.assertEqual(catalog.json["snapshot_id"], snapshot.snapshot_id)
                self.assertEqual(catalog.json["services"][0]["service_id"], "demo-work")
                self.assertEqual(client.put(path, json=bod).status_code, 401)
                self.assertEqual(client.put(path, json={**bod, "services": ["other"]}, headers=headers).status_code, 403)
                result = client.put(path, json=bod, headers=headers)
                self.assertEqual(result.status_code, 202)
                self.assertEqual(result.json["status"], "INTENT_READY")
                self.assertEqual(result.json["result"]["validator"], "VALIDATED")
                handoff = client.get(path + "/intent", headers=headers)
                self.assertEqual(handoff.json["intent"]["plan_id"], result.json["plan_id"])
                self.assertEqual(handoff.json["request_id"], "regional-fixture")
                self.assertEqual(client.get(path + "/intent").status_code, 401)
                self.assertEqual(client.put(path, json=bod, headers=headers).json["plan_id"], result.json["plan_id"])
                self.assertEqual(client.put(path, json={**bod, "solver": "greedy"}, headers=headers).status_code, 409)
                self.assertEqual(client.get(path, headers=headers).json["status"], "INTENT_READY")

    def test_benchmark_holds_snapshot_and_labels_first_objective_bound(self):
        snapshot = OptimizationInputSnapshot.seal(mocked_deployment_payload())
        results = compare(snapshot, now=NOW)
        self.assertEqual(results["snapshot_id"], snapshot.snapshot_id)
        self.assertTrue(all(item["feasible_witness"] for item in results["results"].values()))
        self.assertEqual(results["results"]["exhaustive"]["relative_incremental_cost_gap"], 0)

    def test_expired_intent_uses_fresh_unchanged_placement(self):
        from optimization.contracts import PromotionEvidence
        from optimization.gitops import revalidate_intent, render_promotion

        raw = mocked_deployment_payload()
        original = OptimizationInputSnapshot.seal(raw)
        intent = prepare_intent(original, solve(original, "exhaustive", now=NOW).plan, now=NOW)
        after = intent.valid_until + timedelta(seconds=1)
        expires = after + timedelta(seconds=90)
        raw.update(base_revision="b" * 40, created_at=after, valid_until=expires)
        for provenance in [*raw["sources"].values(),
                           *(p["evidence"] for p in raw["workload_profiles"] + raw["routing_profiles"])]:
            provenance.update(collected_at=after, valid_until=expires)
        fresh = OptimizationInputSnapshot.seal(raw)
        revived = revalidate_intent(original, fresh, intent, fresh.base_revision, now=after)
        cluster = next(c for c, services in intent.workloads.items() if services)
        service, workload = next(iter(intent.workloads[cluster].items()))
        evidence = PromotionEvidence(plan_id=intent.plan_id, snapshot_id=intent.snapshot_id, cluster_id=cluster,
                                     service_id=service, image_digest=workload.image_digest,
                                     approved_revision=fresh.base_revision, checked_at=after, readiness_hash="c" * 64,
                                     revalidation=revived)
        result = render_promotion(original, intent, evidence, now=after, fresh=fresh)
        self.assertEqual((result.snapshot_id, result.plan_id), (original.snapshot_id, intent.plan_id))
        with self.assertRaises(ValueError):
            render_promotion(original, intent, evidence, now=after)
        with self.assertRaises(ValueError):
            render_promotion(original, intent, evidence, now=expires, fresh=fresh)
        with self.assertRaises(ValueError):
            revalidate_intent(original, fresh, intent, "a" * 40, now=after)
        raw["services"][0]["slo_ms"] += 1
        with self.assertRaisesRegex(ValueError, "policy changed"):
            revalidate_intent(original, OptimizationInputSnapshot.seal(raw), intent, fresh.base_revision, now=after)


if __name__ == "__main__":
    unittest.main()

