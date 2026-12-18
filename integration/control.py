"""Protected regional stage controls and auditable operation state."""
from contextlib import contextmanager, closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile

from .evidence import digest, verify

STAGES = ("APPROVED", "INFRA_APPLIED", "REGIONAL_READY", "PROMOTION_PR", "ARGO_SYNCED", "WORKLOAD_HEALTHY", "ROUTED")


def approval(envelope, *, key, now, intent, revision, region, serial, lineage, binary, plan_json, request,
             renewal=None):
    payload = verify(envelope, kind="terraform-approval", key=key, now=now, max_age=timedelta(minutes=15))
    expected = {
        "plan_id": intent.plan_id, "snapshot_id": intent.snapshot_id, "base_revision": intent.base_revision,
        "revision": revision, "region": region, "state_serial": serial, "state_lineage": lineage,
        "binary_sha256": sha256(binary).hexdigest(), "plan_json_sha256": digest(plan_json),
        "request_sha256": digest(request),
    }
    valid_until = intent.valid_until
    if renewal:
        if request.get("revalidation") != renewal.model_dump(mode="json") or request.get("approved_revision") != revision:
            raise ValueError("Terraform request is not bound to the independently revalidated revision")
        valid_until = renewal.valid_until
    elif request.get("revalidation"):
        raise ValueError("fresh snapshot is required to verify this Terraform request")
    if (payload != expected or now >= valid_until or request["tfvars"]["approval"]["id"] != intent.plan_id
            or request["snapshot_id"] != intent.snapshot_id or request["base_revision"] != intent.base_revision):
        raise ValueError("approval does not cover exact plan, intent, state and revision")
    return payload


