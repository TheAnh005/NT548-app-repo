"""Three strategies over the same finite regional and routing domain."""
import itertools
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from .contracts import OptimizationInputSnapshot, OptimizationPlan, SolverName
from .domain import build_plan, eligible_node, evaluate, profile_issues, route_domains
from .validator import validate


@dataclass(frozen=True)
class SolveResult:
    status: str
    plan: OptimizationPlan | None = None
    reasons: tuple[str, ...] = ()
    searched: int | None = None
    lower_bound_microusd: int | None = None


class SearchLimit(Exception):
    pass


class SearchBudget:
    def __init__(self, seconds: float, limit: int):
        self.deadline = time.monotonic() + seconds
        self.limit = limit
        self.searched = 0

    def remaining(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def tick(self) -> None:
        if self.searched >= self.limit or not self.remaining():
            raise SearchLimit
        self.searched += 1


def solve(snapshot: OptimizationInputSnapshot, solver: SolverName, *, now: datetime | None = None,
          timeout_seconds: float = 10.0, max_candidates: int = 50_000) -> SolveResult:
    now = now or datetime.now(timezone.utc)
    if solver not in ("ilp", "greedy", "exhaustive"):
        raise ValueError("unknown solver")
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0 or max_candidates <= 0:
        raise ValueError("search bounds must be finite and positive")
    issues = snapshot.issues(now, deployment=False) + profile_issues(snapshot)
    if issues:
        return SolveResult("DATA_BLOCKED", reasons=issues)

    budget = SearchBudget(timeout_seconds, max_candidates)
    domains = route_domains(snapshot)
    if any(not choices for choices in domains.values()) or any(
        not cluster.allowed_counts() for cluster in snapshot.clusters
    ):
        status = "NO_FEASIBLE_FOUND" if solver == "greedy" else "INFEASIBLE_PROVEN"
        return SolveResult(status, reasons=("no compatible route or approved worker count",))

    if solver == "ilp":
        from .milp import solve_ilp
        try:
            result = solve_ilp(snapshot, domains, budget.remaining(), now)
        except (ValueError, StopIteration):
            return SolveResult("SOLVER_ERROR", reasons=("CBC returned an invalid incumbent",))
    else:
        result = _search(snapshot, domains, budget, now, exact=solver == "exhaustive")
    if result.plan:
        checked = validate(snapshot, result.plan, now=now, deployment=False)
        if checked.status != "VALIDATED":
            return SolveResult("SOLVER_ERROR", reasons=checked.errors, searched=result.searched)
    return result


def _regional_choices(service, clusters, workers, option, budget):
    ranges = []
    for cluster in clusters:
        maximum = 0
        for index, node in enumerate(cluster.nodes[:workers[cluster.cluster_id]]):
            if eligible_node(cluster, service, index):
                cpu, memory, slots = node.free
                maximum += min(cpu // service.cpu_mcpu, memory // service.memory_mib, slots)
        minimum = option.minimum_replicas.get(cluster.cluster_id, 0)
        ranges.append(range(minimum, min(maximum, service.replica_ceiling) + 1))

    def visit(index, counts, total, active):
        budget.tick()
        if index == len(clusters):
            if total >= service.replica_floor and active >= service.min_regions:
                yield {cluster.cluster_id: count for cluster, count in zip(clusters, counts) if count}
            return
        for count in ranges[index]:
            if total + count > service.replica_ceiling:
                break
            yield from visit(index + 1, (*counts, count), total + count, active + bool(count))

    yield from visit(0, (), 0, 0)


def _replica_choices(services, clusters, workers, routes, budget, exact):
    # A heuristic only explores a few local replica configurations per route.
    def visit(index, selected):
        if index == len(services):
            yield dict(selected)
            return
        service = services[index]
        key = service.service_id
        options = _regional_choices(service, clusters, workers, routes[key], budget)
        if not exact:
            options = itertools.islice(options, 4)
        for option in options:
            selected[key] = option
            yield from visit(index + 1, selected)

    yield from visit(0, {})


def _pack(services, clusters, workers, replicas, budget, exact):
    allocation = {service.service_id: {} for service in services}
    for cluster in clusters:
        cluster_id = cluster.cluster_id
        nodes = cluster.nodes[:workers[cluster_id]]
        free = [list(node.free) for node in nodes]
        pending = [(service, replicas[service.service_id].get(cluster_id, 0)) for service in services]
        pending = [(service, count) for service, count in pending if count]
        pending.sort(key=lambda item: (-item[0].memory_mib, -item[0].cpu_mcpu, item[0].service_id))

        def assign_service(index):
            budget.tick()
            if index == len(pending):
                return True
            service, replicas_left = pending[index]
            needed = (service.cpu_mcpu, service.memory_mib, 1)
            witness = {}
            eligible = [i for i in range(len(nodes)) if eligible_node(cluster, service, i)]

            def distribute(position, remaining):
                budget.tick()
                if remaining == 0:
                    allocation[service.service_id][cluster_id] = dict(witness)
                    if assign_service(index + 1):
                        return True
                    del allocation[service.service_id][cluster_id]
                    return False
                if position == len(eligible):
                    return False
                node_index = eligible[position]
                available = free[node_index]
                maximum = min(remaining, *(value // need for value, need in zip(available, needed)))
                counts = range(maximum, -1, -1) if exact else (maximum,)
                for count in counts:
                    if count:
                        witness[nodes[node_index].node_id] = count
                    for k in range(len(needed)):
                        available[k] -= needed[k] * count
                    if distribute(position + 1, remaining - count):
                        return True
                    for k in range(len(needed)):
                        available[k] += needed[k] * count
                    if count:
                        del witness[nodes[node_index].node_id]
                return False

            return distribute(0, replicas_left)

        if not assign_service(0):
            return None
    return allocation


def _search(snapshot, domains, budget, now, *, exact):
    name = "exhaustive" if exact else "greedy"
    clusters = sorted(snapshot.clusters, key=lambda item: item.cluster_id)
    services = sorted(snapshot.services, key=lambda item: item.service_id)
    best = None
    stopped = False
    try:
        choices = [domains[service.service_id] for service in services]
        if not exact:
            choices = [
                sorted(options, key=lambda route: (route.profile.usage_cost_microusd, route.latency_score,
                                                    route.profile.profile_id))
                for options in choices
            ]
        for options in itertools.product(*choices):
            routes = {service.service_id: route for service, route in zip(services, options)}
            for counts in itertools.product(*(cluster.allowed_counts() for cluster in clusters)):
                budget.tick()
                workers = {cluster.cluster_id: count for cluster, count in zip(clusters, counts)}
                for replicas in _replica_choices(services, clusters, workers, routes, budget, exact):
                    ledger, objective = evaluate(snapshot, workers, routes, replicas)
                    if ledger.total_microusd > snapshot.budget_microusd or (best and objective >= best[0]):
                        continue
                    allocation = _pack(services, clusters, workers, replicas, budget, exact)
                    if allocation is not None:
                        best = (objective, workers, routes, allocation)
    except (SearchLimit, RecursionError):
        stopped = True

    if best is None:
        status = "NO_FEASIBLE_FOUND"
        if exact:
            status = "TIME_LIMIT_NO_INCUMBENT" if stopped else "INFEASIBLE_PROVEN"
        return SolveResult(status, searched=budget.searched)
    status = "FEASIBLE_HEURISTIC"
    if exact:
        status = "FEASIBLE_LIMIT" if stopped else "OPTIMAL"
    plan = build_plan(snapshot, name, status, now, *best[1:])
    bound = plan.objective[0] if status == "OPTIMAL" else None
    return SolveResult(status, plan, searched=budget.searched, lower_bound_microusd=bound)

