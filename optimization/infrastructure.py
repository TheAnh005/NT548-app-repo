"""Convert a validated Task 05 intent to a bounded regional Terraform request."""
import argparse
from datetime import timedelta
import json
from pathlib import Path
from typing import Annotated, Literal
from datetime import datetime, timezone

from pydantic import AwareDatetime, Field, ValidationError

from .contracts import (
    Contract, Count, DeploymentIntent, Hash, NodeKey, OptimizationInputSnapshot, Positive, canonical_hash,
)
from .gitops import prepare_intent, revalidate_intent

REGIONAL_IDS = {"ap-southeast-1": "singapore", "ap-south-1": "mumbai", "ap-northeast-1": "tokyo"}
InstanceID = Annotated[str, Field(pattern=r"^i-(?:[0-9a-f]{8}|[0-9a-f]{17})$")]


class DrainReceipt(Contract):
    status: Literal["DRAIN_VERIFIED"]
    plan_id: Hash
    cluster_id: str
    worker_key: NodeKey
    instance_id: InstanceID
    node_uid: Annotated[str, Field(min_length=1, max_length=100)]
    evidence_hash: Hash
    checked_at: AwareDatetime
    valid_until: AwareDatetime


class ScaleApproval(Contract):
    plan_id: Hash
    snapshot_id: Hash
    aws_region: str
    valid_until: AwareDatetime
    total_cap_microusd: Positive
    incremental_cap_microusd: Count
    availability_zone: str
    instance_profile: str
    current_workers: dict[NodeKey, InstanceID]
    drain: DrainReceipt | None = None


def worker_keys(cluster_id: str) -> tuple[str, ...]:
    return tuple(f"{cluster_id}-worker-{i:02d}" for i in range(1, 33))


