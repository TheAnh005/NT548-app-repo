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
          timeout_seconds: float = 10.0, max_candidates: int = 50_000,
          additional_limit: int | None = None) -> SolveResult:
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
    counts = {cluster.cluster_id: tuple(count for count in cluster.allowed_counts()
              if additional_limit is None or cluster.current_count <= count <= cluster.current_count + additional_limit)
              for cluster in snapshot.clusters}
    if any(not choices for choices in domains.values()) or any(not choices for choices in counts.values()):
        status = "NO_FEASIBLE_FOUND" if solver == "greedy" else "INFEASIBLE_PROVEN"
        return SolveResult(status, reasons=("no compatible route or approved worker count",))

    if solver == "ilp":
        from .milp import solve_ilp
        try:
            result = solve_ilp(snapshot, domains, budget.remaining(), now, counts, additional_limit)
        except (ValueError, StopIteration):
            return SolveResult("SOLVER_ERROR", reasons=("CBC returned an invalid incumbent",))
    else:
        result = _search(snapshot, domains, budget, now, counts, additional_limit, exact=solver == "exhaustive")
    if result.plan:
        checked = validate(snapshot, result.plan, now=now, deployment=False)
        if checked.status != "VALIDATED":
            return SolveResult("SOLVER_ERROR", reasons=checked.errors, searched=result.searched)
    return result


def solve_for_deployment(snapshot, solver, *, now=None, timeout_seconds=10.0, max_candidates=50_000):
    """Find the first feasible worker budget without treating a heuristic miss as proof."""
    deadline = time.monotonic() + timeout_seconds
    max_add = sum(cluster.max_add for cluster in snapshot.clusters)
    for limit in range(max_add + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        result = solve(snapshot, solver, now=now, timeout_seconds=remaining, additional_limit=limit,
                       max_candidates=max_candidates)
        if result.status == "DATA_BLOCKED" or result.plan:
            return result
        if result.status != "INFEASIBLE_PROVEN" and solver != "ilp":
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            proof = solve(snapshot, "ilp", now=now, timeout_seconds=remaining, additional_limit=limit)
            if proof.plan:
                return SolveResult(proof.status, proof.plan,
                                   (f"{solver} did not find a placement; ILP supplied the validated witness",),
                                   proof.searched, proof.lower_bound_microusd)
            result = proof
        if result.status != "INFEASIBLE_PROVEN":
            return SolveResult("UNDETERMINED", reasons=result.reasons or (
                f"feasibility with at most {limit} additional workers was not proven",))
    else:
        return SolveResult("INFEASIBLE_PROVEN", reasons=infeasibility_reasons(snapshot))
    return SolveResult("UNDETERMINED", reasons=("worker feasibility search timed out",))


def infeasibility_reasons(snapshot):
    domains = route_domains(snapshot)
    reasons = [f"{service}: no measured route meets demand, SLO and replica ceiling"
               for service, choices in domains.items() if not choices]
    clusters = {cluster.cluster_id: cluster for cluster in snapshot.clusters}
    counts = {key: tuple(c for c in cluster.allowed_counts() if c >= cluster.current_count)
              for key, cluster in clusters.items()}
    reasons.extend(f"{key}: quota does not allow the current worker floor" for key, choices in counts.items() if not choices)
    if not reasons:
        # This is a lower bound, so it only attributes failure to budget when proven.
        floor = snapshot.fixed_cost_microusd + sum(c.current_count * c.worker_cost_microusd for c in clusters.values())
        floor += sum(min(option.profile.usage_cost_microusd if option.profile else 0 for option in choices)
                     for choices in domains.values())
        if floor > snapshot.budget_microusd:
            reasons.append("budget is below the cost floor for existing workers and the least expensive measured routes")
        for service in snapshot.services:
            fit = {key: sum(min(cpu // service.cpu_mcpu, ram // service.memory_mib, slots)
                           for idx, node in enumerate(cluster.nodes[:max(counts[key])])
                           if eligible_node(cluster, service, idx) for cpu, ram, slots in (node.free,))
                   for key, cluster in clusters.items()}
            if (sum(fit.values()) < service.replica_floor or sum(x > 0 for x in fit.values()) < service.min_regions
                    or not any(all(fit[key] >= need for key, need in option.minimum_replicas.items())
                               for option in domains[service.service_id])):
                reasons.append(f"{service.service_id}: available CPU, RAM or Pod slots cannot fit the required replicas")
    return tuple(reasons) or ("no placement meets the combined capacity, allocation and budget constraints within the approved worker limit",)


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


def _search(snapshot, domains, budget, now, allowed_counts, additional_limit, *, exact):
    name = "exhaustive" if exact else "greedy"
    clusters = sorted(snapshot.clusters, key=lambda item: item.cluster_id)
    services = sorted(snapshot.services, key=lambda item: item.service_id)
    best = None
    stopped = False
    try:
        choices = [domains[service.service_id] for service in services]
        if not exact:
            choices = [
                sorted(options, key=lambda route: (route.profile.usage_cost_microusd if route.profile else 0,
                                                   route.latency_score, route.route_id or ""))
                for options in choices
            ]
        for options in itertools.product(*choices):
            routes = {service.service_id: route for service, route in zip(services, options)}
            for counts in itertools.product(*(allowed_counts[cluster.cluster_id] for cluster in clusters)):
                budget.tick()
                if additional_limit is not None and sum(count - cluster.current_count for cluster, count in
                                                        zip(clusters, counts)) > additional_limit:
                    continue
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

