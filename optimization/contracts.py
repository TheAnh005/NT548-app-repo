"""Versioned, unit-explicit placement and GitOps contracts."""
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, model_validator

AWS_REGIONS = frozenset({"ap-southeast-1", "ap-south-1", "ap-northeast-1"})
BASIS_POINTS = 10_000
SOURCE_MAX_AGE = {"inventory": 300, "quota": 1800, "demand": 900, "pricing": 86400}

Key = Annotated[str, Field(pattern=r"^[a-z](?:[a-z0-9-]{0,38}[a-z0-9])?$")]
NodeKey = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
ImageRepository = Annotated[str, Field(
    pattern=r"^[a-z0-9][a-z0-9.-]*(?::[0-9]+)?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+$"
)]
DEPLOYABLE_REPOSITORY_PATTERN = r"^(?:ghcr\.io/theanh005/|docker\.io/nginxinc/)[a-z0-9]+(?:[._/-][a-z0-9]+)*$"
DeployableRepository = Annotated[str, Field(pattern=DEPLOYABLE_REPOSITORY_PATTERN)]
GitRevision = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
Count = Annotated[int, Field(strict=True, ge=0)]
Positive = Annotated[int, Field(strict=True, gt=0)]
Bp = Annotated[int, Field(strict=True, ge=0, le=BASIS_POINTS)]
Weight = Annotated[int, Field(strict=True, ge=0, le=100)]
Port = Annotated[int, Field(strict=True, ge=1, le=65535)]
Timestamp = Annotated[AwareDatetime, AfterValidator(lambda value: value.astimezone(timezone.utc))]
HttpPath = Annotated[str, Field(pattern=r"^/[a-zA-Z0-9/_-]*$", max_length=120)]
Selector = Annotated[dict[Annotated[str, Field(pattern=r"^(?:[a-z0-9.-]+/)?[A-Za-z0-9_.-]+$")], Key],
                     Field(min_length=1)]
SolverName = Literal["ilp", "greedy", "exhaustive"]
Mode = Literal["deployment", "offline"]
PlanningMode = Literal["traffic", "resources"]
Status = Literal["OPTIMAL", "FEASIBLE_LIMIT", "FEASIBLE_HEURISTIC"]