@contextmanager
def region_lock(database, region, ticket):
    with closing(sqlite3.connect(database, timeout=5, isolation_level=None)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS region_locks (region TEXT PRIMARY KEY, ticket TEXT NOT NULL)")
        try:
            conn.execute("INSERT INTO region_locks VALUES (?,?)", (region, ticket))
        except sqlite3.IntegrityError:
            raise ValueError("regional operation already holds a lock") from None
        try:
            yield
        except BaseException:
            # Keep the lease for operator reconciliation after an interrupted or partial operation.
            raise
        else:
            conn.execute("DELETE FROM region_locks WHERE region=? AND ticket=?", (region, ticket))


def advance(database, *, ticket, region, event, key, now):
    payload = verify(event, kind="stage", key=key, now=now, max_age=timedelta(minutes=20))
    if payload["ticket"] != ticket or payload["region"] != region or payload["stage"] not in STAGES:
        raise ValueError("stage receipt scope mismatch")
    position = STAGES.index(payload["stage"])
    signed_hash = digest(event)
    with closing(sqlite3.connect(database, timeout=5, isolation_level=None)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS stages (ticket TEXT, region TEXT, stage INTEGER, receipt TEXT, "
                     "PRIMARY KEY (ticket,region,stage))")
        conn.execute("BEGIN IMMEDIATE")
        records = dict(conn.execute("SELECT stage,receipt FROM stages WHERE ticket=? AND region=?", (ticket, region)))
        if position in records:
            if records[position] != signed_hash:
                raise ValueError("a different receipt already occupies this stage")
        elif position != len(records):
            raise ValueError("stage prerequisite is missing")
        else:
            conn.execute("INSERT INTO stages VALUES (?,?,?,?)", (ticket, region, position, signed_hash))
        conn.commit()
    return payload["stage"]


def status(database, *, ticket):
    with closing(sqlite3.connect(database, timeout=5)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS stages (ticket TEXT, region TEXT, stage INTEGER, receipt TEXT, "
                     "PRIMARY KEY (ticket,region,stage))")
        return {region: STAGES[stage] for region, stage in conn.execute(
            "SELECT region,MAX(stage) FROM stages WHERE ticket=? GROUP BY region", (ticket,),
        )}


def release_reconciled(database, *, region, ticket, observed, receipt, key, now):
    record = verify(receipt, kind="regional-reconciliation", key=key, now=now, max_age=timedelta(minutes=5))
    if record != {"region": region, "ticket": ticket, "observed_state_sha256": digest(observed)}:
        raise ValueError("reconciliation approval does not describe current state")
    with closing(sqlite3.connect(database, timeout=5)) as conn, conn:
        deleted = conn.execute("DELETE FROM region_locks WHERE region=? AND ticket=?", (region, ticket))
        if deleted.rowcount != 1:
            raise ValueError("no matching unresolved regional operation")


def run_tool(cwd, args, *, timeout=90):
    result = subprocess.run(args, cwd=cwd, check=False, capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{Path(args[0]).name} exited {result.returncode}")
    return result.stdout


def apply_saved(*, config, root, plan_path, request, intent, envelope, key, database, gate, quota, runner=run_tool,
                now=None, renewal=None):
    clock = (lambda: now) if now else (lambda: datetime.now(timezone.utc))
    region = request["aws_region"]
    slugs = {"ap-southeast-1": "singapore", "ap-south-1": "mumbai", "ap-northeast-1": "tokyo"}
    approved_root = config.resolve() / "infra" / "multi-region" / "roots" / slugs[region]
    if (root.resolve() != approved_root or not root.is_dir()
            or os.environ.get("NT548_LIVE_APPROVED_PLAN_ID") != intent.plan_id):
        raise ValueError("explicit regional live approval for the exact plan is required")
    with region_lock(database, region, intent.plan_id):
        revision = runner(config, ["git", "rev-parse", "HEAD"]).decode().strip()
        if runner(config, ["git", "status", "--porcelain", "--untracked-files=all"]).strip():
            raise ValueError("protected execution requires a clean checkout")
        binary = plan_path.read_bytes()
        if not binary:
            raise ValueError("empty binary Terraform plan")
        # Snapshot the approved binary outside the checkout and pass the same file to show/apply.
        with tempfile.TemporaryDirectory() as tmp:
            saved = Path(tmp) / "approved.tfplan"
            saved.write_bytes(binary)
            saved.chmod(0o400)
            current = json.loads(runner(root, ["terraform", "state", "pull"]))
            plan = json.loads(runner(root, ["terraform", "show", "-json", str(saved)]))
            approval(envelope, key=key, now=clock(), intent=intent, revision=revision, region=region,
                     serial=current["serial"], lineage=current["lineage"], binary=binary, plan_json=plan, request=request,
                     renewal=renewal)
            result = gate(plan, request, now=clock())
            fresh = quota()
            tfvars = request["tfvars"]
            workers = tfvars["approval"]
            peak = 4 + 2 * max(len(tfvars["extra_workers"]), len(workers["current_extra_workers"]))
            if (fresh["quota_vcpu"] < peak + fresh["other_vcpu"] - 2 + fresh["reserved_vcpu"]
                    or fresh["other_vcpu"] - 2 != tfvars["capacity"]["other_vcpu"]
                    or fresh["reserved_vcpu"] != tfvars["capacity"]["reserved_vcpu"]):
                raise ValueError("quota or reservation facts changed after approval")
            if sha256(saved.read_bytes()).hexdigest() != sha256(binary).hexdigest():
                raise ValueError("approved binary was modified")
            approval(envelope, key=key, now=clock(), intent=intent, revision=revision, region=region,
                     serial=current["serial"], lineage=current["lineage"], binary=binary, plan_json=plan, request=request,
                     renewal=renewal)
            if result["apply_required"]:
                runner(root, ["terraform", "apply", "-input=false", "-lock-timeout=30s", str(saved)], timeout=1800)
            return result


def apply_bootstrap(*, config, root, plan_path, request, envelope, key, database, gate, quota, runner=run_tool):
    region = request["aws_region"]
    roots = {"ap-southeast-1": "singapore", "ap-south-1": "mumbai", "ap-northeast-1": "tokyo"}
    ticket = request["tfvars"]["approval"]["id"]
    if (request["mode"] != "bootstrap" or root.resolve() != config.resolve() / "infra/multi-region/roots" / roots[region]
            or not root.is_dir() or os.environ.get("NT548_LIVE_APPROVED_PLAN_ID") != ticket):
        raise ValueError("bootstrap requires an explicitly approved empty regional root")
    with region_lock(database, region, ticket), tempfile.TemporaryDirectory() as tmp:
        revision = runner(config, ["git", "rev-parse", "HEAD"]).decode().strip()
        if runner(config, ["git", "status", "--porcelain", "--untracked-files=all"]).strip():
            raise ValueError("bootstrap checkout has unreviewed changes")
        state = runner(root, ["terraform", "state", "pull"])
        current = json.loads(state) if state else {}
        if current.get("resources"):
            raise ValueError("regional state is already populated")
        binary = plan_path.read_bytes()
        saved = Path(tmp) / "bootstrap.tfplan"
        saved.write_bytes(binary)
        saved.chmod(0o400)
        plan = json.loads(runner(root, ["terraform", "show", "-json", str(saved)]))
        now = datetime.now(timezone.utc)
        payload = verify(envelope, kind="bootstrap-approval", key=key, now=now, max_age=timedelta(minutes=15))
        if payload != {"ticket": ticket, "region": region, "revision": revision, "state_serial": current.get("serial", 0),
                       "state_lineage": current.get("lineage"), "binary_sha256": sha256(binary).hexdigest(),
                       "plan_json_sha256": digest(plan), "request_sha256": digest(request)}:
            raise ValueError("bootstrap approval is not bound to exact state, revision and binary plan")
        result = gate(plan, request, now=now)
        fresh = quota()
        if fresh["headroom_vcpu"] < 4:
            raise ValueError("live regional quota lacks baseline capacity")
        verify(envelope, kind="bootstrap-approval", key=key, now=datetime.now(timezone.utc), max_age=timedelta(minutes=15))
        if sha256(saved.read_bytes()).digest() != sha256(binary).digest():
            raise ValueError("bootstrap plan bytes were modified")
        runner(root, ["terraform", "apply", "-input=false", "-lock-timeout=30s", str(saved)], timeout=1800)
        return result

