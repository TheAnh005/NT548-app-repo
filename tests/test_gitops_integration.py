"""Offline cross-repository Helm rendering and artifact isolation tests."""
from datetime import timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import yaml

from test_optimization_contracts import DIGEST, NOW, REGIONS, mocked_deployment_payload
from optimization.contracts import CalibrationValues, OptimizationInputSnapshot, PromotionEvidence
from optimization.export_schemas import export
from optimization.gitops import prepare_intent, render_promotion
from optimization.solvers import solve

APP = Path(__file__).resolve().parents[1]
CONFIG = APP.parent / "NT548-config-repo"

GO_TEMPLATE = r'''
package main
import ("encoding/json"; "os"; "strconv"; "text/template")
func main() {
    templateBytes, err := os.ReadFile(os.Args[1]); if err != nil { panic(err) }
    dataBytes, err := os.ReadFile(os.Args[2]); if err != nil { panic(err) }
    var data map[string]interface{}
    if err := json.Unmarshal(dataBytes, &data); err != nil { panic(err) }
    funcs := template.FuncMap{
        "toJson": func(v interface{}) string { b, err := json.Marshal(v); if err != nil {panic(err)}; return string(b) },
        "int": func(v float64) int { return int(v) },
        "quote": strconv.Quote,
    }
    t, err := template.New("application-values").Funcs(funcs).Option("missingkey=error").Parse(string(templateBytes))
    if err != nil { panic(err) }
    if err := t.Execute(os.Stdout, data); err != nil { panic(err) }
}
'''


def write(file, payload):
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(payload), encoding="utf-8")
    return file


def run(*args):
    return subprocess.run(args, text=True, capture_output=True, check=True, cwd=APP, timeout=120)


def render(values):
    manifest = run("helm", "template", "demo-work", str(CONFIG / "charts/service"), "-f", str(values))
    return next(doc for doc in yaml.safe_load_all(manifest.stdout) if doc and doc["kind"] == "Deployment")


class IntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        payload = mocked_deployment_payload()
        payload["services"][0].update(min_regions=3, replica_ceiling=5)
        cls.snapshot = OptimizationInputSnapshot.seal(payload)
        result = solve(cls.snapshot, "ilp", now=NOW)
        if result.plan is None:
            raise AssertionError(result)
        cls.plan = result.plan
        cls.intent = prepare_intent(cls.snapshot, cls.plan, now=NOW)
        cls.appset = yaml.safe_load((CONFIG / "argocd/applicationset.yaml").read_text(encoding="utf-8"))

    def evidence(self, cluster):
        return PromotionEvidence(plan_id=self.plan.plan_id, snapshot_id=self.snapshot.snapshot_id,
                                 cluster_id=cluster, service_id="demo-work", image_digest=DIGEST,
                                 approved_revision="3" * 40, readiness_hash="f" * 64, checked_at=NOW)

    def test_schemas_match_producer_and_prepare_cannot_promote(self):
        generators = self.appset["spec"]["generators"][0]["matrix"]["generators"]
        self.assertEqual(generators[0]["git"]["files"], [{"path": "promoted/*/*.json"}])
        self.assertEqual(generators[1]["clusters"]["selector"]["matchLabels"], {
            "platform.nt548/cluster-id": "{{ .cluster_id }}", "platform.nt548/aws-region": "{{ .aws_region }}",
        })
        self.assertNotIn("automated", self.appset["spec"]["template"]["spec"]["syncPolicy"])
        with TemporaryDirectory() as folder:
            root = Path(folder)
            export(root / "schemas")
            for contract in (CONFIG / "schemas").glob("*.json"):
                self.assertEqual(json.loads(contract.read_text()), json.loads((root / "schemas" / contract.name).read_text()))
            write(root / "intents" / f"{self.intent.plan_id}.json", self.intent.model_dump(mode="json"))
            counts = self.guard(root)
            self.assertEqual(counts, {"intents": 1, "promoted": 0, "calibration": 0})
            # Moving the same prepare artifact into the monitored path is rejected.
            write(root / "promoted/singapore/demo-work.json", self.intent.model_dump(mode="json"))
            with self.assertRaises(subprocess.CalledProcessError):
                self.guard(root)

    def guard(self, root):
        return json.loads(run(sys.executable, str(CONFIG / "scripts/check_gitops.py"), "--root", str(root)).stdout)

    def test_three_region_promotion_guard_and_helm(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            write(root / "intents" / f"{self.intent.plan_id}.json", self.intent.model_dump(mode="json"))
            (root / "render.go").write_text(GO_TEMPLATE, encoding="utf-8")
            template = self.appset["spec"]["template"]["spec"]["source"]["helm"]["values"]
            (root / "values.tmpl").write_text(template, encoding="utf-8")
            for cluster, region in REGIONS.items():
                with self.subTest(cluster=cluster):
                    promoted = render_promotion(self.snapshot, self.intent, self.evidence(cluster), now=NOW)
                    path = write(root / "promoted" / cluster / "demo-work.json", promoted.model_dump(mode="json"))
                    rendered = run("go", "run", str(root / "render.go"), str(root / "values.tmpl"), str(path))
                    (root / "values.yaml").write_text(rendered.stdout, encoding="utf-8")
                    deployment = render(root / "values.yaml")
                    pod = deployment["spec"]["template"]["spec"]
                    self.assertEqual(pod["nodeSelector"]["platform.nt548/pool"], cluster)
                    self.assertEqual(pod["containers"][0]["image"], "ghcr.io/theanh005/nt548-workload@" + DIGEST)
                    self.assertEqual(deployment["metadata"]["annotations"]["placement.nt548/plan-id"], self.plan.plan_id)
                    self.assertIn({"name": "AWS_REGION", "value": region}, pod["containers"][0]["env"])
                    self.assertEqual(deployment["spec"]["replicas"], promoted.workload.replicas)
            self.assertEqual(self.guard(root)["promoted"], 3)
            obj = json.loads(path.read_text())
            obj["workload"]["replicas"] += 1
            write(path, obj)
            with self.assertRaises(subprocess.CalledProcessError):
                self.guard(root)

    def test_calibration_path_and_expired_promotion(self):
        with self.assertRaisesRegex(ValueError, "intent"):
            render_promotion(self.snapshot, self.intent, self.evidence("singapore"), now=NOW + timedelta(minutes=10))
        with TemporaryDirectory() as folder:
            root = Path(folder)
            workload = self.intent.workloads["singapore"]["demo-work"]
            calibration = CalibrationValues(calibration_id="calibration-one", workload=workload,
                                            max_duration_seconds=60, max_rps=50)
            artifact = write(root / "calibration/calibration-one.json", calibration.model_dump(mode="json"))
            output = run(sys.executable, str(CONFIG / "scripts/check_gitops.py"), "--calibration-values", str(artifact))
            values = write(root / "helm-values.json", json.loads(output.stdout))
            deployment = render(values)
            annotations = deployment["spec"]["template"]["metadata"]["annotations"]
            self.assertEqual(annotations["placement.nt548/calibration-id"], "calibration-one")
            self.assertEqual(annotations["placement.nt548/deployment-mode"], "calibration")
            self.assertNotIn("placement.nt548/plan-id", annotations)
            self.assertEqual(self.guard(root), {"intents": 0, "promoted": 0, "calibration": 1})

    def test_authenticated_portal_preview_and_legacy_submit_lock(self):
        from app import app

        config = {"PLACEMENT_MODE": "deployment", "PLACEMENT_PREVIEW_TOKEN": "offline-test-token"}
        with TemporaryDirectory() as folder:
            path = write(Path(folder) / "snapshot.json", {"mode": "deployment"})
            config["PLACEMENT_SNAPSHOT_FILE"] = str(path)
            with patch.dict(os.environ, config), patch(
                "app.solve_snapshot", side_effect=lambda snapshot, name: solve(snapshot, name, now=NOW),
            ) as solver, patch(
                "app.prepare_intent", side_effect=lambda snapshot, plan: prepare_intent(snapshot, plan, now=NOW),
            ):
                client = app.test_client()
                headers = {"Authorization": "Bearer offline-test-token"}
                self.assertEqual(client.post("/api/v1/placement/preview").status_code, 401)
                self.assertEqual(client.post("/api/portal/submit").status_code, 503)
                self.assertEqual(client.post("/api/v1/placement/preview", headers=headers).status_code, 422)
                solver.assert_not_called()
                write(path, self.snapshot.model_dump(mode="json"))
                result = client.post("/api/v1/placement/preview?solver=greedy", headers=headers)
                self.assertEqual(result.status_code, 200, result.get_json())
                self.assertEqual(result.get_json()["intent"]["phase"], "prepare")

    def test_local_cli_writes_only_prepare_and_checks_revision(self):
        from export_placement import main

        with TemporaryDirectory() as folder:
            root = Path(folder)
            repo = root / "local-config"
            run("git", "init", "-q", str(repo))
            run("git", "-C", str(repo), "-c", "user.email=fixture@example.invalid",
                "-c", "user.name=Fixture", "commit", "-q", "--allow-empty", "-m", "fixture base")
            base = run("git", "-C", str(repo), "rev-parse", "HEAD").stdout.strip()
            path = write(root / "snapshot.json", self.snapshot.model_dump(mode="json"))
            args = ["--config-repo", str(repo), "--snapshot", str(path), "--solver", "greedy", "--write-intent"]
            with patch("export_placement.solve_snapshot",
                       side_effect=lambda snapshot, solver: solve(snapshot, solver, now=NOW)), patch(
                "export_placement.prepare_intent",
                side_effect=lambda snapshot, plan: prepare_intent(snapshot, plan, now=NOW),
            ):
                self.assertEqual(main(args), 2)
                self.assertEqual(self.guard(repo)["intents"], 0)
                payload = {**mocked_deployment_payload(), "base_revision": base}
                snapshot = OptimizationInputSnapshot.seal(payload)
                write(path, snapshot.model_dump(mode="json"))
                self.assertEqual(main(args), 0)
                self.assertEqual(main(args), 0)
                self.assertEqual(self.guard(repo), {"intents": 1, "promoted": 0, "calibration": 0})
                self.assertEqual(run("git", "-C", str(repo), "rev-parse", "HEAD").stdout.strip(), base)


if __name__ == "__main__":
    unittest.main()

