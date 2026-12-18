"""Fixture-only optimizer and saved-plan integration tests."""
from datetime import timedelta
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import unittest

from test_optimization_contracts import NOW, REGIONS, mocked_deployment_payload
from optimization.contracts import OptimizationInputSnapshot
from optimization.gitops import prepare_intent
from optimization.infrastructure import DrainReceipt, ScaleApproval, regional_request
from optimization.solvers import solve

CONFIG_ROOT = Path(os.environ.get("NT548_TEST_CONFIG_ROOT",
                                  str(Path(__file__).resolve().parents[2] / "NT548-config-repo")))
GATE_PATH = CONFIG_ROOT / "infra/multi-region/scripts/plan_gate.py"
SPEC = spec_from_file_location("regional_plan_gate", GATE_PATH)
GATE = module_from_spec(SPEC)
SPEC.loader.exec_module(GATE)
BASE = "i-0123456789abcdef0"
EXTRA = "i-9876543210abcdef0"


def snapshot(target="singapore", remove=False):
    raw = mocked_deployment_payload()
    for cluster in raw["clusters"]:
        name = cluster["cluster_id"]
        cluster.update(worker_type="t3.medium", worker_selector={"platform.nt548/pool": name},
                       quota_vcpu=16 if name == "singapore" else 5)
        for index, node in enumerate(cluster["nodes"], 1):
            node["node_id"] = f"{name}-worker-{index:02d}"
        if remove and name == target:
            cluster.update(max_add=0, max_remove=1)
            cluster["nodes"][1].update(existing=True, ready=True, removable=True)
    for profile in raw["workload_profiles"]:
        profile["worker_type"] = "t3.medium"
    raw["routing_profiles"] = [r for r in raw["routing_profiles"] if r["profile_id"] == target]
    raw["services"][0]["demand"]["normal"]["milli_rps_by_origin"]["vietnam"] = 1500 if remove else 2900
    return OptimizationInputSnapshot.seal(raw)


def fixture_plan(request):
    def change(address, action, instance=None, key=None, resource_type="aws_instance"):
        return {"address": "module.regional." + address, "type": resource_type, "index": key,
                "change": {"actions": [action], "before": {"id": instance} if instance else None}}
    if request["mode"] == "bootstrap":
        changes = [change(addr, "create", resource_type=addr.split(".", 1)[0]) for addr in GATE.ALLOWED_BOOTSTRAP]
    else:
        changes = [change("aws_instance.server", "no-op", "i-00000000000000001"),
                   change("aws_instance.baseline_worker", "no-op", BASE)]
        scope = request["tfvars"]["approval"]
        for label, action in (("add", "create"), ("remove", "delete")):
            if key := scope[label]:
                changes.append(change(f'aws_instance.worker["{key}"]', action, EXTRA if action == "delete" else None, key))
    return {"format_version": "1.2", "complete": True, "applyable": True,
            "configuration": {"provider_config": {"aws": {"expressions": {
                "region": {"constant_value": request["aws_region"]},
            }}}},
            "variables": {key: {"value": val} for key, val in request["tfvars"].items()},
            "resource_changes": changes}


