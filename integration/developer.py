"""Turn a declared workload into a reproducible planning snapshot."""
from typing import Annotated

from pydantic import Field, model_validator

from optimization.contracts import Contract, Digest, Key, OptimizationInputSnapshot, PlanningMode, Positive, canonical_hash
from optimization.domain import profile_issues, replica_counts, route_option


class WorkloadRequest(Contract):
    mode: PlanningMode = "traffic"
    service_id: Key
    image_digest: Digest
    cpu_mcpu: Positive
    cpu_limit_mcpu: Positive
    memory_mib: Positive
    memory_limit_mib: Positive
    expected_milli_rps: Annotated[int, Field(strict=True, gt=0, le=1_000_000_000)] | None = None
    replica_floor: Positive
    replica_ceiling: Positive
    min_regions: Positive
    slo_ms: Positive | None = None
    budget_microusd: Positive

    @model_validator(mode="after")
    def performance_requirements(self):
        if self.mode == "traffic" and (self.expected_milli_rps is None or self.slo_ms is None):
            raise ValueError("traffic mode requires RPS and latency SLO")
        if self.mode == "resources" and (self.expected_milli_rps is not None or self.slo_ms is not None):
            raise ValueError("resource mode does not accept RPS or latency SLO")
        return self


def demand_with_forecast(observed, expected):
    total = sum(observed.values())
    if total >= expected:
        return observed
    if not total:
        if len(observed) == 1:
            return dict.fromkeys(observed, expected)
        raise ValueError("demand forecast requires an observed distribution across origins")
    # Round each origin upward so the declared forecast is never under-reserved.
    return {origin: (value * expected + total - 1) // total for origin, value in observed.items()}


def workload_snapshot(base, workload, *, now, deployment=True):
    issues = base.issues(now, deployment=deployment)
    if issues:
        raise ValueError("; ".join(issues))
    change = WorkloadRequest.model_validate(workload).model_dump(mode="json", exclude={"schema_version"})
    mode = change.pop("mode")
    service = next((s for s in base.services if s.service_id == change["service_id"]), None)
    budget = change.pop("budget_microusd")
    forecast = change.pop("expected_milli_rps")
    if budget > base.budget_microusd:
        raise ValueError("budget request is outside approved catalog bounds")
    if service is None or mode != base.planning_mode:
        raise ValueError("catalog does not support the selected service or mode")
    if mode == "resources":
        if change["image_digest"] != service.image_digest:
            raise ValueError("select the immutable digest approved in the resource catalog")
        payload = base.model_dump(mode="json")
        payload["services"] = [{**service.model_dump(mode="json"), **change}]
        payload["resource_policies"] = {service.service_id: payload["resource_policies"][service.service_id]}
        payload["budget_microusd"] = budget
        return OptimizationInputSnapshot.seal(payload)
    if not any(profile.service_id == service.service_id and profile.image_digest == change["image_digest"]
               for profile in base.routing_profiles):
        raise ValueError("select an immutable digest approved in the measured catalog")
    if (change["replica_floor"] < service.replica_floor
            or change["replica_ceiling"] > service.replica_ceiling or change["min_regions"] < service.min_regions
            or change["slo_ms"] > service.slo_ms or change["cpu_limit_mcpu"] > service.cpu_limit_mcpu
            or change["memory_limit_mib"] > service.memory_limit_mib):
        raise ValueError("resource, replica, region, SLO or budget request is outside approved catalog bounds")
    payload = base.model_dump(mode="json")
    planned_demand = {case: {"milli_rps_by_origin": demand_with_forecast(data.milli_rps_by_origin, forecast)}
                      for case, data in service.demand.items()}
    # The live inventory has already reserved resources for every assigned Pod.
    # A self-service request changes only the chosen service, not its neighbours.
    payload["services"] = [{**service.model_dump(mode="json"), **change, "demand": planned_demand}]
    for key in ("workload_profiles", "routing_profiles"):
        payload[key] = [item for item in payload[key] if item["service_id"] == service.service_id]
    previous = sum(service.demand["normal"].milli_rps_by_origin.values())
    estimated = sum(planned_demand["normal"]["milli_rps_by_origin"].values())
    if estimated > previous:
        if not previous:
            raise ValueError("cannot price increased traffic without observed baseline demand")
        for route in payload["routing_profiles"]:
            route["usage_cost_microusd"] = (route["usage_cost_microusd"] * estimated + previous - 1) // previous
        demand = payload["sources"]["demand"]
        demand.update(classification="ESTIMATED", source_ref=f"developer-forecast:{base.snapshot_id}",
                      artifact_hash=canonical_hash({"upstream": demand["artifact_hash"], "demand": planned_demand}))
    payload["budget_microusd"] = budget
    snapshot = OptimizationInputSnapshot.seal(payload)
    if issues := profile_issues(snapshot):
        raise ValueError("; ".join(issues))
    return snapshot


def preview_details(snapshot, plan):
    by_service = {item.service_id: item for item in snapshot.services}
    counts = replica_counts(plan.allocations)
    regions = []
    for cluster in snapshot.clusters:
        key = cluster.cluster_id
        desired = plan.worker_counts[key]
        existing = cluster.current_count
        free = [node.free for node in cluster.nodes[:existing] if node.ready]
        planned = [node.free for node in cluster.nodes[:desired] if node.ready or not node.existing]
        replicas = {service: allocation[key] for service, allocation in counts.items() if key in allocation}
        regions.append({"region": cluster.aws_region, "cluster": key, "replicas": replicas,
                        "cpu_required_mcpu": sum(by_service[s].cpu_mcpu * n for s, n in replicas.items()),
                        "memory_required_mib": sum(by_service[s].memory_mib * n for s, n in replicas.items()),
                        "cpu_available_mcpu": sum(cpu for cpu, _, _ in free),
                        "memory_available_mib": sum(mem for _, mem, _ in free),
                        "cpu_planned_mcpu": sum(cpu for cpu, _, _ in planned),
                        "memory_planned_mib": sum(mem for _, mem, _ in planned),
                        "existing_workers_used": min(existing, desired), "additional_workers": max(0, desired - existing)})
    profiles = {(p.service_id, p.profile_id): p for p in snapshot.routing_profiles}
    latency = {}
    for service, profile in plan.routes.items():
        spec = by_service[service]
        route = route_option(snapshot, spec, profiles[service, profile])
        demand = sum(spec.demand["normal"].milli_rps_by_origin.values())
        latency[service] = round(route.latency_score / (demand * 10_000), 3) if demand else None
    return {"regions": regions, "additional_workers": sum(r["additional_workers"] for r in regions),
            "planning_mode": snapshot.planning_mode,
            "baseline_microusd": snapshot.baseline_cost_microusd, "horizon_seconds": snapshot.horizon_seconds,
            "weighted_mean_latency_ms": latency, "cost": plan.cost.model_dump(mode="json")}
