"""Preview placement or write a validated prepare-only intent to a local checkout."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import NamedTemporaryFile

from pydantic import ValidationError

from catalog import CATALOG_REL, load_catalog, merged_services
from data import DEFAULT_BUDGET
from exporter import ExportError, git_commit, plan, read_current, require_local_fixture, summary_markdown, write_all
from model import build_instance, solve
from optimization.contracts import OptimizationInputSnapshot
from optimization.gitops import prepare_intent
from optimization.solvers import solve as solve_snapshot


def _write_intent(repo: Path, relpath: Path, payload: dict) -> None:
    root = repo.resolve()
    top = subprocess.check_output(["git", "-C", str(root), "rev-parse", "--show-toplevel"], text=True).strip()
    if Path(top).resolve() != root:
        raise ValueError("config checkout path must be the Git root")
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    if head != payload["base_revision"]:
        raise ValueError("config checkout HEAD differs from the snapshot base revision")
    target = root / relpath
    if target.resolve() != target:
        raise ValueError("intent path must not traverse a symlink")
    content = json.dumps(payload, sort_keys=True, indent=2) + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=target.parent, delete=False) as temporary:
        temporary.write(content)
    try:
        try:
            os.link(temporary.name, target)
        except FileExistsError:
            if target.is_symlink() or target.read_text(encoding="utf-8") != content:
                raise ValueError("a different intent already exists at this path") from None
    finally:
        Path(temporary.name).unlink()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config-repo", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path, help="trusted sealed snapshot JSON")
    parser.add_argument("--solver", default="auto", choices=["auto", "ilp", "greedy", "exhaustive"])
    parser.add_argument("--scenario", default="normal")
    parser.add_argument("--demand-mult", type=float, default=1.0)
    parser.add_argument("--cost-mult", type=float, default=1.0)
    parser.add_argument("--slo-mult", type=float, default=1.0)
    parser.add_argument("--ap-demand", type=float, default=1.0)
    parser.add_argument("--active-ratio", type=float)
    parser.add_argument("--budget", type=float, default=DEFAULT_BUDGET)
    parser.add_argument("--offline-fixture", action="store_true", help="allow a local legacy fixture commit")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="preview without writing (default)")
    mode.add_argument("--write-intent", action="store_true", help="write a validated intent locally; never pushes")
    mode.add_argument("--commit", action="store_true", help="commit generated legacy fixtures in a local test checkout")
    args = parser.parse_args(argv)

    try:
        if args.snapshot:
            if args.commit or args.offline_fixture:
                raise ValueError("snapshot mode does not write legacy test fixtures")
            with args.snapshot.open("rb") as stream:
                payload = stream.read(2_000_001)
            if len(payload) > 2_000_000:
                raise ValueError("snapshot exceeds the input limit")
            snapshot = OptimizationInputSnapshot.model_validate_json(payload)
            if snapshot.mode == "offline" and (args.write_intent or os.environ.get("PLACEMENT_MODE", "offline") != "offline"):
                raise ValueError("offline snapshots are available only for offline preview")
            outcome = solve_snapshot(snapshot, "ilp" if args.solver == "auto" else args.solver)
            if outcome.plan is None:
                raise ValueError(f"{outcome.status}: {', '.join(outcome.reasons)}")
            if snapshot.mode == "offline":
                print(json.dumps({"mode": "offline", "plan": outcome.plan.model_dump(mode="json")}, indent=2))
                return 0
            intent = prepare_intent(snapshot, outcome.plan)
            payload = intent.model_dump(mode="json")
            if args.write_intent:
                target = Path("intents") / f"{intent.plan_id}.json"
                _write_intent(args.config_repo, target, payload)
                print(target.as_posix())
            else:
                print(json.dumps(payload, indent=2))
            return 0

        if args.write_intent or os.environ.get("PLACEMENT_MODE", "offline") != "offline":
            raise ValueError("deployment requires a trusted snapshot")
        if args.commit and not args.offline_fixture:
            raise ValueError("legacy scenario commits require --offline-fixture")
        catalog = load_catalog(args.config_repo / CATALOG_REL)
        result = solve(build_instance(
            scenario=args.scenario, demand_mult=args.demand_mult, cost_mult=args.cost_mult,
            slo_mult=args.slo_mult, budget=args.budget, active_ratio=args.active_ratio,
            region_mult={"ap-southeast": args.ap_demand}, services=merged_services(catalog),
        ), args.solver)
        if result["status"] != "ok":
            raise ValueError(result.get("reason", result["status"]))
        if args.commit:
            require_local_fixture(args.config_repo)
            write_all(result, args.config_repo)
            print("committed offline fixture" if git_commit(args.config_repo, "offline fixture placement")
                  else "nothing to commit")
        else:
            print("SIMULATED offline preview")
            print(summary_markdown(result, *read_current(args.config_repo)))
            for path in plan(result):
                print("  would write", path)
        return 0
    except ValidationError:
        print("ERROR: snapshot or GitOps contract schema validation failed", file=sys.stderr)
        return 2
    except (ValueError, OSError, ExportError, subprocess.CalledProcessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
