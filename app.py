import os
import time
from hmac import compare_digest
from pathlib import Path
from threading import Lock

from flask import Flask, Response, jsonify, render_template, request

import metrics
from data import DEFAULT_BUDGET, LATENCY, REGIONS, SERVICES, SITES, list_scenarios
from catalog import CATALOG_REL, load_catalog
from exporter import ExportError, plan
from model import build_instance, solve
from portal import CatalogCache, PortalError, preview_in_repo, scrub, with_clone
from sensitivity import DEFAULT_SWEEPS, sweep
from optimization.contracts import OptimizationInputSnapshot
from optimization.gitops import prepare_intent
from optimization.solvers import solve as solve_snapshot


def _params():
    g = request.args
    p = dict(scenario=g.get("scenario", "normal"), demand_mult=float(g.get("demand_mult", 1)),
             cost_mult=float(g.get("cost_mult", 1)), slo_mult=float(g.get("slo_mult", 1)),
             budget=float(g.get("budget", DEFAULT_BUDGET)))
    if g.get("active_ratio"):
        p["active_ratio"] = float(g["active_ratio"])
    return p


PORTAL_REPO = os.environ.get("PORTAL_REPO", "")        # "owner/name" of the config-repo
PORTAL_TOKEN = os.environ.get("GITHUB_TOKEN", "")      # fine-grained PAT: contents + pull requests (read/write)
_cache = CatalogCache(lambda: with_clone(PORTAL_REPO, PORTAL_TOKEN, lambda p: load_catalog(p / CATALOG_REL))) if PORTAL_REPO else None


def _instance(p):
    """ap_demand scales only ap-southeast demand (same meaning as in the sweeps)."""
    p = dict(p)
    if _cache:
        p["services"] = _cache.services()          # built-in services + those onboarded through the portal
    ap = float(request.args.get("ap_demand", 1))
    if ap != 1:
        p["region_mult"] = {"ap-southeast": ap}
    return build_instance(**p)


def _solve_recorded():
    inst = _instance(_params())
    t0 = time.perf_counter()
    res = solve(inst, request.args.get("solver", "auto"))
    metrics.record(res, inst["budget"], time.perf_counter() - t0, inst)
    return res


