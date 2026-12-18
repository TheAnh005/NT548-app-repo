"""Shared finite worker, replica and routing domains and objective."""
from dataclasses import dataclass
from datetime import datetime

from .contracts import (
    BASIS_POINTS, CostLedger, OptimizationInputSnapshot, OptimizationPlan,
    RegionalClusterInventory, RoutingProfile, ServiceSpec, SolverName, Status,
)


@dataclass(frozen=True)
class RouteOption:
    profile: RoutingProfile | None
    minimum_replicas: dict[str, int]
    latency_score: int

    @property
    def route_id(self):
        return self.profile.profile_id if self.profile else None


def eligible_node(cluster: RegionalClusterInventory, service: ServiceSpec, index: int) -> bool:
    node = cluster.nodes[index]
    return (cluster.cluster_id in service.allowed_clusters
            and cluster.architecture == service.architecture
            and (not node.existing or node.ready)
            and all(need <= free for need, free in zip(
                (service.cpu_mcpu, service.memory_mib, 1), node.free,
            )))


def matching_capacity(snapshot: OptimizationInputSnapshot, service: ServiceSpec,
                      cluster: RegionalClusterInventory) -> int:
    for profile in snapshot.workload_profiles:
        if (
            profile.service_id == service.service_id and profile.cluster_id == cluster.cluster_id
            and profile.image_digest == service.image_digest and profile.architecture == service.architecture
            and profile.worker_type == cluster.worker_type
            and (profile.cpu_mcpu, profile.memory_mib, profile.cpu_limit_mcpu, profile.memory_limit_mib)
            == (service.cpu_mcpu, service.memory_mib, service.cpu_limit_mcpu, service.memory_limit_mib)
            and cluster.architecture == service.architecture
        ):
            return profile.sustainable_milli_rps
    return 0


def profile_issues(snapshot: OptimizationInputSnapshot) -> tuple[str, ...]:
    if snapshot.planning_mode == "resources":
        return ()
    clusters = {cluster.cluster_id: cluster for cluster in snapshot.clusters}
    reasons = []
    for service in snapshot.services:
        if not any(route.service_id == service.service_id and route.image_digest == service.image_digest
                   and route.slo_threshold_ms == service.slo_ms for route in snapshot.routing_profiles):
            reasons.append(f"{service.service_id}: missing routing evidence for digest and SLO")
        for cluster_id in service.allowed_clusters:
            if not matching_capacity(snapshot, service, clusters[cluster_id]):
                reasons.append(f"{service.service_id}/{cluster_id}: missing compatible sustainable workload profile")
    return tuple(reasons)


def route_option(snapshot: OptimizationInputSnapshot, service: ServiceSpec,
                 route: RoutingProfile) -> RouteOption | None:
    allowed = set(service.allowed_clusters)
    weighted = {cluster for cluster, weight in route.weights.items() if weight}
    required = set(route.required_clusters) | weighted
    if (route.service_id != service.service_id or route.image_digest != service.image_digest
            or route.slo_threshold_ms != service.slo_ms or not set(route.weights) <= allowed
            or not required <= allowed or set(route.paths) != set(service.demand)):
        return None

    minimum = dict.fromkeys(required, 1)
    latency_score = 0
    by_id = {cluster.cluster_id: cluster for cluster in snapshot.clusters}
    for case_id, demand_case in service.demand.items():
        paths = route.paths[case_id]
        total_demand = sum(demand_case.milli_rps_by_origin.values())
        possible = allowed - set(snapshot.failed_clusters[case_id])
        if case_id == "normal":
            possible &= weighted
        else:
            # Survivors can include explicit pre-provisioned standby locations.
            possible &= required
        if set(paths) != set(demand_case.milli_rps_by_origin):
            return None

        upper_load = dict.fromkeys(possible, 0)
        tail_score = error_score = 0
        for origin, demand in demand_case.milli_rps_by_origin.items():
            destinations = paths[origin]
            if not set(destinations) <= possible or sum(path.share_bp for path in destinations.values()) != BASIS_POINTS:
                return None
            for cluster_id, path in destinations.items():
                conservative = demand * path.upper_share_bp
                upper_load[cluster_id] += conservative
                tail_score += conservative * path.tail_bp
                error_score += conservative * path.error_bp
                if case_id == "normal":
                    latency_score += demand * path.share_bp * path.mean_latency_ms
        if (tail_score > total_demand * BASIS_POINTS * service.max_tail_bp
                or error_score > total_demand * BASIS_POINTS * service.max_error_bp):
            return None
        for cluster_id, load in upper_load.items():
            if load:
                capacity = matching_capacity(snapshot, service, by_id[cluster_id]) * BASIS_POINTS
                if capacity == 0:
                    return None
                required_count = (load + capacity - 1) // capacity
                minimum[cluster_id] = max(minimum.get(cluster_id, 0), required_count)
    if sum(minimum.values()) > service.replica_ceiling:
        return None
    return RouteOption(route, dict(sorted(minimum.items())), latency_score)


