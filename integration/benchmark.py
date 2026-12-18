"""Compare all solvers on the same immutable snapshot without making network calls."""
import argparse
from datetime import datetime
import json
from pathlib import Path
from time import perf_counter

from optimization.contracts import OptimizationInputSnapshot
from optimization.solvers import solve, solve_for_deployment
from optimization.validator import validate


def compare(snapshot, *, now, timeout=10.0, candidates=50_000, deployment_policy=False):
    demand = (sum(sum(service.demand["normal"].milli_rps_by_origin.values()) for service in snapshot.services)
              if snapshot.planning_mode == "traffic" else 0)
    results = {}
    bounds = []
    for solver in ("ilp", "greedy", "exhaustive"):
        start = perf_counter()
        if deployment_policy:
            result = solve_for_deployment(snapshot, solver, now=now, timeout_seconds=timeout, max_candidates=candidates)
        else:
            result = solve(snapshot, solver, now=now, timeout_seconds=timeout, max_candidates=candidates)
        runtime = perf_counter() - start
        plan = result.plan
        if result.lower_bound_microusd is not None:
            bounds.append(result.lower_bound_microusd)
        verified = plan and validate(snapshot, plan, now=now, deployment=False).status == "VALIDATED"
        results[solver] = {
            "status": result.status, "elapsed_seconds": runtime, "searched": result.searched, "reasons": result.reasons,
            "feasible_witness": bool(verified), "objective": plan.objective if verified else None,
            "cost_microusd": plan.cost.total_microusd if verified else None,
            "predicted_mean_latency_ms": plan.objective[1] / (demand * 10000) if verified and demand else None,
            "worker_count_by_cluster": plan.worker_counts if verified else None,
            "additional_workers": sum(max(0, plan.worker_counts[c.cluster_id] - c.current_count)
                                      for c in snapshot.clusters) if verified else None,
            "solver_used": plan.solver if verified else None,
            "replicas": plan.allocations if verified else None,
        }
    bound = max(bounds, default=None)
    for result in results.values():
        objective = result["objective"]
        # Gap is for the first lexicographic objective only.
        result["relative_incremental_cost_gap"] = (
            (objective[0] - bound) / max(abs(bound), 1) if objective and bound is not None else None
        )
    return {"snapshot_id": snapshot.snapshot_id, "mode": snapshot.mode, "deployment_policy": deployment_policy,
            "first_objective_bound_microusd": bound,
            "results": results, "time_limit_seconds": timeout, "search_budget": candidates}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--at", required=True, help="Replay timestamp with timezone within snapshot validity")
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--max-candidates", type=int, default=50000)
    parser.add_argument("--deployment-policy", action="store_true", help="Prefer existing workers as the Portal does")
    args = parser.parse_args()
    snapshot = OptimizationInputSnapshot.model_validate_json(args.snapshot.read_bytes())
    print(json.dumps(compare(snapshot, now=datetime.fromisoformat(args.at), timeout=args.timeout,
                             candidates=args.max_candidates, deployment_policy=args.deployment_policy), indent=2))

