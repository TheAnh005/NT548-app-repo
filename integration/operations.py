"""CLI for collector runs and explicitly approved protected stages."""
import argparse
from datetime import datetime, timedelta, timezone
from http.client import HTTPSConnection
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl

from optimization.contracts import DeploymentIntent, OptimizationInputSnapshot
from optimization.gitops import render_promotion
from optimization.contracts import PromotionEvidence
from optimization.infrastructure import DrainReceipt, ScaleApproval, regional_request
from .argo import cluster_secret, project, regional_access, synced
from .clients import HTTPS, https_origin
from .collectors import ec2_quota, incurred_cost, kube_capacity
from .control import advance, apply_bootstrap, apply_saved, region_lock, release_reconciled, run_tool
from .evidence import digest, sign, verify
from .github import PullRequests
from .pilot_window import verified_window
from .routing import capacity_for_release, current_records, desired_records, hostname, kubernetes_health, publish, verify_distribution
from .snapshot import build
from .telemetry import http_samples


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def key(name):
    return bytes.fromhex(os.environ["NT548_" + name.upper() + "_KEY"])


def put(path, payload):
    path = Path(path)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, sort_keys=True, indent=2)


def api(config, *, kube=False):
    transport = {}
    if kube:
        https_origin(config["origin"], private=True)
        transport = {name: config.get(name) for name in ("client_cert", "client_key", "proxy")}
    return HTTPS(config["origin"], ca_file=config.get("ca_file"),
                 token=os.environ[config["token_env"]] if "token_env" in config else None,
                 basic=(config["username"], os.environ[config["password_env"]]) if "username" in config else None,
                 **transport)


def session(config):
    import boto3
    expected = os.environ["NT548_AWS_ACCOUNT_ID"]
    selected = config.get("profile")
    if selected and selected != os.environ.get("AWS_PROFILE"):
        raise ValueError("configured AWS profile must match the Terraform process profile")
    active = boto3.Session(profile_name=selected)
    caller = active.client("sts", region_name="us-east-1").get_caller_identity()
    if caller["Account"] != expected or ":assumed-role/" not in caller["Arn"]:
        raise ValueError("protected AWS role/account scope mismatch")
    return active