def route_domains(snapshot: OptimizationInputSnapshot) -> dict[str, tuple[RouteOption, ...]]:
    if snapshot.planning_mode == "resources":
        return {service.service_id: (RouteOption(
            None, {cluster_id: 1 for cluster_id, count in service.current_replicas.items() if count}, 0,
        ),) for service in snapshot.services}
    return {
        service.service_id: tuple(
            option for profile in sorted(snapshot.routing_profiles, key=lambda item: item.profile_id)
            if (option := route_option(snapshot, service, profile)) is not None
        )
        for service in sorted(snapshot.services, key=lambda item: item.service_id)
    }


def replica_counts(allocations: dict[str, dict[str, dict[str, int]]]) -> dict[str, dict[str, int]]:
    return {
        service_id: {cluster_id: sum(nodes.values()) for cluster_id, nodes in clusters.items()}
        for service_id, clusters in allocations.items()
    }


def evaluate(snapshot: OptimizationInputSnapshot, workers: dict[str, int],
             routes: dict[str, RouteOption], replicas: dict[str, dict[str, int]]) -> tuple[CostLedger, tuple[int, int, int]]:
    retained = added = transition = worker_changes = 0
    for cluster in snapshot.clusters:
        desired = workers[cluster.cluster_id]
        current = cluster.current_count
        retained += min(current, desired) * cluster.worker_cost_microusd
        added += max(0, desired - current) * cluster.worker_cost_microusd
        transition += max(0, desired - current) * cluster.add_cost_microusd
        transition += max(0, current - desired) * cluster.remove_cost_microusd
        worker_changes += abs(desired - current)
    usage = sum(route.profile.usage_cost_microusd for route in routes.values() if route.profile)
    total = snapshot.fixed_cost_microusd + retained + added + transition + usage
    ledger = CostLedger(
        fixed_microusd=snapshot.fixed_cost_microusd, retained_workers_microusd=retained,
        added_workers_microusd=added, transition_microusd=transition, usage_microusd=usage,
        total_microusd=total, incremental_microusd=total - snapshot.baseline_cost_microusd,
    )
    replica_changes = sum(
        abs(replicas[service.service_id].get(cluster.cluster_id, 0)
            - service.current_replicas.get(cluster.cluster_id, 0))
        for service in snapshot.services for cluster in snapshot.clusters
    )
    return ledger, (
        ledger.incremental_microusd, sum(route.latency_score for route in routes.values()),
        worker_changes + replica_changes,
    )


def build_plan(snapshot: OptimizationInputSnapshot, solver: SolverName, status: Status,
               now: datetime, workers: dict[str, int], routes: dict[str, RouteOption],
               allocations: dict[str, dict[str, dict[str, int]]]) -> OptimizationPlan:
    cost, objective = evaluate(snapshot, workers, routes, replica_counts(allocations))
    return OptimizationPlan.seal(dict(
        snapshot_id=snapshot.snapshot_id, base_revision=snapshot.base_revision, created_at=now,
        solver=solver, status=status, worker_counts=workers, allocations=allocations,
        routes={service_id: option.route_id for service_id, option in routes.items() if option.profile},
        cost=cost, objective=objective,
    ))