class InfraTests(unittest.TestCase):
    def inputs(self, *, remove=False):
        snap = snapshot(remove=remove)
        result = solve(snap, "ilp", now=NOW)
        self.assertIsNotNone(result.plan, result)
        intent = prepare_intent(snap, result.plan, now=NOW)
        workers = {"singapore-worker-01": BASE}
        drain = None
        if remove:
            workers["singapore-worker-02"] = EXTRA
            drain = DrainReceipt(status="DRAIN_VERIFIED", plan_id=intent.plan_id, cluster_id="singapore",
                                 worker_key="singapore-worker-02", instance_id=EXTRA, node_uid="fixture-only",
                                 evidence_hash="f" * 64, checked_at=NOW, valid_until=NOW + timedelta(minutes=4))
        approval = ScaleApproval(plan_id=intent.plan_id, snapshot_id=snap.snapshot_id, aws_region=REGIONS["singapore"],
                                 valid_until=NOW + timedelta(minutes=3), total_cap_microusd=100,
                                 incremental_cap_microusd=20, availability_zone="ap-southeast-1a",
                                 instance_profile="offline-fixture", current_workers=workers, drain=drain)
        return snap, intent, approval

    def test_baseline_scale_out_scale_in(self):
        add = regional_request(*self.inputs(), now=NOW)
        baseline = 0
        for cluster, region in REGIONS.items():
            tfvars = add["tfvars"]
            bootstrap = {**add, "mode": "bootstrap", "cluster_id": cluster, "aws_region": region,
                         "tfvars": {**tfvars, "extra_workers": [], "availability_zone": region + "a",
                                    "approval": {**tfvars["approval"], "add": None}}}
            changes = GATE.gate(fixture_plan(bootstrap), bootstrap, now=NOW)["changed"]
            baseline += sum(key.startswith("module.regional.aws_instance.") for key in changes)
        self.assertEqual(baseline, 6)
        action = GATE.gate(fixture_plan(add), add, now=NOW)["changed"]
        self.assertEqual(action, {'module.regional.aws_instance.worker["singapore-worker-02"]': "create"})
        self.assertEqual(baseline + len(action), 7)
        remove = regional_request(*self.inputs(remove=True), now=NOW)
        deletion = GATE.gate(fixture_plan(remove), remove, now=NOW)["changed"]
        self.assertEqual(deletion, {'module.regional.aws_instance.worker["singapore-worker-02"]': "delete"})
        self.assertEqual(baseline + len(action) - len(deletion), 6)

    def test_expired_scale_out_needs_fresh_proof_of_shortage(self):
        snap, intent, approval = self.inputs()
        current = snap.valid_until + timedelta(seconds=1)
        payload = snap.model_dump(mode="python")
        payload.update(created_at=current, valid_until=current + timedelta(minutes=2), base_revision="9" * 40)
        evidence = list(payload["sources"].values()) + [p["evidence"] for p in
                   (*payload["workload_profiles"], *payload["routing_profiles"])]
        for item in evidence:
            item.update(collected_at=current, valid_until=current + timedelta(minutes=2))
        fresh = OptimizationInputSnapshot.seal(payload)
        renewed_approval = approval.model_copy(update={"valid_until": current + timedelta(minutes=1)})
        with self.assertRaisesRegex(ValueError, "cannot export intent"):
            regional_request(snap, intent, renewed_approval, now=current)
        request = regional_request(snap, intent, renewed_approval, now=current, fresh=fresh,
                                   approved_revision=fresh.base_revision)
        self.assertEqual(request["revalidation"]["snapshot_id"], fresh.snapshot_id)
        self.assertEqual(request["tfvars"]["approval"]["add"], "singapore-worker-02")
        self.assertEqual(request["tfvars"]["approval"]["id"], intent.plan_id)
        payload["services"][0]["demand"]["normal"]["milli_rps_by_origin"]["vietnam"] = 1500
        enough = OptimizationInputSnapshot.seal(payload)
        with self.assertRaisesRegex(ValueError, "workers are insufficient"):
            regional_request(snap, intent, renewed_approval, now=current, fresh=enough,
                             approved_revision=enough.base_revision)

    def test_replace_delete_protected_or_wrong_region(self):
        request = regional_request(*self.inputs(remove=True), now=NOW)
        for index in (0, 1):
            plan = fixture_plan(request)
            plan["resource_changes"][index]["change"]["actions"] = ["delete"]
            with self.assertRaisesRegex(ValueError, "protected"):
                GATE.gate(plan, request, now=NOW)
        plan = fixture_plan(request)
        plan["resource_changes"][-1]["change"]["actions"] = ["delete", "create"]
        with self.assertRaisesRegex(ValueError, "replacement"):
            GATE.gate(plan, request, now=NOW)
        plan["configuration"]["provider_config"]["aws"]["expressions"]["region"]["constant_value"] = "ap-south-1"
        with self.assertRaisesRegex(ValueError, "wrong regional provider"):
            GATE.gate(plan, request, now=NOW)

    def test_quota_and_missing_wrong_or_stale_drain(self):
        for target in ("mumbai", "tokyo"):
            self.assertEqual(solve(snapshot(target), "ilp", now=NOW).status, "INFEASIBLE_PROVEN")
        snap, intent, approval = self.inputs(remove=True)
        request = regional_request(snap, intent, approval, now=NOW)
        for receipt in (None, approval.drain.model_copy(update={"instance_id": BASE})):
            with self.assertRaisesRegex(ValueError, "drain"):
                regional_request(snap, intent, approval.model_copy(update={"drain": receipt}), now=NOW)
        with self.assertRaisesRegex(ValueError, "approval expired"):
            GATE.gate(fixture_plan(request), request, now=NOW + timedelta(minutes=6))


if __name__ == "__main__":
    unittest.main()