def create_app():
    app = Flask(__name__)
    from integration.portal import register
    register(app)
    preview_lock = Lock()

    @app.before_request
    def isolate_legacy_scenarios():
        if os.environ.get("PLACEMENT_MODE", "offline") != "offline" and request.endpoint in {
            "index", "portal_page", "portal_preview", "api_scenarios", "api_solve", "api_plan", "api_sensitivity",
        }:
            return jsonify({"status": "DATA_BLOCKED", "reason": "use the snapshot planning endpoint"}), 409

    @app.post("/api/v1/placement/preview")
    def snapshot_preview():
        path = os.environ.get("PLACEMENT_SNAPSHOT_FILE")
        token = os.environ.get("PLACEMENT_PREVIEW_TOKEN")
        if not path or not token:
            return jsonify({"status": "DATA_BLOCKED", "reason": "trusted snapshot preview is not configured"}), 503
        authorization = request.headers.get("Authorization", "").encode("utf-8")
        if not compare_digest(authorization, f"Bearer {token}".encode("utf-8")):
            return jsonify({"status": "UNAUTHORIZED"}), 401
        solver = request.args.get("solver", "ilp")
        if solver not in ("ilp", "greedy", "exhaustive"):
            return jsonify({"status": "INVALID_SOLVER"}), 400
        if not preview_lock.acquire(blocking=False):
            return jsonify({"status": "BUSY"}), 429
        try:
            with Path(path).open("rb") as stream:
                payload = stream.read(2_000_001)
            if len(payload) > 2_000_000:
                raise ValueError("snapshot exceeds the input limit")
            snapshot = OptimizationInputSnapshot.model_validate_json(payload)
            if snapshot.mode != "deployment":
                raise ValueError("deployment evidence is required")
            outcome = solve_snapshot(snapshot, solver)
            if outcome.plan is None:
                return jsonify({"status": outcome.status, "reasons": outcome.reasons}), 422
            intent = prepare_intent(snapshot, outcome.plan)
            return jsonify({"status": outcome.status, "intent": intent.model_dump(mode="json")})
        except (OSError, ValueError):
            return jsonify({"status": "DATA_BLOCKED", "reason": "snapshot or intent is invalid or unavailable"}), 422
        finally:
            preview_lock.release()

    @app.errorhandler(FileNotFoundError)
    def missing_file(e):
        if "scenarios" in str(getattr(e, "filename", "")):
            reason = f"unknown scenario; choose one of {list(list_scenarios())}"
        else:
            reason = f"file not found: {getattr(e, 'filename', None) or e}"
        return jsonify({"status": "error", "reason": reason, "errors": [reason]}), 400

    @app.get("/")
    def index():
        return render_template("index.html", regions=REGIONS, services=SERVICES, sites=SITES, latency=LATENCY,
                               budget=DEFAULT_BUDGET, sweeps=list(DEFAULT_SWEEPS), scenarios=list_scenarios())

    @app.get("/portal")
    def portal_page():
        return render_template("portal.html", scenarios=list(list_scenarios()),
                               can_submit=False, repo=PORTAL_REPO)

    def _portal_request():
        body = request.get_json(silent=True) or {}
        scenario = body.pop("scenario", "normal")
        solver = body.pop("solver", "auto") 
        return body, scenario, solver

    def _portal_unexpected(e):
        """Never a bare HTML 500: the page must be able to show what went wrong. Details go to the pod log."""
        app.logger.warning("offline preview failed: %s", type(e).__name__)
        msg = scrub(f"{type(e).__name__}: {e}", PORTAL_TOKEN)[:250]
        return jsonify({"ok": False, "errors": [f"unexpected error ({msg}). See: kubectl logs deploy/placement-optimiser-eu-west -n placement-optimiser"]}), 500

    @app.post("/api/portal/preview")
    def portal_preview():
        spec, scenario, solver = _portal_request() 
        try:
            if scenario not in list_scenarios():
                raise PortalError(f"unknown scenario '{scenario}'; choose one of {list(list_scenarios())}")
            if PORTAL_REPO:
                out = with_clone(PORTAL_REPO, PORTAL_TOKEN,
                                 lambda p: preview_in_repo(spec, scenario, load_catalog(p / CATALOG_REL), solver=solver, repo_dir=p))
            else:
                out = preview_in_repo(spec, scenario, {}, solver=solver)   # no repo configured: an empty platform
            return jsonify({"ok": True, "preview": out})
        except PortalError as e:
            return jsonify({"ok": False, "errors": e.messages}), 400
        except Exception as e:                                    # noqa: BLE001
            return _portal_unexpected(e)

    @app.post("/api/portal/submit")
    def portal_submit():
        return jsonify({"ok": False, "errors": ["Scenario preview is offline. Use a validated snapshot intent."]}), 503

    @app.get("/api/scenarios")
    def api_scenarios():
        return jsonify(list_scenarios())

    @app.get("/api/solve")
    def api_solve():
        return jsonify(_solve_recorded())

    @app.get("/api/plan")
    def api_plan():
        """Dry run of the GitOps export: the files (pods AND nodes) a pull request would contain."""
        res = _solve_recorded()
        try:
            return jsonify({"result": res, "files": plan(res)})
        except ExportError as e:
            return jsonify({"result": res, "error": str(e)}), 422

    @app.get("/api/sensitivity")
    def api_sensitivity():
        param = request.args.get("param", "demand_mult")
        base = _params()
        base.pop(param, None)
        return jsonify(sweep(param, solver=request.args.get("solver", "auto"), **base))

    seen = {"services": None}            # service names of the last baseline plan computed for /metrics

    @app.get("/metrics")
    def prom_metrics():
        if os.environ.get("PLACEMENT_MODE", "offline") != "offline":
            from integration.metrics import render
            return Response("placement_snapshot_mode 1\n" + render(os.environ.get("NT548_METRICS_ARTIFACT")),
                            mimetype="text/plain; version=0.0.4")
        # Use the SAME instance as the API (built-in + catalog services). The baseline plan is recomputed when the first
        # scrape arrives or when the catalog gained/lost a service, so a newly onboarded service shows up in Grafana.
        inst = _instance(_params())
        names = tuple(sorted(inst["services"]))
        if names != seen["services"]:
            seen["services"] = names                     # also when infeasible: do not re-solve on every scrape
            t0 = time.perf_counter()
            metrics.record(solve(inst, "auto"), inst["budget"], time.perf_counter() - t0, inst)
        return Response(metrics.render(), mimetype="text/plain; version=0.0.4")

    @app.get("/healthz")
    def health():
        return "ok"

    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=True)