def config_gate(base):
    spec = importlib.util.spec_from_file_location(
        "regional_plan_gate", base / "infra/multi-region/scripts/plan_gate.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.gate


def binding(intent):
    if os.environ.get("NT548_LIVE_APPROVED_PLAN_ID") != intent.plan_id:
        raise ValueError("live stage is not approved for this intent")


def probe_ip(ipv4, domain, expected_region, ca_file=None):
    address = ipaddress.IPv4Address(ipv4)
    if not address.is_global:
        raise ValueError("regional edge IPv4 must be Internet routable")
    conn = HTTPSConnection(domain.rstrip("."), timeout=6, context=ssl.create_default_context(cafile=ca_file))
    # TCP connects directly to the owned EIP while HTTPS validates the requested host/SNI.
    conn._create_connection = lambda addr, timeout, source: socket.create_connection((str(address), addr[1]), timeout, source)
    try:
        conn.request("GET", "/readyz")
        response = conn.getresponse()
        return response.status == 200 and response.getheader("X-Served-Region") == expected_region
    finally:
        conn.close()


def command(name, config, data):
    now = datetime.now(timezone.utc)
    stage = {"snapshot": "snapshot", "sample": "observation", "calibration": "calibration",
             "seal-measurement": "calibration", "apply-bootstrap": "provisioning",
             "regional-request": "provisioning", "plan-regional": "provisioning", "apply-saved": "provisioning",
             "ready": "observation", "promotion": "observation", "argo-sync": "observation",
             "health": "observation", "regional-health": "observation"}.get(name)
    window = None
    envelope = None
    if stage and config.get("pilot_identity"):
        envelope = read(data["pilot_window"])
        window = verified_window(envelope, key=key("approver"), now=now, stage=stage,
                                 identity=config["pilot_identity"])
    if name == "snapshot":
        inputs = read(data["inputs"])
        policy = read(data["policy"])
        approved = verify(read(data["approval"]), kind="policy-approval", key=key("approver"),
                          now=now, max_age=timedelta(days=1))
        revision = run_tool(Path(config["config_checkout"]), ["git", "rev-parse", "HEAD"]).decode().strip()
        if approved != {"base_revision": revision, "policy_hash": digest(policy)} or policy["base_revision"] != revision:
            raise ValueError("collector policy differs from the exact approved Git revision")
        if window and (policy["budget_microusd"] > window.budget_microusd or any(
                cfg["max_add"] > (window.max_additional_workers if region == window.expansion_region else 0)
                for region, cfg in policy["regions"].items())):
            raise ValueError("collector capacity or budget exceeds the signed pilot window")
        value = build(policy, inputs, aws=session(config),
                      kube={k: api(v, kube=True) for k, v in config["kubernetes"].items()},
                      prom={k: api(v) for k, v in config["prometheus"].items()},
                      keys={"profiler": key("profiler"), "prober": key("prober")}, root=Path(data["artifacts"]),
                      deadline=window.snapshot_until if window else None)
        return value.model_dump(mode="json")
    if name == "sample":
        endpoint = config["probes"][data["target"]]
        origin = os.environ["NT548_PROBE_ORIGIN"]
        if origin not in {"singapore", "mumbai", "tokyo", "vietnam"} or data["origin"] != origin:
            raise ValueError("sample origin differs from the configured vantage")
        return http_samples(api(endpoint), endpoint["path"], origin=origin,
                            expected=set(endpoint["expected_regions"]), count=data["count"])
    if name == "seal-measurement":
        kinds = {"k6-profile": ("profiler", timedelta(hours=24)), "route-samples": ("prober", timedelta(minutes=15)),
                 "regional-direct-samples": ("prober", timedelta(minutes=15)),
                 "worker-slot": ("profiler", timedelta(hours=24))}
        role, ttl = kinds[data["kind"]]
        # Only the trusted measurement runner may sign raw k6/probe artifacts from an approved collection window.
        expires = min(now + ttl, window.observation_until) if window else now + ttl
        return sign(read(data["artifact"]), kind=data["kind"], key=key(role), now=now, expires=expires)
    if name == "billing":
        aws = session(config)
        return incurred_cost(aws.client("ce", region_name="us-east-1"), **data)
    if name == "observe-distribution":
        return verify_distribution(read(data["samples"]), data["expected"], minimum=data["minimum"],
                                   tolerance=data["tolerance"])
    if name == "argo-project":
        return project(config["repository_url"], config["argo_targets"], data["namespaces"])
    if name == "argo-rbac":
        return regional_access(data["namespaces"])
    if name == "argo-cluster":
        return cluster_secret(data["cluster"], config["argo_targets"][data["cluster"]],
                              ca_data=Path(data["ca_base64_file"]).read_text().strip(),
                              token=os.environ[data["token_env"]], namespaces=data["namespaces"])
    if name == "calibration":
        from optimization.contracts import CalibrationValues
        approved = verify(read(data["approval"]), kind="calibration", key=key("approver"), now=now,
                          max_age=timedelta(hours=2))
        calibration = CalibrationValues.model_validate(approved["calibration"])
        return calibration.model_dump(mode="json")
    if name == "record":
        return {"stage": advance(config["journal"], ticket=data["ticket"], region=data["region"],
                                 event=read(data["receipt"]), key=key("stage"), now=now)}
    if name == "resolve-lock":
        region = data["region"]
        base = Path(config["config_checkout"])
        root = base / "infra/multi-region/roots" / config["clusters"][region]
        raw = run_tool(root, ["terraform", "state", "pull"])
        release_reconciled(config["journal"], region=region, ticket=data["ticket"], observed=json.loads(raw or b"{}"),
                           receipt=read(data["approval"]), key=key("approver"), now=now)
        return {"region": region, "status": "RECONCILED"}
    if name == "metrics":
        from .metrics import sample
        from optimization.contracts import OptimizationPlan
        snapshot = OptimizationInputSnapshot.model_validate(read(data["snapshot"]))
        plan = OptimizationPlan.model_validate(read(data["plan"]))
        if plan.snapshot_id != snapshot.snapshot_id or snapshot.content_hash("snapshot_id") != snapshot.snapshot_id:
            raise ValueError("metric inputs do not describe the same snapshot")
        return sample(snapshot, plan, data["solver_seconds"],
                      billing=read(data["billing"]) if data.get("billing") else None, now=now)
    if name == "approval-binding":
        request = read(data["request"])
        base = Path(config["config_checkout"]).resolve()
        region = request["aws_region"]
        root = base / "infra/multi-region/roots" / config["clusters"][region]
        binary = Path(data["binary_plan"]).resolve()
        revision = run_tool(base, ["git", "rev-parse", "HEAD"]).decode().strip()
        state = run_tool(root, ["terraform", "state", "pull"])
        prior = json.loads(state) if state else {}
        plan_json = json.loads(run_tool(root, ["terraform", "show", "-json", str(binary)]))
        result = config_gate(base)(plan_json, request, now=now)
        from hashlib import sha256
        fields = {"revision": revision, "region": region, "state_serial": prior.get("serial", 0),
                  "state_lineage": prior.get("lineage"), "binary_sha256": sha256(binary.read_bytes()).hexdigest(),
                  "plan_json_sha256": digest(plan_json), "request_sha256": digest(request)}
        if request["mode"] == "bootstrap":
            fields["ticket"] = request["tfvars"]["approval"]["id"]
        else:
            fields.update(plan_id=request["tfvars"]["approval"]["id"], snapshot_id=request["snapshot_id"],
                          base_revision=request["base_revision"])
        return fields
    if name == "ingress":
        service = data["service"]
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", service):
            raise ValueError("invalid namespace or service")
        routing = config["routing"][service]
        edge = routing["regions"][data["cluster"]]
        hosts = [hostname(edge["origin"].removeprefix("https://").rstrip("/")).rstrip("."),
                 hostname(routing["name"]).rstrip(".")]
        if len(set(hosts)) != 2 or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,62}", edge["tls_secret"]):
            raise ValueError("separate regional/global names and a scoped TLS Secret are required")
        backend = {"service": {"name": service, "port": {"number": 80}}}
        return {"apiVersion": "networking.k8s.io/v1", "kind": "Ingress",
                "metadata": {"name": service, "namespace": service,
                             "annotations": {"traefik.ingress.kubernetes.io/router.entrypoints": "websecure"}},
                "spec": {"ingressClassName": "traefik", "tls": [{"hosts": hosts, "secretName": edge["tls_secret"]}],
                         "rules": [{"host": host, "http": {"paths": [
                             {"path": path, "pathType": "Exact", "backend": backend}
                             for path in ("/work", "/readyz", "/healthz")
                         ]}} for host in hosts]}}
    if name == "apply-bootstrap":
        request = read(data["request"])
        region = request["aws_region"]
        aws = session(config)
        def quota():
            return ec2_quota(aws.client("ec2", region_name=region), aws.client("service-quotas", region_name=region),
                             {"aws_region": region, "nodes": {}, "worker_type": "t3.medium"},
                             reserved_vcpu=config["reserved_vcpu"][region])
        base = Path(config["config_checkout"])
        return apply_bootstrap(config=base, root=Path(data["root"]), plan_path=Path(data["binary_plan"]),
                               request=request, envelope=read(data["approval"]), key=key("approver"),
                               database=config["journal"], gate=config_gate(base), quota=quota)
    intent = DeploymentIntent.model_validate(read(data["intent"]))
    fresh_required = name in {"ready", "promotion", "regional-request", "plan-regional", "apply-saved"} and bool(data.get("fresh_snapshot"))
    if (now >= intent.valid_until and not fresh_required
            and name not in {"argo-sync", "health", "regional-health", "route-binding", "route"}):
        raise ValueError("intent expired")
    renewed = None
    fresh = None
    if fresh_required:
        from optimization.gitops import revalidate_intent

        binding(intent)
        original = OptimizationInputSnapshot.model_validate(read(data["snapshot"]))
        fresh = OptimizationInputSnapshot.model_validate(read(data["fresh_snapshot"]))
        renewed = revalidate_intent(original, fresh, intent, data["approved_revision"], now=now)
        if name in {"regional-request", "plan-regional", "apply-saved"}:
            base = Path(config["config_checkout"])
            revision = run_tool(base, ["git", "rev-parse", "HEAD"]).decode().strip()
            merged = run_tool(base, ["git", "show", f"HEAD:intents/{intent.plan_id}.json"])
            if revision != data["approved_revision"] or DeploymentIntent.model_validate_json(merged) != intent:
                raise ValueError("infrastructure requires the exact merged Intent at the revalidated Git revision")
    if name == "regional-request":
        approved = ScaleApproval.model_validate(read(data["scale_approval"]))
        if approved.drain:
            actual = verify(read(data["signed_drain"]), kind="drain", key=key("readiness"), now=now,
                            max_age=timedelta(minutes=5))
            if DrainReceipt.model_validate(actual) != approved.drain:
                raise ValueError("drain evidence differs from the reviewed worker")
        snapshot = OptimizationInputSnapshot.model_validate(read(data["snapshot"]))
        result = regional_request(snapshot, intent, approved, now=now, fresh=fresh,
                                  approved_revision=data.get("approved_revision"))
        if result["tfvars"]["approval"]["add"]:
            if (not window or not renewed or result["aws_region"] != window.expansion_region
                    or result["tfvars"]["approval"]["total_microusd"] > window.budget_microusd
                    or len(result["tfvars"]["extra_workers"]) > window.max_additional_workers
                    or approved.valid_until > window.provisioning_until):
                raise ValueError("scale-out needs a signed pilot window, fresh evidence and approved scope")
        if window:
            result["pilot_window_sha256"] = digest(envelope)
        return result
    if name in {"plan-regional", "apply-saved"}:
        binding(intent)
        request = read(data["request"])
        root = Path(data["root"])
        region = request["aws_region"]
        workers = request["tfvars"]["approval"]
        if request.get("pilot_window_sha256") and (not window or request["pilot_window_sha256"] != digest(envelope)):
            raise ValueError("saved plan is not bound to the active pilot window")
        if workers["add"] and (not window or not renewed or request.get("pilot_window_sha256") != digest(envelope)
                               or region != window.expansion_region or workers["total_microusd"] > window.budget_microusd
                               or len(request["tfvars"]["extra_workers"]) > window.max_additional_workers):
            raise ValueError("scale-out is outside the signed pilot window")
        base = Path(config["config_checkout"]).resolve()
        approved_root = base / "infra" / "multi-region" / "roots" / config["clusters"][region]
        if root.resolve() != approved_root:
            raise ValueError("regional Terraform root is outside the reviewed checkout")
        if name == "plan-regional":
            if not workers["add"] and not workers["remove"]:
                return {"apply_required": False, "reason": "the existing worker pool is sufficient"}
            if run_tool(base, ["git", "status", "--porcelain", "--untracked-files=all"]).strip():
                raise ValueError("regional planning requires a clean Config checkout")
            target = Path(data["plan_directory"]).resolve()
            if target.is_relative_to(base):
                raise ValueError("saved plan artifacts must be outside the Config checkout")
            target.mkdir(mode=0o700)
            variables, binary = target / "request.tfvars.json", target / "regional.tfplan"
            put(variables, request["tfvars"])
            run_tool(root, ["terraform", "plan", "-input=false", "-lock-timeout=30s", f"-var-file={variables}", f"-out={binary}"])
            reviewed = json.loads(run_tool(root, ["terraform", "show", "-json", str(binary)]))
            config_gate(base)(reviewed, request, now=datetime.now(timezone.utc))
            return {"apply_required": True, "request": data["request"], "binary_plan": str(binary)}
        aws = session(config)
        def quota():
            if window:
                window.require_open("provisioning", datetime.now(timezone.utc))
                if aws.client("sts", region_name=region).get_caller_identity()["Account"] != window.aws_account_id:
                    raise ValueError("AWS account differs from the signed pilot")
            tf = json.loads(run_tool(root, ["terraform", "output", "-json", "regional_inventory"]))
            worker_ids = {n: row["instance_id"] for n, row in tf["nodes"].items() if row["role"] == "worker"}
            if worker_ids != request["current_workers"]:
                raise ValueError("Terraform inventory changed since regional approval")
            return ec2_quota(aws.client("ec2", region_name=region), aws.client("service-quotas", region_name=region),
                             tf, reserved_vcpu=config["reserved_vcpu"][region])
        return apply_saved(config=base, root=root, plan_path=Path(data["binary_plan"]), request=request, intent=intent,
                           envelope=read(data["approval"]), key=key("approver"), database=config["journal"],
                           gate=config_gate(base), quota=quota, renewal=renewed)
    if name == "ready":
        region = data["region"]
        tf = read(data["inventory"])
        cluster = tf["cluster_id"]
        if tf["aws_region"] != region or cluster != config["clusters"][region]:
            raise ValueError("regional inventory differs from trusted scope")
        nodes = kube_capacity(api(config["kubernetes"][region], kube=True), tf, reserve_mcpu=0,
                              reserve_mib=0, reserve_slots=0, removable=[])
        required = {k: [0, 0, 0] for k in intent.workers[cluster]}
        for service, placement in intent.plan.allocations.items():
            workload = intent.workloads.get(cluster, {}).get(service)
            for node, count in placement.get(cluster, {}).items():
                for i, units in enumerate((workload.cpu_mcpu, workload.memory_mib, 1)):
                    required[node][i] += units * count
        if set(required) != {node["node_id"] for node in nodes}:
            raise ValueError("worker identities mismatch after provisioning")
        for node in nodes:
            free = [node[field] - node["reserved_" + field] for field in ("cpu_mcpu", "memory_mib", "pod_slots")]
            if not node["ready"] or any(limit < request for limit, request in zip(free, required[node["node_id"]])):
                raise ValueError("regional worker is not ready or lacks approved allocatable capacity")
        payload = {"plan_id": intent.plan_id, "snapshot_id": intent.snapshot_id, "cluster_id": cluster,
                   "workers": sorted(required), "nodes": nodes}
        if renewed:
            for service in intent.workloads[cluster]:
                edge = config["routing"][service]["regions"][cluster]
                if not probe_ip(edge["ipv4"], edge["origin"].removeprefix("https://"), region, edge.get("ca_file")):
                    raise ValueError("regional HTTPS readiness failed")
            payload["revalidation"] = renewed.model_dump(mode="json")
        return sign(payload, kind="readiness", key=key("readiness"), now=now, expires=now + timedelta(minutes=3))
    if name == "promotion":
        binding(intent)
        snapshot = OptimizationInputSnapshot.model_validate(read(data["snapshot"]))
        approval = verify(read(data["approval"]), kind="promotion-approval", key=key("approver"), now=now,
                          max_age=timedelta(minutes=5))
        if (approval["plan_id"] != intent.plan_id or approval["snapshot_id"] != intent.snapshot_id
                or approval["clusters"] != sorted(data["readiness"])):
            raise ValueError("promotion approval mismatch")
        renewal_fields = renewed.model_dump(mode="json") if renewed else None
        if (approval.get("revalidation") != renewal_fields
                or renewed and approval["base_revision"] != data["approved_revision"]):
            raise ValueError("promotion approval does not bind fresh evidence")
        github = PullRequests(config["repository"], os.environ["NT548_GITHUB_APP_INSTALLATION_TOKEN"])
        if renewed:
            from base64 import b64decode

            remote = github.request(f"/contents/intents/{intent.plan_id}.json",
                                    query={"ref": approval["base_revision"]})
            if (remote["encoding"] != "base64"
                    or DeploymentIntent.model_validate_json(b64decode(remote["content"])) != intent):
                raise ValueError("the approved Git revision does not contain the immutable intent")
        docs = {}
        checks = config["clusters"]
        all_placed = {cluster for cluster, workloads in intent.workloads.items() if workloads}
        if set(approval["clusters"]) != all_placed or not all_placed <= set(checks.values()):
            raise ValueError("incomplete promotion readiness")
        for cluster, location in data["readiness"].items():
            signed = read(location)
            receipt = verify(signed, kind="readiness", key=key("readiness"), now=now, max_age=timedelta(minutes=3))
            if (receipt["plan_id"] != intent.plan_id or receipt["snapshot_id"] != intent.snapshot_id
                    or receipt["cluster_id"] != cluster or receipt["workers"] != sorted(intent.workers[cluster])
                    or receipt.get("revalidation") != renewal_fields):
                raise ValueError("promotion readiness mismatch")
            for service, workload in intent.workloads[cluster].items():
                details = PromotionEvidence(plan_id=intent.plan_id, snapshot_id=intent.snapshot_id, cluster_id=cluster,
                                            service_id=service, image_digest=workload.image_digest,
                                            approved_revision=approval["base_revision"], readiness_hash=digest(signed),
                                            checked_at=datetime.fromisoformat(signed["at"]), revalidation=renewed)
                doc = render_promotion(snapshot, intent, details, now=now, fresh=fresh)
                docs[f"promoted/{cluster}/{service}.json"] = doc.model_dump(mode="json", exclude_none=True)
        ticket = digest({"intent": intent.plan_id, "docs": docs})
        return github.submit(ticket, approval["base_revision"], docs, promotion=True)
    if name in {"argo-sync", "health", "regional-health"}:
        service, region = data["service"], data["region"]
        cluster = config["clusters"][region]
        permitted = verify(read(data["approval"]), kind="release-approval", key=key("approver"), now=now,
                           max_age=timedelta(minutes=10))
        if permitted != {"plan_id": intent.plan_id, "snapshot_id": intent.snapshot_id, "revision": data["revision"],
                         "cluster_id": cluster, "service_id": service}:
            raise ValueError("release scope mismatch")
        workload = intent.workloads[cluster][service]
        if name == "argo-sync":
            binding(intent)
            return api(config["argo_api"]).request(f"/api/v1/applications/{cluster}-{service}/sync", method="POST",
                                                   payload={"revision": data["revision"], "prune": False})
        synced(api(config["kubernetes"]["ap-southeast-1"], kube=True), cluster=cluster, service=service,
               revision=data["revision"], destination=config["argo_targets"][cluster], plan_id=intent.plan_id)
        health = kubernetes_health(api(config["kubernetes"][region], kube=True), service=service,
                                  cluster=cluster, workload=workload, plan_id=intent.plan_id)
        route = config["routing"][service]
        edge = route["regions"][cluster]
        if name == "regional-health":
            if config.get("routing_mode") != "regional-only":
                raise ValueError("regional attestation requires the approved regional-only scope")
            domain = edge["origin"].removeprefix("https://").rstrip("/")
            if not probe_ip(edge["ipv4"], domain, region, edge.get("ca_file")):
                raise ValueError("regional endpoint failed its HTTPS identity or readiness gate")
            health.update(https_origin=edge["origin"], ipv4=edge["ipv4"], tls_verified=True,
                          revision=data["revision"])
            return sign(health, kind="regional-workload-health", key=key("readiness"),
                        now=now, expires=now + timedelta(minutes=3))
        if not all(probe_ip(edge["ipv4"], domain, region, edge.get("ca_file"))
                   for domain in (edge["origin"].removeprefix("https://").rstrip("/"), route["name"])):
            raise ValueError("regional endpoint failed identity, readiness or certificate verification")
        health.update(https_origin=edge["origin"], ipv4=edge["ipv4"], global_host=route["name"].rstrip(".") + ".",
                      tls_verified=True, revision=data["revision"])
        return sign(health, kind="workload-health", key=key("readiness"), now=now, expires=now + timedelta(minutes=3))
    if name in {"route-binding", "route"}:
        if data["service"] not in intent.routing:
            raise ValueError("the approved intent does not authorize traffic routing")
        routing = {**config["routing"][data["service"]], "revision": data["revision"]}
        capacity = OptimizationInputSnapshot.model_validate(read(data["capacity_snapshot"]))
        attestations = {cluster: read(path) for cluster, path in data["attestations"].items()}
        client = session(config).client("route53")
        if name == "route-binding":
            capacity_for_release(capacity, intent, data["service"], now=now)
            desired = desired_records(intent, data["service"], routing, attestations,
                                      key=key("readiness"), now=now, capacity_verified=True)
            previous = current_records(client, routing)
            return {"plan_id": intent.plan_id, "snapshot_id": intent.snapshot_id, "service": data["service"],
                    "zone_id": routing["zone_id"], "before": digest(previous), "after": digest(desired),
                    "capacity_snapshot_id": capacity.snapshot_id, "revision": data["revision"]}
        binding(intent)
        with region_lock(config["journal"], "dns:" + routing["zone_id"] + "/" + routing["name"], intent.plan_id):
            return publish(client, routing, intent, data["service"], attestations,
                           read(data["approval"]), probe_key=key("readiness"), approval_key=key("approver"),
                           now=now, live=data.get("execute") is True, capacity_snapshot=capacity)
    raise ValueError("unknown operation")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("snapshot", "sample", "seal-measurement", "billing",
                        "observe-distribution", "argo-project", "argo-cluster", "argo-rbac", "calibration",
                        "record", "resolve-lock", "metrics", "ingress", "approval-binding",
                        "regional-request", "plan-regional", "apply-bootstrap", "apply-saved", "ready", "promotion",
                        "argo-sync", "health", "regional-health", "route-binding", "route"))
    parser.add_argument("config")
    parser.add_argument("input")
    parser.add_argument("output")
    args = parser.parse_args()
    try:
        out = Path(args.output)
        if out.exists():
            raise ValueError("refusing to overwrite an existing artifact")
        put(out, command(args.command, read(args.config), read(args.input)))
    except Exception:
        parser.exit(2, "Operation blocked or incomplete; inspect the protected receipt and current state before retrying\n")


if __name__ == "__main__":
    main()

