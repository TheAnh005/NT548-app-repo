"""Health-gated, atomic Route 53 updates for the pre-owned weighted record group."""
from datetime import timedelta
import ipaddress
import re
from urllib.parse import quote

from optimization.domain import route_option

from .evidence import digest, verify
from .telemetry import distribution


def hostname(value):
    if len(value) > 253 or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}\.?", value):
        raise ValueError("an approved DNS hostname is required")
    return value.rstrip(".") + "."


def kubernetes_health(kube, *, service, cluster, workload, plan_id):
    ns, name = quote(service, safe=""), quote(service, safe="")
    deployment = kube.request(f"/apis/apps/v1/namespaces/{ns}/deployments/{name}")
    spec = deployment["spec"]
    status = deployment["status"]
    wanted = f"{workload.image_repository}@{workload.image_digest}"
    if (deployment["metadata"]["annotations"].get("placement.nt548/plan-id") != plan_id
            or status["observedGeneration"] != deployment["metadata"]["generation"]
            or spec["replicas"] != workload.replicas or status.get("updatedReplicas") != workload.replicas
            or status.get("availableReplicas") != workload.replicas or status.get("replicas") != workload.replicas
            or any(c["image"] != wanted for c in spec["template"]["spec"]["containers"] if c["name"] == "app")
            or not any(c["name"] == "app" for c in spec["template"]["spec"]["containers"])):
        raise ValueError("regional Deployment is stale or not fully healthy")
    # EndpointSlices must have enough serving ready addresses; image provenance is bound through the Deployment.
    response = kube.request(f"/apis/discovery.k8s.io/v1/namespaces/{ns}/endpointslices",
                            query={"labelSelector": f"kubernetes.io/service-name={service}"})
    if response["metadata"].get("continue"):
        raise ValueError("incomplete endpoint coverage")
    found = {ep["targetRef"]["uid"] for item in response["items"] for ep in item["endpoints"]
             if ep.get("conditions", {}).get("ready") and not ep["conditions"].get("terminating")
             and ep.get("targetRef", {}).get("kind") == "Pod"}
    verified_pods = {}
    for item in response["items"]:
        for endpoint in item["endpoints"]:
            target = endpoint.get("targetRef", {})
            uid = target.get("uid")
            if uid not in found or uid in verified_pods:
                continue
            pod = kube.request(f"/api/v1/namespaces/{ns}/pods/{quote(target['name'], safe='')}")
            app = next((state for state in pod["status"].get("containerStatuses", []) if state["name"] == "app"), {})
            if (pod["metadata"]["uid"] != uid or pod["metadata"].get("deletionTimestamp")
                    or pod["metadata"].get("annotations", {}).get("placement.nt548/plan-id") != plan_id
                    or not app.get("ready") or app.get("image") != wanted or not app.get("imageID")):
                raise ValueError("serving Pod does not belong to the approved healthy rollout")
            verified_pods[uid] = app["imageID"]
    if len(verified_pods) != workload.replicas:
        raise ValueError("serving Pod count differs from approved capacity")
    return {"service_id": service, "cluster_id": cluster, "plan_id": plan_id, "image_digest": workload.image_digest,
            "ready_replicas": len(verified_pods), "deployment_uid": deployment["metadata"]["uid"],
            "runtime_image_ids": sorted(verified_pods.values())}


def capacity_for_release(snapshot, intent, service, *, now):
    if snapshot.issues(now, deployment=True):
        raise ValueError("routing capacity inputs are stale or incomplete")
    spec = next((item for item in snapshot.services if item.service_id == service), None)
    if spec is None:
        raise ValueError("missing workload in live capacity snapshot")
    candidates = [profile for profile in snapshot.routing_profiles
                  if profile.service_id == service and profile.profile_id == intent.plan.routes[service]
                  and profile.weights == intent.routing[service]]
    if len(candidates) != 1:
        raise ValueError("missing live observation of the approved routing profile")
    option = route_option(snapshot, spec, candidates[0])
    if option is None:
        raise ValueError("current demand cannot use the approved routing profile")
    for cluster, minimum in option.minimum_replicas.items():
        workload = intent.workloads.get(cluster, {}).get(service)
        if (not workload or workload.image_digest != spec.image_digest
                or min(spec.current_replicas.get(cluster, 0), workload.replicas) < minimum):
            raise ValueError("current rollout no longer has sustainable capacity")


