"""Build a deployment-only snapshot from AWS reads and authenticated measurement artifacts."""
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING
import json
from pathlib import Path

from optimization.contracts import OptimizationInputSnapshot
from optimization.domain import profile_issues

from .collectors import deployment_replicas, ec2_quota, kube_capacity, prices, prometheus, quote, amount
from .evidence import digest, utc, verify
from .telemetry import k6_profile, route_paths
from .clients import https_origin


DIRECT_PREFIX = "regional-direct-"


def regional_target(route, regions):
    """Bind regional-only observations to the configured HTTPS destination."""
    if not route["profile_id"].startswith(DIRECT_PREFIX):
        raise ValueError("regional-only profiles require distinct identifiers")
    destination, = route["weights"]
    if (route["weights"][destination] != 100 or set(route["required_clusters"]) != {destination}
            or set(route["destinations"]) != {"normal"}):
        raise ValueError("regional-only profiles must select one HTTPS origin without failover claims")
    region, = route["destinations"]["normal"]
    if regions[region]["cluster_id"] != destination:
        raise ValueError("regional endpoint and placement cluster disagree")
    return https_origin(regions[region]["https_origin"])


def retain(root, payload):
    ref = digest(payload)
    path = root / f"{ref}.json"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
    except FileExistsError:
        if digest(json.loads(path.read_text(encoding="utf-8"))) != ref:
            raise ValueError("artifact storage collision") from None
    return ref


def evidence(root, data, classification, source, at, until):
    return {"classification": classification, "source_ref": source, "collected_at": at,
            "valid_until": until, "artifact_hash": retain(root, data)}