def regional_request(snapshot: OptimizationInputSnapshot, intent: DeploymentIntent,
                     approval: ScaleApproval, *, now: datetime | None = None,
                     fresh: OptimizationInputSnapshot | None = None, approved_revision: str | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    renewed = None
    if fresh is not None:
        if not approved_revision:
            raise ValueError("infrastructure revalidation requires the approved Git revision")
        renewed = revalidate_intent(snapshot, fresh, intent, approved_revision, now=now)
    regenerated = prepare_intent(snapshot, intent.plan, now=intent.validation.checked_at if renewed else now)
    if canonical_hash(intent.model_dump(mode="json", exclude={"validation"})) != canonical_hash(
        regenerated.model_dump(mode="json", exclude={"validation"})
    ) or (intent.validation.status != "VALIDATED" or intent.validation.errors
          or intent.validation.plan_id != intent.plan_id or intent.validation.snapshot_id != intent.snapshot_id):
        raise ValueError("intent differs from its independent validation")
    validity = renewed.valid_until if renewed else regenerated.valid_until
    if ((approval.plan_id, approval.snapshot_id) != (intent.plan_id, intent.snapshot_id)
            or not now < approval.valid_until <= validity):
        raise ValueError("approval is expired or does not identify the current intent")
    current_snapshot = fresh or snapshot
    cluster_id = REGIONAL_IDS.get(approval.aws_region)
    cluster = next((item for item in current_snapshot.clusters if item.aws_region == approval.aws_region), None)
    if (cluster is None or cluster.cluster_id != cluster_id or cluster.architecture != "amd64"
            or cluster.worker_type != "t3.medium" or cluster.worker_floor != 1 or cluster.worker_vcpu != 2
            or cluster.worker_selector != {"platform.nt548/pool": cluster_id}
            or cluster.other_vcpu < 2):
        raise ValueError("snapshot inventory differs from the approved regional pool")
    keys = worker_keys(cluster_id)
    seen = tuple(node.node_id for node in cluster.nodes)
    current = tuple(node.node_id for node in cluster.nodes if node.existing)
    desired = set(intent.workers[cluster_id])
    if (seen[0] != keys[0] or not set(seen) <= set(keys) or set(current) != set(approval.current_workers)
            or len(set(approval.current_workers.values())) != len(current) or keys[0] not in desired):
        raise ValueError("snapshot, inventory or intent is missing the protected worker identity")
    added, removed = desired - set(current), set(current) - desired
    if len(added) + len(removed) > 1:
        raise ValueError("one worker action per region and intent is permitted")
    add, remove = next(iter(added), None), next(iter(removed), None)
    if add and renewed:
        from .solvers import solve

        reuse = solve(current_snapshot, "ilp", now=now, additional_limit=0)
        if reuse.status != "INFEASIBLE_PROVEN":
            raise ValueError("fresh evidence does not prove that existing workers are insufficient")
    receipt = approval.drain
    if remove is not None:
        if (receipt is None or receipt.worker_key != remove or receipt.instance_id != approval.current_workers[remove]
                or receipt.cluster_id != cluster_id or receipt.plan_id != intent.plan_id
                or not intent.plan.created_at <= receipt.checked_at <= now < receipt.valid_until
                or approval.valid_until > receipt.valid_until):
            raise ValueError("scale-in requires fresh drain evidence for the exact node and plan")
    elif receipt is not None:
        raise ValueError("a drain receipt requires a matching removal")
    ledger = intent.plan.cost
    if renewed:
        from .domain import evaluate, replica_counts, route_option

        profiles = {(p.service_id, p.profile_id): p for p in current_snapshot.routing_profiles}
        routes = {s.service_id: route_option(current_snapshot, s, profiles[s.service_id, intent.plan.routes[s.service_id]])
                  for s in current_snapshot.services if s.service_id in intent.plan.routes}
        ledger, _ = evaluate(current_snapshot, intent.plan.worker_counts, routes, replica_counts(intent.plan.allocations))
    if ledger.total_microusd > approval.total_cap_microusd or ledger.incremental_microusd > approval.incremental_cap_microusd:
        raise ValueError("intent forecast exceeds the infrastructure approval")
    quota = current_snapshot.sources["quota"]
    quota_expiry = min(quota.valid_until, quota.collected_at + timedelta(minutes=30))
    variables = {
        "availability_zone": approval.availability_zone,
        "instance_profile": approval.instance_profile,
        "extra_workers": sorted(desired - {keys[0]}),
        "capacity": {"quota_vcpu": cluster.quota_vcpu, "other_vcpu": cluster.other_vcpu - 2,
                     "reserved_vcpu": cluster.reserved_vcpu, "checked_at": quota.collected_at.isoformat(),
                     "valid_until": quota_expiry.isoformat()},
        "approval": {"id": intent.plan_id, "valid_until": approval.valid_until.isoformat(),
                     "current_extra_workers": sorted(set(current) - {keys[0]}), "add": add, "remove": remove,
                     "drained_instance_id": receipt.instance_id if receipt else None,
                     "total_microusd": ledger.total_microusd, "incremental_microusd": ledger.incremental_microusd,
                     "total_cap_microusd": approval.total_cap_microusd,
                     "incremental_cap_microusd": approval.incremental_cap_microusd},
    }
    return {
        "schema_version": 1, "mode": "scale", "aws_region": cluster.aws_region, "cluster_id": cluster_id,
        "snapshot_id": intent.snapshot_id, "base_revision": intent.base_revision,
        "tfvars": variables, "current_workers": approval.current_workers,
        "drain": receipt.model_dump(mode="json") if receipt else None,
        **({"revalidation": renewed.model_dump(mode="json"), "approved_revision": approved_revision} if renewed else {}),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("intent", type=Path)
    parser.add_argument("approval", type=Path)
    args = parser.parse_args()
    try:
        request = regional_request(
            OptimizationInputSnapshot.model_validate_json(args.snapshot.read_bytes()),
            DeploymentIntent.model_validate_json(args.intent.read_bytes()),
            ScaleApproval.model_validate_json(args.approval.read_bytes()),
        )
    except (ValidationError, OSError):
        parser.exit(2, "Invalid or inaccessible infrastructure contract\n")
    except ValueError as error:
        parser.exit(2, f"Regional request rejected: {error}\n")
    print(json.dumps(request, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()