def desired_records(intent, service, config, attestations, *, key, now, capacity_verified=False):
    if intent.plan.routes.get(service, "").startswith("regional-direct-"):
        raise ValueError("regional-only evidence cannot publish weighted DNS")
    if now >= intent.valid_until and not capacity_verified:
        raise ValueError("routing intent expired")
    global_name = hostname(config["name"])
    weights = intent.routing[service]
    if sum(weights.values()) != 100:
        raise ValueError("unexpected DNS weight sum")
    regional = config["regions"]
    if len(regional) != 3 or set(regional) != set(intent.workers):
        raise ValueError("DNS configuration does not cover exactly the approved clusters")
    records = {}
    for cluster, weight in weights.items():
        if not weight:
            # A zero-weight record can receive requests when positive targets fail.
            continue
        endpoint = regional[cluster]
        address = ipaddress.IPv4Address(endpoint["ipv4"])
        workload = intent.workloads[cluster][service]
        health = verify(attestations[cluster], kind="workload-health", key=key, now=now,
                        max_age=timedelta(minutes=3))
        if (health["plan_id"] != intent.plan_id or health["cluster_id"] != cluster or health["service_id"] != service
                or health["image_digest"] != workload.image_digest or health["ready_replicas"] < workload.replicas
                or health["https_origin"] != endpoint["origin"] or health["ipv4"] != str(address)
                or health["global_host"] != global_name or not health["tls_verified"]
                or ("revision" in config and health.get("revision") != config["revision"])):
            raise ValueError("endpoint readiness does not bind approved service, IP, TLS and capacity")
        records[cluster] = {
            "Name": global_name, "Type": "A", "TTL": config["ttl"], "SetIdentifier": cluster,
            "Weight": weight, "ResourceRecords": [{"Value": str(address)}], "HealthCheckId": endpoint["health_check_id"],
        }
    if not 30 <= config["ttl"] <= 300 or not records:
        raise ValueError("unsupported TTL or empty traffic group")
    return records


def current_records(client, config):
    name = hostname(config["name"])
    response = client.list_resource_record_sets(HostedZoneId=config["zone_id"], StartRecordName=name,
                                               StartRecordType="A", MaxItems="10")
    records = [row for row in response["ResourceRecordSets"] if row["Name"] == name and row["Type"] == "A"]
    allowed = set(config["regions"])
    if any(row.get("SetIdentifier") not in allowed or "Weight" not in row for row in records):
        raise ValueError("DNS name is already owned by another record group")
    if response.get("IsTruncated") and response.get("NextRecordName") == name and response.get("NextRecordType") == "A":
        raise ValueError("DNS record coverage is incomplete")
    return {row["SetIdentifier"]: row for row in records}


def changes(previous, desired):
    if not desired:
        raise ValueError("at least one verified endpoint required")
    return ([{"Action": "DELETE", "ResourceRecordSet": previous[key]} for key in sorted(previous.keys() - desired.keys())]
            + [{"Action": "UPSERT", "ResourceRecordSet": desired[key]} for key in sorted(desired)
               if previous.get(key) != desired[key]])


def publish(client, config, intent, service, attestations, approved, *, probe_key, approval_key, now,
            live=False, capacity_snapshot=None):
    if live and (capacity_snapshot is None or "revision" not in config):
        raise ValueError("live routing needs fresh capacity and an exact release revision")
    if capacity_snapshot is not None:
        capacity_for_release(capacity_snapshot, intent, service, now=now)
    desired = desired_records(intent, service, config, attestations, key=probe_key, now=now,
                              capacity_verified=capacity_snapshot is not None)
    previous = current_records(client, config)
    scope = verify(approved, kind="routing-approval", key=approval_key, now=now, max_age=timedelta(minutes=5))
    expected = {"plan_id": intent.plan_id, "snapshot_id": intent.snapshot_id, "service": service,
                "zone_id": config["zone_id"], "before": digest(previous), "after": digest(desired)}
    if capacity_snapshot is not None:
        expected.update(capacity_snapshot_id=capacity_snapshot.snapshot_id, revision=config["revision"])
    if scope != expected:
        raise ValueError("DNS change differs from exact previous and approved desired groups")
    batch = changes(previous, desired)
    if batch and live:
        zone = client.get_hosted_zone(Id=config["zone_id"])["HostedZone"]
        zone_name = hostname(zone["Name"])
        target = hostname(config["name"])
        if zone["Config"]["PrivateZone"] or not target.endswith("." + zone_name):
            raise ValueError("weighted records require the approved public subdomain")
        for cluster, row in desired.items():
            check_id = row["HealthCheckId"]
            check = client.get_health_check(HealthCheckId=check_id)["HealthCheck"]["HealthCheckConfig"]
            endpoint = config["regions"][cluster]
            if (check.get("IPAddress") != endpoint["ipv4"] or check.get("Type") != "HTTPS"
                    or check.get("Port") != 443 or not check.get("EnableSNI")
                    or check.get("ResourcePath") != "/readyz"
                    or hostname(check["FullyQualifiedDomainName"]) != hostname(endpoint["origin"].removeprefix("https://").rstrip("/"))):
                raise ValueError("Route 53 health check identity differs from the verified edge")
            samples = client.get_health_check_status(HealthCheckId=check_id)["HealthCheckObservations"]
            good = sum(item["StatusReport"]["Status"].startswith("Success")
                       and now - timedelta(minutes=3) <= item["StatusReport"]["CheckedTime"] <= now for item in samples)
            if not samples or good * 2 <= len(samples):
                raise ValueError("Route 53 health checks are stale or unhealthy")
        return client.change_resource_record_sets(HostedZoneId=config["zone_id"], ChangeBatch={"Changes": batch})
    return {"changes": batch, "executed": False}


def verify_distribution(rows, expected, *, minimum, tolerance):
    actual = distribution(rows, set(expected), minimum=minimum)
    if not 0 <= tolerance <= 1 or abs(sum(expected.values()) - 1.0) > 1e-8:
        raise ValueError("compare against an approved measured share envelope")
    if any(abs(actual[key] - expected[key]) > tolerance for key in expected):
        raise ValueError("observed HTTP distribution differs from calibrated envelope")
    return actual