def build(policy, inputs, *, aws, kube, prom, keys, root, now=None, deadline=None):
    start = now or datetime.now(timezone.utc)
    expires = min(start + timedelta(seconds=120), deadline) if deadline else start + timedelta(seconds=120)
    if start >= expires:
        raise ValueError("pilot snapshot window is closed")
    scopes = policy["regions"]
    if set(scopes) != {"ap-southeast-1", "ap-south-1", "ap-northeast-1"}:
        raise ValueError("all three production regions are required")
    pricing = prices(aws.client("pricing", region_name="us-east-1"), policy["rates"], start)
    clusters, inventory, quota, demand = [], {}, {}, {}
    for region, cfg in sorted(scopes.items()):
        tf = inputs["inventory"][region]
        if tf["aws_region"] != region or tf["cluster_id"] != cfg["cluster_id"]:
            raise ValueError("regional attachment differs from approved policy")
        quota[region] = ec2_quota(aws.client("ec2", region_name=region),
                                  aws.client("service-quotas", region_name=region), tf,
                                  reserved_vcpu=cfg["reserved_vcpu"])
        pool = kube_capacity(kube[region], tf, **cfg["kube_capacity"])
        inventory[region] = pool
        cap = quota[region]
        # Only approved, authenticated capacity profiles may describe a prospective worker.
        proposals = []
        if cfg["max_add"]:
            worker_zones = {node["availability_zone"] for node in tf["nodes"].values() if node["role"] == "worker"}
            if len(worker_zones) != 1:
                raise ValueError("prospective worker requires one approved availability zone")
            zone, = worker_zones
            actual = aws.client("ec2", region_name=region).describe_instance_type_offerings(
                LocationType="availability-zone", Filters=[{"Name": "location", "Values": [zone]},
                                                            {"Name": "instance-type", "Values": [tf["worker_type"]]}])
            if not any(row["InstanceType"] == tf["worker_type"] and row["Location"] == zone
                       for row in actual["InstanceTypeOfferings"]):
                raise ValueError("proposed worker type is not offered in the approved availability zone")
        for signed in inputs.get("worker_slots", {}).get(region, []):
            candidate = verify(signed, kind="worker-slot", key=keys["profiler"], now=start, max_age=timedelta(days=7))
            if (candidate["region"] != region or candidate["worker_type"] != tf["worker_type"]
                    or candidate["node"]["existing"] or not candidate["node"]["node_id"].startswith(tf["cluster_id"] + "-worker-")):
                raise ValueError("invalid prospective worker profile")
            proposals.append(candidate["node"])
        if cfg["max_add"] > len(proposals):
            raise ValueError("missing worker sizing evidence")
        hours = amount(policy["horizon_seconds"]) / 3600
        charges = {key: str(amount(rate) * hours) for key, rate in cfg["worker_usage_per_hour"].items()}
        groups = cfg["transition_charges"]
        clusters.append({"cluster_id": tf["cluster_id"], "aws_region": region, "architecture": tf["architecture"],
                         "worker_type": tf["worker_type"], "worker_selector": tf["worker_selector"],
                         "nodes": pool + proposals, "worker_vcpu": cap["worker_vcpu"],
                         "quota_vcpu": cap["quota_vcpu"], "other_vcpu": cap["other_vcpu"],
                         "reserved_vcpu": cap["reserved_vcpu"], "max_add": cfg["max_add"], "max_remove": cfg["max_remove"],
                         "worker_floor": tf["worker_floor"], "worker_cost_microusd": quote(pricing, charges),
                         "add_cost_microusd": quote(pricing, groups["add"]),
                         "remove_cost_microusd": quote(pricing, groups["remove"])})
        demand.update({region + "/" + k: v for k, v in prometheus(prom[region], cfg["queries"], start).items()})
    services = []
    for registered in policy["services"]:
        service = registered["spec"]
        cases = {}
        for case, origins in registered["demand_queries"].items():
            observed = {}
            for origin, (query_name, sample_age) in origins.items():
                if amount(demand[sample_age]["value"]) > 60:
                    raise ValueError("demand input sample is stale")
                # Round upwards to avoid underprovisioning.
                observed[origin] = int((amount(demand[query_name]["value"]) * 1000).to_integral_value(rounding=ROUND_CEILING))
            cases[case] = {"milli_rps_by_origin": observed}
        observed_replicas = {cfg["cluster_id"]: deployment_replicas(kube[region], service["service_id"])
                             for region, cfg in scopes.items()}
        services.append({**service, "demand": cases, "current_replicas": observed_replicas})
    service_map = {service["service_id"]: service for service in services}
    profiles, routes = [], []
    for signed in inputs["k6"]:
        value = verify(signed, kind="k6-profile", key=keys["profiler"], now=start, max_age=timedelta(days=7))
        identity = value["identity"]
        service = service_map[identity["service_id"]]
        provenance = evidence(root, signed, "PROFILED", "approved:k6-and-prometheus", utc(signed["at"]), utc(signed["expires"]))
        profiles.append(k6_profile(value["summary"], identity, evidence=provenance, slo_ms=service["slo_ms"],
                                   minimum_seconds=60, min_requests=200, max_error_bp=service["max_error_bp"],
                                   monitoring=value["monitoring"]))
    by_region = {region: cfg["cluster_id"] for region, cfg in scopes.items()}
    routing_mode = policy.get("routing_mode", "weighted")
    if routing_mode not in {"weighted", "regional-only"}:
        raise ValueError("unsupported deployment routing mode")
    for signed in inputs["routes"]:
        regional = routing_mode == "regional-only"
        kind = "regional-direct-samples" if regional else "route-samples"
        value = verify(signed, kind=kind, key=keys["prober"], now=start, max_age=timedelta(minutes=30))
        signed_identity = value["identity"]
        route = policy["route_candidates"][signed_identity["profile_id"]]
        service = service_map[route["service_id"]]
        if signed_identity != {k: route[k] for k in ("service_id", "image_digest", "profile_id", "weights")}:
            raise ValueError("sampled routing candidate differs from policy")
        if regional:
            if value.get("target") != regional_target(route, scopes):
                raise ValueError("measured regional URL differs from approved HTTPS origin")
        elif signed_identity["profile_id"].startswith(DIRECT_PREFIX):
            raise ValueError("direct regional probes cannot attest weighted routing")
        paths = {}
        for case, origins in service["demand"].items():
            paths[case] = {}
            for origin in origins["milli_rps_by_origin"]:
                rows = value["samples"][case][origin]
                latest = utc(signed["at"])
                if any(row["origin"] != origin or not latest - timedelta(minutes=15) <= utc(row["observed_at"]) <= latest
                       for row in rows):
                    raise ValueError("route origin attribution or sample freshness mismatch")
                expected = route["destinations"][case]
                paths[case][origin] = route_paths(rows, {region: by_region[region] for region in expected},
                                                threshold_ms=service["slo_ms"], min_samples=20,
                                                uncertainty_bp=route["uncertainty_bp"])
        profiles_data = {field: route[field] for field in ("service_id", "image_digest", "profile_id", "weights", "required_clusters")}
        observed_charges = dict(route["charges"])
        for price_name, definition in route.get("quantity_queries", {}).items():
            if amount(demand[definition["age_query"]]["value"]) > 60:
                raise ValueError("network usage evidence is stale")
            units_per_second = amount(demand[definition["rate_query"]]["value"]) * amount(definition["unit_factor"])
            observed_charges[price_name] = str(units_per_second * policy["horizon_seconds"])
        routes.append({**profiles_data, "paths": paths, "slo_threshold_ms": service["slo_ms"],
                       "usage_cost_microusd": quote(pricing, observed_charges),
                       "evidence": evidence(root, signed, "MEASURED", "approved:" + kind,
                                            utc(signed["at"]), utc(signed["expires"]))})
    created = now or datetime.now(timezone.utc)
    windows = {"inventory": ({"terraform": inputs["inventory"], "observed": inventory,
                              "proposed": inputs.get("worker_slots", {})}, "OBSERVED", 120),
               "quota": (quota, "OBSERVED", 1800), "demand": (demand, "OBSERVED", 900),
               "pricing": (pricing, "OBSERVED", 86400), "policy": (policy, "POLICY", 3600)}
    result = OptimizationInputSnapshot.seal({
        "mode": "deployment", "created_at": created, "valid_until": expires,
        "base_revision": policy["base_revision"], "horizon_seconds": policy["horizon_seconds"],
        "fixed_cost_microusd": quote(pricing, policy["fixed_charges"]),
        "baseline_cost_microusd": quote(pricing, policy["baseline_charges"]),
        "budget_microusd": policy["budget_microusd"], "clusters": clusters, "services": services,
        "workload_profiles": profiles, "routing_profiles": routes, "failed_clusters": policy["failed_clusters"],
        "sources": {name: evidence(root, data, kind, f"collector:{name}:v1", start, start + timedelta(seconds=ttl))
                    for name, (data, kind, ttl) in windows.items()},
    })
    problems = result.issues(created, deployment=True) + profile_issues(result)
    if problems:
        raise ValueError("deployment data blocked: " + ", ".join(problems))
    return result

