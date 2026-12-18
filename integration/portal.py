"""Authorized developer request, durable idempotency and intent PR status."""
from datetime import datetime, timezone
from contextlib import closing
from hashlib import sha256
from hmac import compare_digest
import json
import os
from pathlib import Path
import re
import sqlite3
from time import perf_counter

from flask import Blueprint, jsonify, render_template, request

from optimization.contracts import OptimizationInputSnapshot
from optimization.gitops import prepare_intent
from optimization.solvers import solve
from .evidence import digest
from .control import status
from .github import PullRequests


def authorized(token, identities):
    if len(token) < 32:
        return None
    hashed = sha256(token.encode()).hexdigest()
    return next((item for item in identities if compare_digest(hashed, item["token_sha256"])), None)


def store(path):
    con = sqlite3.connect(path, timeout=5, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE IF NOT EXISTS requests (actor TEXT, id TEXT, payload TEXT NOT NULL, status TEXT NOT NULL, "
                "ticket TEXT, detail TEXT, intent TEXT, PRIMARY KEY (actor,id))")
    return con


def register(app):
    routes = Blueprint("regional_requests", __name__)

    def identify():
        source = os.environ.get("NT548_PORTAL_POLICY")
        if not source:
            return None, None
        settings = json.loads(Path(source).read_text(encoding="utf-8"))
        header = request.headers.get("Authorization", "")
        return settings, authorized(header.removeprefix("Bearer ") if header.startswith("Bearer ") else "",
                                    settings["identities"])

    @routes.get("/regional-portal")
    def regional_page():
        return render_template("regional_portal.html"), 200, {"Cache-Control": "no-store"}

    @routes.get("/api/v1/regional-services")
    def regional_services():
        try:
            settings, actor = identify()
            if not actor:
                return jsonify(status="UNAUTHORIZED"), 401
            snapshot = OptimizationInputSnapshot.model_validate_json(Path(settings["snapshot"]).read_bytes())
            issues = snapshot.issues(datetime.now(timezone.utc), deployment=True)
            if issues:
                return jsonify(status="DATA_BLOCKED", reasons=issues), 422
            services = {service.service_id for service in snapshot.services}
            if not services <= set(actor["services"]):
                return jsonify(status="FORBIDDEN_SCOPE"), 403
            return jsonify(snapshot_id=snapshot.snapshot_id, budget_usd=snapshot.budget_microusd / 1e6,
                           services=[service.model_dump(mode="json") for service in snapshot.services])
        except (OSError, TypeError, ValueError, KeyError):
            return jsonify(status="BLOCKED_OR_RETRY"), 503

    @routes.route("/api/v1/requests/<request_id>", methods=["PUT", "GET"])
    def regional_request(request_id):
        try:
            settings, actor = identify()
            if not settings:
                return jsonify(status="UNCONFIGURED"), 503
            if not actor:
                return jsonify(status="UNAUTHORIZED"), 401
            if not re.fullmatch(r"[a-z0-9-]{8,64}", request_id):
                return jsonify(status="INVALID_ID"), 400
            with closing(store(settings["status_db"])) as db:
                identity = (actor["id"], request_id)
                row = db.execute("SELECT * FROM requests WHERE actor=? AND id=?", identity).fetchone()
                if request.method == "GET":
                    if not row:
                        return jsonify(status="NOT_FOUND"), 404
                    return jsonify(status=row["status"], plan_id=row["ticket"], detail=row["detail"],
                                   regional_stages=status(settings["status_db"], ticket=row["ticket"]))
                if not request.is_json or request.content_length is None or request.content_length > 4096:
                    return jsonify(status="INVALID_REQUEST"), 400
                body = request.get_json(silent=True)
                if (not isinstance(body, dict) or set(body) != {"services", "solver"}
                        or not isinstance(body["services"], list) or not body["services"]
                        or any(not isinstance(name, str) for name in body["services"])
                        or body["solver"] not in ("ilp", "greedy", "exhaustive")):
                    return jsonify(status="INVALID_REQUEST"), 400
                fingerprint = digest(body)
                if row and row["payload"] != fingerprint:
                    return jsonify(status="IDEMPOTENCY_CONFLICT"), 409
                elapsed_ms = None
                if row and row["status"] == "PR_OPEN":
                    return jsonify(status=row["status"], plan_id=row["ticket"], detail=row["detail"])
                if row and row["intent"]:
                    from optimization.contracts import DeploymentIntent
                    intent = DeploymentIntent.model_validate_json(row["intent"])
                    if datetime.now(timezone.utc) >= intent.valid_until:
                        return jsonify(status="EXPIRED"), 409
                else:
                    snapshot = OptimizationInputSnapshot.model_validate_json(Path(settings["snapshot"]).read_bytes())
                    all_services = {service.service_id for service in snapshot.services}
                    if set(body["services"]) != all_services or not all_services <= set(actor["services"]):
                        return jsonify(status="FORBIDDEN_SCOPE"), 403
                    start = perf_counter()
                    outcome = solve(snapshot, body["solver"])
                    elapsed_ms = round((perf_counter() - start) * 1000, 3)
                    if outcome.plan is None:
                        return jsonify(status=outcome.status), 422
                    intent = prepare_intent(snapshot, outcome.plan)
                    written = db.execute(
                        "INSERT OR IGNORE INTO requests VALUES (?,?,?,?,?,NULL,?)",
                        (*identity, fingerprint, "INTENT_READY", intent.plan_id, intent.model_dump_json()),
                    )
                    if not written.rowcount:
                        return jsonify(status="RETRY"), 409
                summary = {"snapshot_id": intent.snapshot_id, "cost": intent.plan.cost.model_dump(mode="json"),
                           "objective": intent.plan.objective, "placements": intent.plan.allocations,
                           "workers": intent.workers, "validator": intent.validation.status, "solve_ms": elapsed_ms}
                bot = os.environ.get("NT548_GITHUB_APP_INSTALLATION_TOKEN", "")
                if not bot:
                    return jsonify(status="INTENT_READY", plan_id=intent.plan_id, result=summary), 202
                pull = PullRequests(settings["repository"], bot).submit(
                    intent.plan_id, intent.base_revision,
                    {f"intents/{intent.plan_id}.json": intent.model_dump(mode="json")},
                )
                db.execute("UPDATE requests SET status=?,detail=? WHERE actor=? AND id=?",
                           ("PR_OPEN", str(pull["number"]), *identity))
                return jsonify(status="PR_OPEN", plan_id=intent.plan_id, pull_request=pull, result=summary), 202
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error):
            return jsonify(status="BLOCKED_OR_RETRY"), 503

    @routes.get("/api/v1/requests/<request_id>/intent")
    def approved_runner_handoff(request_id):
        try:
            settings, actor = identify()
            if not actor:
                return jsonify(status="UNAUTHORIZED"), 401
            if not re.fullmatch(r"[a-z0-9-]{8,64}", request_id):
                return jsonify(status="INVALID_ID"), 400
            with closing(store(settings["status_db"])) as db:
                row = db.execute("SELECT intent FROM requests WHERE actor=? AND id=?",
                                 (actor["id"], request_id)).fetchone()
            if not row or not row["intent"]:
                return jsonify(status="NOT_FOUND"), 404
            from optimization.contracts import DeploymentIntent
            intent = DeploymentIntent.model_validate_json(row["intent"])
            if datetime.now(timezone.utc) >= intent.valid_until:
                return jsonify(status="EXPIRED"), 409
            if not {service for group in intent.workloads.values() for service in group} <= set(actor["services"]):
                return jsonify(status="FORBIDDEN_SCOPE"), 403
            return jsonify(request_id=request_id, intent=intent.model_dump(mode="json")), 200, {
                "Cache-Control": "no-store"}
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            return jsonify(status="BLOCKED_OR_RETRY"), 503

    app.register_blueprint(routes)

