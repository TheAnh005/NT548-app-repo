"""Independently verify an allocation witness. No solver is run here."""
from datetime import datetime, timezone

from .contracts import OptimizationInputSnapshot, OptimizationPlan, ValidationResult
from .domain import eligible_node, evaluate, profile_issues, replica_counts, route_option


def validate(snapshot: OptimizationInputSnapshot, plan: OptimizationPlan, *,
             now: datetime | None = None, deployment: bool = True) -> ValidationResult:
    now = now or datetime.now(timezone.utc)

    def result(status, errors):
        return ValidationResult(snapshot_id=snapshot.snapshot_id, plan_id=plan.plan_id,
                                checked_at=now, status=status, errors=tuple(errors))

    data_issues = snapshot.issues(now, deployment=deployment) + profile_issues(snapshot)
    if data_issues:
        return result("DATA_BLOCKED", data_issues)

    issues = []
    if (plan.snapshot_id != snapshot.snapshot_id or plan.base_revision != snapshot.base_revision
            or plan.plan_id != plan.content_hash("plan_id")
            or not snapshot.created_at <= plan.created_at <= now):
        issues.append("plan integrity, revision or timestamp mismatch")
    clusters = {cluster.cluster_id: cluster for cluster in snapshot.clusters}
    services = {service.service_id: service for service in snapshot.services}
    expected_routes = set(services) if snapshot.planning_mode == "traffic" else set()
    if (set(plan.worker_counts) != set(clusters)
            or set(plan.allocations) != set(services) or set(plan.routes) != expected_routes):
        issues.append("plan keys differ from the snapshot")
        return result("CONSTRAINT_VIOLATION", issues)

    inventory = {}
    for cluster_id, cluster in clusters.items():
        count = plan.worker_counts[cluster_id]
        if count not in cluster.allowed_counts():
            issues.append(f"{cluster_id}: worker floor, approved scale bounds, protected node or AWS quota exceeded")
        inventory[cluster_id] = {
            node.node_id: (index, node.free) for index, node in enumerate(cluster.nodes[:count])
        }

    routes = {}
    served = replica_counts(plan.allocations)
    profiles = {(route.service_id, route.profile_id): route for route in snapshot.routing_profiles}
    usage = {}
    for service_id, service in services.items():
        if service_id in expected_routes:
            profile = profiles.get((service_id, plan.routes[service_id]))
            option = route_option(snapshot, service, profile) if profile else None
            if option is None:
                issues.append(f"{service_id}: incompatible routing or SLO evidence")
            else:
                routes[service_id] = option
                for cluster_id, minimum in option.minimum_replicas.items():
                    if served[service_id].get(cluster_id, 0) < minimum:
                        issues.append(f"{service_id}/{cluster_id}: insufficient sustainable capacity or standby replicas")

        count = sum(served[service_id].values())
        if not service.replica_floor <= count <= service.replica_ceiling:
            issues.append(f"{service_id}: replica floor or ceiling violated")
        if sum(value > 0 for value in served[service_id].values()) < service.min_regions:
            issues.append(f"{service_id}: regional replica floor violated")
        if snapshot.planning_mode == "resources" and any(
            count and not served[service_id].get(cluster_id) for cluster_id, count in service.current_replicas.items()
        ):
            issues.append(f"{service_id}: removing an active regional deployment requires reviewed GitOps removal")

        for cluster_id, nodes in plan.allocations[service_id].items():
            if not nodes or cluster_id not in clusters:
                issues.append(f"{service_id}: empty placement or unknown target {cluster_id}")
                continue
            for node_id, replica_count in nodes.items():
                node = inventory[cluster_id].get(node_id)
                if node is None or not eligible_node(clusters[cluster_id], service, node[0]):
                    issues.append(f"{service_id}/{cluster_id}/{node_id}: inactive, unready or incompatible worker")
                    continue
                prior = usage.get((cluster_id, node_id), (0, 0, 0))
                consumption = (service.cpu_mcpu, service.memory_mib, 1)
                usage[cluster_id, node_id] = tuple(
                    used + need * replica_count for used, need in zip(prior, consumption)
                )

    for (cluster_id, node_id), used in usage.items():
        if any(actual > limit for actual, limit in zip(used, inventory[cluster_id][node_id][1])):
            issues.append(f"{cluster_id}/{node_id}: per-node CPU, RAM or Pod slots exceeded")

    if len(routes) == len(expected_routes):
        ledger, objective = evaluate(snapshot, plan.worker_counts, routes, served)
        if ledger != plan.cost or objective != plan.objective:
            issues.append("cost ledger or objective does not match the plan")
        if ledger.total_microusd > snapshot.budget_microusd:
            issues.append("forecast exceeds the approved budget")
    return result("CONSTRAINT_VIOLATION" if issues else "VALIDATED", issues)

