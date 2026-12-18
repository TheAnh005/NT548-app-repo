"""PuLP/CBC encoding of the shared discrete placement problem."""
import time

from .domain import build_plan, eligible_node
from .solvers import SolveResult


def solve_ilp(snapshot, domains, timeout_seconds, now, allowed_counts, additional_limit):
    import pulp

    if timeout_seconds <= 0:
        return SolveResult("TIME_LIMIT_NO_INCUMBENT")
    deadline = time.monotonic() + timeout_seconds
    problem = pulp.LpProblem("regional_placement", pulp.LpMinimize)
    clusters = sorted(snapshot.clusters, key=lambda item: item.cluster_id)
    services = sorted(snapshot.services, key=lambda item: item.service_id)
    active = {}
    allocated = {}
    totals = {}
    route_vars = {}
    cost_terms = [snapshot.fixed_cost_microusd]
    latency_terms = []
    mutation_terms = []
    additions = []

    for cluster in clusters:
        cluster_id = cluster.cluster_id
        current = cluster.current_count
        counts = allowed_counts[cluster_id]
        low, high = counts[0], counts[-1]
        slots = []
        for index, node in enumerate(cluster.nodes[:high]):
            enabled = pulp.LpVariable(f"a_{cluster_id}_{index}", cat="Binary")
            if slots:
                problem += enabled <= slots[-1]
            slots.append(enabled)
            active[cluster_id, node.node_id] = enabled
            if index < current:
                cost_terms.append(cluster.remove_cost_microusd * (1 - enabled))
                cost_terms.append(cluster.worker_cost_microusd * enabled)
                mutation_terms.append(1 - enabled)
            else:
                additions.append(enabled)
                cost_terms.append((cluster.worker_cost_microusd + cluster.add_cost_microusd) * enabled)
                mutation_terms.append(enabled)
        problem += pulp.lpSum(slots) >= low

    if additional_limit is not None:
        problem += pulp.lpSum(additions) <= additional_limit

    for si, service in enumerate(services):
        service_id = service.service_id
        options = []
        for option in domains[service_id]:
            route_id = option.route_id
            selected = pulp.LpVariable(f"route_{si}_{len(options)}", cat="Binary")
            options.append((option, selected))
            route_vars[service_id, route_id] = selected
            if option.profile:
                cost_terms.append(option.profile.usage_cost_microusd * selected)
            latency_terms.append(option.latency_score * selected)
        problem += pulp.lpSum(selected for _, selected in options) == 1
        placed = []
        for ci, cluster in enumerate(clusters):
            cluster_id = cluster.cluster_id
            variables = []
            for index, node in enumerate(cluster.nodes):
                key = (cluster_id, node.node_id)
                if key not in active or not eligible_node(cluster, service, index):
                    continue
                var = pulp.LpVariable(f"q_{si}_{ci}_{index}", 0, service.replica_ceiling, "Integer")
                allocated[service_id, cluster_id, node.node_id] = var
                variables.append(var)
            replicas = pulp.lpSum(variables)
            totals[service_id, cluster_id] = replicas
            present = pulp.LpVariable(f"y_{si}_{ci}", cat="Binary")
            problem += replicas >= present
            problem += replicas <= service.replica_ceiling * present
            problem += replicas >= pulp.lpSum(
                option.minimum_replicas.get(cluster_id, 0) * selected for option, selected in options
            )
            placed.append(present)
            delta = pulp.LpVariable(f"delta_{si}_{ci}", lowBound=0, cat="Integer")
            previous = service.current_replicas.get(cluster_id, 0)
            problem += delta >= replicas - previous
            problem += delta >= previous - replicas
            mutation_terms.append(delta)
        total = pulp.lpSum(totals[service_id, cluster.cluster_id] for cluster in clusters)
        problem += total >= service.replica_floor
        problem += total <= service.replica_ceiling
        problem += pulp.lpSum(placed) >= service.min_regions

    for cluster in clusters:
        for node in cluster.nodes:
            key = (cluster.cluster_id, node.node_id)
            if key not in active:
                continue
            variables = [(service, var) for service in services
                         if (var := allocated.get((service.service_id, *key))) is not None]
            for dimension, free in enumerate(node.free):
                problem += pulp.lpSum(
                    (service.cpu_mcpu, service.memory_mib, 1)[dimension] * var for service, var in variables
                ) <= free * active[key]

    cost = pulp.lpSum(cost_terms)
    problem += cost <= snapshot.budget_microusd
    stages = (cost, pulp.lpSum(latency_terms), pulp.lpSum(mutation_terms))
    best = None
    lower_bound = None
    for index, expression in enumerate(stages):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        problem.setObjective(expression)
        try:
            # Leave CBC in serial mode. Passing threads=1 enables its parallel worker path.
            problem.solve(pulp.PULP_CBC_CMD(msg=False, timeLimit=remaining,
                                            options=["randomSeed 1", "randomCbcSeed 1"]))
        except pulp.PulpSolverError:
            return SolveResult("SOLVER_ERROR", reasons=("CBC binary or execution unavailable",))
        if problem.status == pulp.LpStatusInfeasible and best is None:
            return SolveResult("INFEASIBLE_PROVEN")
        if problem.sol_status not in (pulp.LpSolutionOptimal, pulp.LpSolutionIntegerFeasible):
            break
        certificate = problem.sol_status == pulp.LpSolutionOptimal and problem.status == pulp.LpStatusOptimal
        complete = certificate and index == len(stages) - 1
        value = pulp.value(expression)
        # PuLP may represent a constant objective through a dummy variable.
        if value is None and not any(expression.values()):
            value = expression.constant
        if value is None:
            return SolveResult("SOLVER_ERROR", reasons=("CBC objective missing",))

        workers = {
            cluster.cluster_id: sum(_integer(var) for (cid, _), var in active.items() if cid == cluster.cluster_id)
            for cluster in clusters
        }
        routes = {
            service.service_id: next(option for option in domains[service.service_id]
                                     if _integer(route_vars[service.service_id, option.route_id]) == 1)
            for service in services
        }
        placement = {service.service_id: {} for service in services}
        for (service_id, cluster_id, node_id), var in allocated.items():
            if count := _integer(var):
                placement[service_id].setdefault(cluster_id, {})[node_id] = count
        status = "OPTIMAL" if complete else "FEASIBLE_LIMIT"
        best = build_plan(snapshot, "ilp", status, now, workers, routes, placement)
        if index == 0 and certificate:
            lower_bound = best.objective[0]
        if not certificate or complete:
            break
        problem += expression == round(value)

    if best is None:
        return SolveResult("TIME_LIMIT_NO_INCUMBENT")
    return SolveResult(best.status, best, lower_bound_microusd=lower_bound)


def _integer(variable):
    value = variable.value()
    if value is None or abs(value - round(value)) > 1e-5:
        raise ValueError("CBC returned a non-integral solution")
    return round(value)

