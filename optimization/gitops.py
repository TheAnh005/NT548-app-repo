"""Build local, non-deploying GitOps artifacts from validated plans."""
from datetime import datetime, timezone

from .contracts import (
    DeploymentIntent, OptimizationInputSnapshot, OptimizationPlan, PromotedWorkload,
    PromotionEvidence, WorkloadValues, canonical_hash,
)
from .domain import replica_counts
from .validator import validate


def prepare_intent(snapshot: OptimizationInputSnapshot, plan: OptimizationPlan, *,
                   now: datetime | None = None) -> DeploymentIntent:
    checked = validate(snapshot, plan, now=now, deployment=True)
    if checked.status != "VALIDATED":
        raise ValueError("cannot export intent: " + "; ".join(checked.errors))

    clusters = {cluster.cluster_id: cluster for cluster in snapshot.clusters}
    services = {service.service_id: service for service in snapshot.services}
    profiles = {(route.service_id, route.profile_id): route for route in snapshot.routing_profiles}
    workers = {key: tuple(node.node_id for node in clusters[key].nodes[:count])
               for key, count in plan.worker_counts.items()}
    workloads = {cluster_id: {} for cluster_id in clusters}
    for service_id, counts in replica_counts(plan.allocations).items():
        service = services[service_id]
        for cluster_id, replicas in counts.items():
            cluster = clusters[cluster_id]
            workloads[cluster_id][service_id] = WorkloadValues(
                service_id=service_id, cluster_id=cluster_id, aws_region=cluster.aws_region, replicas=replicas,
                image_repository=service.image_repository, image_digest=service.image_digest,
                cpu_mcpu=service.cpu_mcpu, memory_mib=service.memory_mib, cpu_limit_mcpu=service.cpu_limit_mcpu,
                memory_limit_mib=service.memory_limit_mib, container_port=service.container_port,
                readiness_path=service.readiness_path, liveness_path=service.liveness_path,
                worker_selector=cluster.worker_selector,
            )
    return DeploymentIntent(
        plan_id=plan.plan_id, snapshot_id=snapshot.snapshot_id, base_revision=snapshot.base_revision,
        valid_until=snapshot.deployment_valid_until(),
        plan=plan, validation=checked, workers=workers, workloads=workloads,
        routing={service_id: profiles[service_id, route_id].weights for service_id, route_id in plan.routes.items()},
    )


def render_promotion(snapshot: OptimizationInputSnapshot, intent: DeploymentIntent,
                     evidence: PromotionEvidence, *, now: datetime | None = None) -> PromotedWorkload:
    """Render only. The protected workflow must verify the approval and live evidence."""
    now = now or datetime.now(timezone.utc)
    regenerated = prepare_intent(snapshot, intent.plan, now=now)
    receipt = intent.validation
    if (receipt.status != "VALIDATED" or receipt.errors or receipt.plan_id != intent.plan_id
            or receipt.snapshot_id != intent.snapshot_id):
        raise ValueError("intent validation receipt is invalid")
    # Validation timestamps can change at each gate. Compare every other field.
    if canonical_hash(regenerated.model_dump(mode="json", exclude={"validation"})) != canonical_hash(
        intent.model_dump(mode="json", exclude={"validation"})
    ):
        raise ValueError("intent differs from the validated plan")
    workload = intent.workloads.get(evidence.cluster_id, {}).get(evidence.service_id)
    if (not workload or evidence.plan_id != intent.plan_id or evidence.snapshot_id != intent.snapshot_id
            or evidence.image_digest != workload.image_digest
            or not intent.plan.created_at <= receipt.checked_at <= evidence.checked_at <= now < intent.valid_until):
        raise ValueError("promotion evidence does not match the intent or is outside its validity window")
    return PromotedWorkload(
        cluster_id=evidence.cluster_id, service_id=evidence.service_id, plan_id=intent.plan_id,
        snapshot_id=intent.snapshot_id, aws_region=workload.aws_region, workload=workload, evidence=evidence,
    )

