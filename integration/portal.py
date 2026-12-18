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

from optimization.contracts import DeploymentIntent, OptimizationInputSnapshot
from optimization.gitops import prepare_intent
from optimization.solvers import solve_for_deployment
from pydantic import ValidationError
from .developer import preview_details, workload_snapshot
from .evidence import digest
from .control import status
from .github import PullRequests

# The legacy request format uses the same placement policy as the preview API.
solve = solve_for_deployment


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
    con.execute("CREATE TABLE IF NOT EXISTS previews (actor TEXT, id TEXT, payload TEXT NOT NULL, "
                "intent TEXT NOT NULL, details TEXT NOT NULL, expires TEXT NOT NULL, PRIMARY KEY (actor,id))")
    return con


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def snapshot_for(settings, mode=None):
    path = settings.get("snapshots", {}).get(mode) if mode else None
    return OptimizationInputSnapshot.model_validate_json(Path(path or settings["snapshot"]).read_bytes())


def publish(db, identity, settings, intent, summary):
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


def submit_preview(db, identity, settings, actor, row, plan_id):
    now = datetime.now(timezone.utc)
    if row:
        context = json.loads(row["payload"]) if row["payload"].startswith("{") else {}
        if context.get("preview_plan_id") != plan_id:
            return jsonify(status="IDEMPOTENCY_CONFLICT"), 409
        if row["status"] == "PR_OPEN":
            return jsonify(status=row["status"], plan_id=row["ticket"], detail=row["detail"])
        intent = DeploymentIntent.model_validate_json(row["intent"])
        if now >= intent.valid_until:
            return jsonify(status="EXPIRED"), 409
        summary = {"snapshot_id": intent.snapshot_id, "validator": intent.validation.status}
        return publish(db, identity, settings, intent, summary)

    preview = db.execute("SELECT * FROM previews WHERE actor=? AND id=?", identity).fetchone()
    if preview is None:
        return jsonify(status="PREVIEW_REQUIRED"), 409
    planned = DeploymentIntent.model_validate_json(preview["intent"])
    if planned.plan_id != plan_id:
        return jsonify(status="PREVIEW_CHANGED"), 409
    data = json.loads(preview["payload"])
    base = snapshot_for(settings, data["workload"].get("mode"))
    if now >= planned.valid_until or base.snapshot_id != data["source_snapshot_id"]:
        return jsonify(status="PREVIEW_EXPIRED", reasons=["load fresh data and preview again"]), 409
    if data["workload"].get("service_id") not in actor["services"]:
        return jsonify(status="FORBIDDEN_SCOPE"), 403
    snapshot = workload_snapshot(base, data["workload"], now=now)
    intent = prepare_intent(snapshot, planned.plan)
    payload = encoded({**data, "preview_plan_id": plan_id})
    saved = db.execute("INSERT OR IGNORE INTO requests VALUES (?,?,?,?,?,NULL,?)",
                       (*identity, payload, "INTENT_READY", intent.plan_id, intent.model_dump_json()))
    if not saved.rowcount:
        return jsonify(status="RETRY"), 409
    summary = {**json.loads(preview["details"]), "snapshot_id": intent.snapshot_id}
    return publish(db, identity, settings, intent, summary)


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
            mode = request.args.get("mode")
            if mode not in (None, "resources", "traffic"):
                return jsonify(status="INVALID_REQUEST"), 400
            snapshot = snapshot_for(settings, mode)
            if mode and mode != snapshot.planning_mode:
                return jsonify(status="MODE_UNAVAILABLE"), 422
            issues = snapshot.issues(datetime.now(timezone.utc), deployment=True)
            if issues:
                return jsonify(status="DATA_BLOCKED", reasons=issues), 422
            services = [service for service in snapshot.services if service.service_id in actor["services"]]
            if not services:
                return jsonify(status="FORBIDDEN_SCOPE"), 403
            digests = {service.service_id: sorted(
                {p.image_digest for p in snapshot.routing_profiles if p.service_id == service.service_id}
                & {p.image_digest for p in snapshot.workload_profiles if p.service_id == service.service_id}
            ) for service in services}
            if snapshot.planning_mode == "resources":
                digests = {service.service_id: [service.image_digest] for service in services}
            return jsonify(snapshot_id=snapshot.snapshot_id, budget_usd=snapshot.budget_microusd / 1e6,
                           planning_mode=snapshot.planning_mode, resource_policies={
                               s.service_id: snapshot.resource_policies[s.service_id].model_dump(mode="json")
                               for s in services if s.service_id in snapshot.resource_policies},
                           approved_digests=digests, services=[service.model_dump(mode="json") for service in services])
        except (OSError, TypeError, ValueError, KeyError):
            return jsonify(status="BLOCKED_OR_RETRY"), 503

    @routes.post("/api/v1/requests/<request_id>/preview")
    def regional_preview(request_id):
        try:
            settings, actor = identify()
            if not actor:
                return jsonify(status="UNAUTHORIZED"), 401
            if not re.fullmatch(r"[a-z0-9-]{8,64}", request_id):
                return jsonify(status="INVALID_ID"), 400
            if not request.is_json or request.content_length is None or request.content_length > 4096:
                return jsonify(status="INVALID_REQUEST"), 400
            body = request.get_json(silent=True)
            if (not isinstance(body, dict) or set(body) != {"workload", "solver", "source_snapshot_id"}
                    or not isinstance(body["workload"], dict) or body["solver"] not in ("ilp", "greedy", "exhaustive")):
                return jsonify(status="INVALID_REQUEST"), 400
            mode = body["workload"].get("mode")
            if mode not in (None, "resources", "traffic"):
                return jsonify(status="INVALID_REQUEST"), 400
            base = snapshot_for(settings, mode)
            now = datetime.now(timezone.utc)
            if body["workload"].get("service_id") not in actor["services"]:
                return jsonify(status="FORBIDDEN_SCOPE"), 403
            if body["source_snapshot_id"] != base.snapshot_id:
                return jsonify(status="SNAPSHOT_CHANGED", reasons=["reload the approved service catalog"]), 409
            try:
                snapshot = workload_snapshot(base, body["workload"], now=now)
            except ValueError as error:
                message = "workload fields must satisfy the request schema" if isinstance(error, ValidationError) else str(error)
                return jsonify(status="DATA_BLOCKED", reasons=[message]), 422
            started = perf_counter()
            outcome = solve_for_deployment(snapshot, body["solver"], now=now)
            if outcome.plan is None:
                result = "INFEASIBLE" if outcome.status == "INFEASIBLE_PROVEN" else outcome.status
                return jsonify(status=result, reasons=outcome.reasons), 422
            try:
                intent = prepare_intent(snapshot, outcome.plan)
            except ValueError as error:
                return jsonify(status="DATA_BLOCKED", reasons=[str(error)]), 422
            details = preview_details(snapshot, outcome.plan)
            decision = "SCALE_OUT" if details["additional_workers"] else "REUSE_EXISTING"
            reason = ("No feasible placement on existing workers; this is the minimum approved expansion."
                      if details["additional_workers"] else "Existing workers can satisfy the validated placement.")
            details.update(solver_used=outcome.plan.solver, reasons=(reason, *outcome.reasons),
                           solve_ms=round((perf_counter() - started) * 1000, 3), validator=intent.validation.status,
                           decision=decision, placement=intent.plan.allocations)
            with closing(store(settings["status_db"])) as db:
                db.execute("DELETE FROM previews WHERE expires <= ?", (now.isoformat(),))
                db.execute("INSERT OR REPLACE INTO previews VALUES (?,?,?,?,?,?)", (actor["id"], request_id,
                           encoded(body), intent.model_dump_json(), json.dumps(details), intent.valid_until.isoformat()))
            return jsonify(request_id=request_id, snapshot_id=intent.snapshot_id, plan_id=intent.plan_id,
                           base_revision=intent.base_revision, valid_until=intent.valid_until.isoformat(),
                           status="PREVIEW_READY", result=details)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error):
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
                if isinstance(body, dict) and set(body) == {"preview_plan_id"}:
                    return submit_preview(db, identity, settings, actor, row, body["preview_plan_id"])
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
                    intent = DeploymentIntent.model_validate_json(row["intent"])
                    if datetime.now(timezone.utc) >= intent.valid_until:
                        return jsonify(status="EXPIRED"), 409
                else:
                    snapshot = snapshot_for(settings)
                    if snapshot.planning_mode == "resources":
                        return jsonify(status="PREVIEW_REQUIRED"), 409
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
                return publish(db, identity, settings, intent, summary)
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
                row = db.execute("SELECT intent,payload FROM requests WHERE actor=? AND id=?",
                                 (actor["id"], request_id)).fetchone()
            if not row or not row["intent"]:
                return jsonify(status="NOT_FOUND"), 404
            intent = DeploymentIntent.model_validate_json(row["intent"])
            if datetime.now(timezone.utc) >= intent.valid_until:
                return jsonify(status="EXPIRED"), 409
            if not {service for group in intent.workloads.values() for service in group} <= set(actor["services"]):
                return jsonify(status="FORBIDDEN_SCOPE"), 403
            context = json.loads(row["payload"]) if row["payload"].startswith("{") else None
            return jsonify(request_id=request_id, intent=intent.model_dump(mode="json"), developer_request=context), 200, {
                "Cache-Control": "no-store"}
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            return jsonify(status="BLOCKED_OR_RETRY"), 503

    app.register_blueprint(routes)