def canonical_hash(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")
    schema_version: Literal[1] = 1


class HashedContract(Contract):
    def content_hash(self, key: str) -> str:
        return canonical_hash(self.model_dump(mode="json", exclude={key}))


class Provenance(Contract):
    classification: Literal["OBSERVED", "MEASURED", "PROFILED", "ESTIMATED", "POLICY", "EXPERIMENTAL", "SIMULATED"]
    source_ref: Annotated[str, Field(min_length=1, max_length=500)]
    artifact_hash: Hash
    collected_at: Timestamp
    valid_until: Timestamp

    @model_validator(mode="after")
    def ordered_window(self) -> Self:
        if self.collected_at >= self.valid_until:
            raise ValueError("evidence must expire after collection")
        return self


class NodeCapacity(Contract):
    node_id: NodeKey
    existing: StrictBool
    ready: StrictBool
    removable: StrictBool
    cpu_mcpu: Count
    memory_mib: Count
    pod_slots: Count
    reserved_cpu_mcpu: Count
    reserved_memory_mib: Count
    reserved_pod_slots: Count

    @model_validator(mode="after")
    def check_reserves(self) -> Self:
        if (self.reserved_cpu_mcpu > self.cpu_mcpu
                or self.reserved_memory_mib > self.memory_mib
                or self.reserved_pod_slots > self.pod_slots):
            raise ValueError("reserved resources exceed allocatable capacity")
        if not self.existing and (self.ready or self.removable):
            raise ValueError("a proposed node cannot be ready or marked removable")
        return self

    @property
    def free(self) -> tuple[int, int, int]:
        return (self.cpu_mcpu - self.reserved_cpu_mcpu,
                self.memory_mib - self.reserved_memory_mib,
                self.pod_slots - self.reserved_pod_slots)


class RegionalClusterInventory(Contract):
    cluster_id: Key
    aws_region: str
    architecture: Literal["amd64", "arm64"]
    worker_type: Annotated[str, Field(pattern=r"^[a-z0-9]+\.[a-z0-9]+$")]
    worker_selector: Selector
    nodes: Annotated[tuple[NodeCapacity, ...], Field(min_length=1, max_length=32)]
    worker_vcpu: Positive
    quota_vcpu: Positive
    other_vcpu: Count
    reserved_vcpu: Count
    worker_floor: Positive
    max_add: Count
    max_remove: Count
    worker_cost_microusd: Count
    add_cost_microusd: Count
    remove_cost_microusd: Count

    @model_validator(mode="after")
    def check_pool(self) -> Self:
        ids = [node.node_id for node in self.nodes]
        count = self.current_count
        if len(ids) != len(set(ids)) or not all(node.existing for node in self.nodes[:count]):
            raise ValueError("node IDs must be unique and existing workers must precede proposed slots")
        if not self.worker_selector or not self.worker_floor <= count:
            raise ValueError("pool selector and an existing worker floor are required")
        if count + self.max_add > len(ids) or self.max_remove > count - self.worker_floor:
            raise ValueError("scale bounds exceed declared worker slots or floor")
        return self

    @property
    def current_count(self) -> int:
        return sum(node.existing for node in self.nodes)

    def allowed_counts(self) -> tuple[int, ...]:
        current = self.current_count
        return tuple(
            count for count in range(current - self.max_remove, current + self.max_add + 1)
            if all(node.removable for node in self.nodes[count:current])
            and self.other_vcpu + self.reserved_vcpu + self.worker_vcpu * max(current, count) <= self.quota_vcpu
        )


class DemandCase(Contract):
    milli_rps_by_origin: dict[Key, Count]


class ServiceSpec(Contract):
    service_id: Key
    image_repository: ImageRepository
    image_digest: Digest
    architecture: Literal["amd64", "arm64"]
    container_port: Port = 8080
    readiness_path: HttpPath = "/readyz"
    liveness_path: HttpPath = "/healthz"
    cpu_mcpu: Positive
    memory_mib: Positive
    cpu_limit_mcpu: Positive
    memory_limit_mib: Positive
    allowed_clusters: tuple[Key, ...]
    replica_floor: Positive
    replica_ceiling: Annotated[int, Field(strict=True, gt=0, le=100)]
    min_regions: Positive
    slo_ms: Positive | None
    max_tail_bp: Bp
    max_error_bp: Bp
    current_replicas: dict[Key, Count]
    demand: dict[Key, DemandCase]

    @model_validator(mode="after")
    def check_policy(self) -> Self:
        if self.service_id.startswith("kube-") or self.service_id in {
            "default", "argocd", "monitoring", "placement-optimiser",
        }:
            raise ValueError("service cannot target a reserved namespace")
        if (self.cpu_limit_mcpu < self.cpu_mcpu or self.memory_limit_mib < self.memory_mib
                or self.replica_floor > self.replica_ceiling or self.min_regions > self.replica_ceiling):
            raise ValueError("inconsistent service resource or replica policy")
        if (not self.allowed_clusters or len(set(self.allowed_clusters)) != len(self.allowed_clusters)
                or self.min_regions > len(self.allowed_clusters)):
            raise ValueError("invalid allowed clusters or regional floor")
        return self


class WorkloadProfile(Contract):
    service_id: Key
    image_digest: Digest
    cluster_id: Key
    worker_type: str
    architecture: Literal["amd64", "arm64"]
    cpu_mcpu: Positive
    memory_mib: Positive
    cpu_limit_mcpu: Positive
    memory_limit_mib: Positive
    sustainable_milli_rps: Positive
    evidence: Provenance


class ResourcePolicy(Contract):
    max_cpu_limit_mcpu: Positive
    max_memory_limit_mib: Positive
    min_replicas: Positive
    max_replicas: Annotated[int, Field(strict=True, gt=0, le=100)]
    min_regions: Positive

    def permits(self, spec):
        return (spec.cpu_limit_mcpu <= self.max_cpu_limit_mcpu
                and spec.memory_limit_mib <= self.max_memory_limit_mib
                and self.min_replicas <= spec.replica_floor <= spec.replica_ceiling <= self.max_replicas
                and spec.min_regions >= self.min_regions)


class RoutePath(Contract):
    share_bp: Bp
    upper_share_bp: Bp
    mean_latency_ms: Count
    tail_bp: Bp
    error_bp: Bp

    @model_validator(mode="after")
    def check_bounds(self) -> Self:
        if self.upper_share_bp < self.share_bp:
            raise ValueError("route upper bound is below projected share")
        return self


class RoutingProfile(Contract):
    profile_id: Key
    service_id: Key
    image_digest: Digest
    slo_threshold_ms: Positive
    weights: dict[Key, Weight]
    required_clusters: tuple[Key, ...]
    paths: dict[Key, dict[Key, dict[Key, RoutePath]]]
    usage_cost_microusd: Count
    evidence: Provenance

    @model_validator(mode="after")
    def check_weights(self) -> Self:
        if sum(self.weights.values()) != 100:
            raise ValueError("weighted DNS record group must total 100")
        return self


class OptimizationInputSnapshot(HashedContract):
    snapshot_id: Hash
    mode: Mode
    planning_mode: PlanningMode = Field(default="traffic", exclude_if=lambda value: value == "traffic")
    resource_policies: dict[Key, ResourcePolicy] = Field(default_factory=dict, exclude_if=lambda value: not value)
    created_at: Timestamp
    valid_until: Timestamp
    base_revision: GitRevision
    horizon_seconds: Positive
    fixed_cost_microusd: Count
    baseline_cost_microusd: Count
    budget_microusd: Positive
    clusters: Annotated[tuple[RegionalClusterInventory, ...], Field(min_length=1, max_length=3)]
    services: Annotated[tuple[ServiceSpec, ...], Field(min_length=1, max_length=32)]
    workload_profiles: tuple[WorkloadProfile, ...]
    routing_profiles: tuple[RoutingProfile, ...]
    failed_clusters: dict[Key, tuple[Key, ...]]
    sources: dict[Literal["inventory", "quota", "demand", "pricing", "policy"], Provenance]

    @classmethod
    def seal(cls, payload: dict) -> Self:
        # Normalize defaults and timestamps before sealing the published representation.
        provisional = cls.model_validate({**payload, "snapshot_id": "0" * 64})
        return cls.model_validate({
            **provisional.model_dump(mode="json"), "snapshot_id": provisional.content_hash("snapshot_id"),
        })

    @model_validator(mode="after")
    def check_domain(self) -> Self:
        cluster_ids = {cluster.cluster_id for cluster in self.clusters}
        regions = {cluster.aws_region for cluster in self.clusters}
        service_ids = {service.service_id for service in self.services}
        if len(cluster_ids) != len(self.clusters) or len(regions) != len(cluster_ids):
            raise ValueError("clusters and AWS regions must be unique")
        if len(service_ids) != len(self.services):
            raise ValueError("duplicate service IDs")
        if self.mode == "deployment" and regions != AWS_REGIONS:
            raise ValueError("deployment requires Singapore, Mumbai and Tokyo inventories")
        if self.created_at >= self.valid_until or self.failed_clusters.get("normal") != ():
            raise ValueError("invalid snapshot window or missing healthy 'normal' case")
        if not all(set(failed) <= cluster_ids for failed in self.failed_clusters.values()):
            raise ValueError("failure scenario refers to an unknown cluster")
        for service in self.services:
            if self.mode == "deployment" and not re.fullmatch(DEPLOYABLE_REPOSITORY_PATTERN, service.image_repository):
                raise ValueError("deployment image repository is outside the current admission policy")
            if not (set(service.allowed_clusters) | set(service.current_replicas)) <= cluster_ids:
                raise ValueError("service refers to an unknown cluster")
            if self.planning_mode == "resources":
                policy = self.resource_policies.get(service.service_id)
                if service.slo_ms is not None or service.demand or not policy or not policy.permits(service):
                    raise ValueError("resource request must satisfy catalog policy without demand or SLO")
                continue
            if service.slo_ms is None or set(service.demand) != set(self.failed_clusters):
                raise ValueError("missing demand case")
            if not all(case.milli_rps_by_origin for case in service.demand.values()):
                raise ValueError("a demand case cannot omit origins")
        profiles = {(p.service_id, p.cluster_id, p.image_digest, p.worker_type, p.architecture,
                     p.cpu_mcpu, p.memory_mib, p.cpu_limit_mcpu, p.memory_limit_mib) for p in self.workload_profiles}
        if len(profiles) != len(self.workload_profiles):
            raise ValueError("duplicate workload profile")
        routes = {(route.service_id, route.profile_id) for route in self.routing_profiles}
        if len(routes) != len(self.routing_profiles):
            raise ValueError("duplicate routing profile")
        if self.planning_mode == "resources" and (profiles or routes or "demand" in self.sources
                                                  or set(self.failed_clusters) != {"normal"}):
            raise ValueError("resource planning cannot carry traffic or performance evidence")
        return self

    def issues(self, now: datetime, *, deployment: bool) -> tuple[str, ...]:
        problems = []
        if self.snapshot_id != self.content_hash("snapshot_id"):
            problems.append("snapshot hash mismatch")
        if now.tzinfo is None:
            raise ValueError("validation clock must have a timezone")
        if self.created_at > now or now >= self.valid_until:
            problems.append("snapshot is stale or future-dated")
        if deployment and self.mode != "deployment":
            problems.append("offline snapshots cannot emit deployment intents")
        classes = {
            "inventory": {"OBSERVED"}, "quota": {"OBSERVED"},
            "demand": {"OBSERVED", "MEASURED", "ESTIMATED", "EXPERIMENTAL"},
            "pricing": {"OBSERVED"}, "policy": {"POLICY"},
        }
        if self.planning_mode == "resources":
            del classes["demand"]
        for name, allowed in classes.items():
            evidence = self.sources.get(name)
            if evidence is None:
                problems.append(f"missing {name} provenance")
                continue
            if not evidence.collected_at <= self.created_at or now >= evidence.valid_until:
                problems.append(f"stale or future {name} evidence")
            if self.mode == "deployment" and (
                evidence.classification not in allowed
                or (name in SOURCE_MAX_AGE
                    and now - evidence.collected_at >= timedelta(seconds=SOURCE_MAX_AGE[name]))
            ):
                problems.append(f"{name} evidence is not eligible for deployment")
        for name, profiles, allowed in (() if self.planning_mode == "resources" else (
            ("workload", self.workload_profiles, {"PROFILED"}),
            ("routing", self.routing_profiles, {"MEASURED"}),
        )):
            if not profiles:
                problems.append(f"missing {name} profiles")
            for profile in profiles:
                if profile.evidence.collected_at > self.created_at or now >= profile.evidence.valid_until:
                    problems.append(f"stale or future {name} profile: {profile.service_id}")
                if self.mode == "deployment" and profile.evidence.classification not in allowed:
                    problems.append(f"{name} profile is not eligible for deployment")
        return tuple(problems)

    def deployment_valid_until(self) -> datetime:
        limits = [self.valid_until]
        for name, evidence in self.sources.items():
            limits.append(evidence.valid_until)
            if name in SOURCE_MAX_AGE:
                limits.append(evidence.collected_at + timedelta(seconds=SOURCE_MAX_AGE[name]))
        limits.extend(profile.evidence.valid_until for profile in self.workload_profiles)
        limits.extend(profile.evidence.valid_until for profile in self.routing_profiles)
        return min(limits)


class CostLedger(Contract):
    fixed_microusd: Count
    retained_workers_microusd: Count
    added_workers_microusd: Count
    transition_microusd: Count
    usage_microusd: Count
    total_microusd: Count
    incremental_microusd: Annotated[int, Field(strict=True)]


class OptimizationPlan(HashedContract):
    plan_id: Hash
    snapshot_id: Hash
    base_revision: GitRevision
    created_at: Timestamp
    solver: SolverName
    status: Status
    routes: dict[Key, Key]
    worker_counts: dict[Key, Count]
    allocations: dict[Key, dict[Key, dict[NodeKey, Positive]]]
    cost: CostLedger
    objective: tuple[Annotated[int, Field(strict=True)], Count, Count]

    @classmethod
    def seal(cls, payload: dict) -> Self:
        provisional = cls.model_validate({**payload, "plan_id": "0" * 64})
        return cls.model_validate({
            **provisional.model_dump(mode="json"), "plan_id": provisional.content_hash("plan_id"),
        })


class ValidationResult(Contract):
    snapshot_id: Hash
    plan_id: Hash
    checked_at: Timestamp
    status: Literal["VALIDATED", "DATA_BLOCKED", "CONSTRAINT_VIOLATION"]
    errors: tuple[str, ...]
    runtime_required: Literal[True] = True


class WorkloadValues(Contract):
    service_id: Key
    cluster_id: Key
    aws_region: Literal["ap-southeast-1", "ap-south-1", "ap-northeast-1"]
    image_repository: DeployableRepository
    image_digest: Digest
    replicas: Positive
    cpu_mcpu: Positive
    memory_mib: Positive
    cpu_limit_mcpu: Positive
    memory_limit_mib: Positive
    container_port: Port
    readiness_path: HttpPath
    liveness_path: HttpPath
    worker_selector: Selector


class DeploymentIntent(Contract):
    kind: Literal["DeploymentIntent"] = "DeploymentIntent"
    phase: Literal["prepare"] = "prepare"
    plan_id: Hash
    snapshot_id: Hash
    base_revision: GitRevision
    valid_until: Timestamp
    plan: OptimizationPlan
    validation: ValidationResult
    workers: dict[Key, tuple[NodeKey, ...]]
    workloads: dict[Key, dict[Key, WorkloadValues]]
    routing: dict[Key, dict[Key, Weight]]


class PromotionRevalidation(Contract):
    snapshot_id: Hash
    plan_id: Hash
    checked_at: Timestamp
    valid_until: Timestamp


class PromotionEvidence(Contract):
    plan_id: Hash
    snapshot_id: Hash
    cluster_id: Key
    service_id: Key
    image_digest: Digest
    approved_revision: GitRevision
    readiness_hash: Hash
    checked_at: Timestamp
    revalidation: PromotionRevalidation | None = None


class PromotedWorkload(Contract):
    kind: Literal["PromotedWorkload"] = "PromotedWorkload"
    phase: Literal["promoted"] = "promoted"
    plan_id: Hash
    snapshot_id: Hash
    cluster_id: Key
    service_id: Key
    aws_region: Literal["ap-southeast-1", "ap-south-1", "ap-northeast-1"]
    workload: WorkloadValues
    evidence: PromotionEvidence


class CalibrationValues(Contract):
    kind: Literal["CalibrationValues"] = "CalibrationValues"
    mode: Literal["calibration"] = "calibration"
    calibration_id: Key
    workload: WorkloadValues
    max_duration_seconds: Annotated[int, Field(strict=True, gt=0, le=3600)]
    max_rps: Annotated[int, Field(strict=True, gt=0, le=200)]
    publish_global_route: Literal[False] = False

