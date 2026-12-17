"""Read-only AWS, Kubernetes and Prometheus adapters with conservative normalization."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import json
import re

from .clients import APIError

from .evidence import utc


def amount(raw):
    value = Decimal(str(raw))
    if not value.is_finite() or value < 0:
        raise ValueError("invalid quantitative evidence")
    return value


def micros(usd):
    return int((amount(usd) * 1_000_000).to_integral_value(rounding=ROUND_CEILING))


def pages(client, operation, **kwargs):
    yield from client.get_paginator(operation).paginate(**kwargs)


def prices(client, items, now):
    rates = {}
    for name, spec in sorted(items.items()):
        filters = spec["filters"]
        if not filters:
            raise ValueError("AWS price lookup needs explicit product attributes")
        products = []
        for page in pages(client, "get_products", ServiceCode=spec["service"],
                          Filters=[{"Type": "TERM_MATCH", "Field": k, "Value": v} for k, v in filters.items()]):
            products.extend(json.loads(raw) for raw in page["PriceList"])
        matches = []
        for doc in products:
            product = doc["product"]
            if (product["sku"] != spec["sku"]
                    or any(product["attributes"].get(key) != value for key, value in spec["filters"].items())):
                continue
            for offer in doc["terms"]["OnDemand"].values():
                if utc(offer["effectiveDate"]) > now:
                    continue
                for dimension in offer["priceDimensions"].values():
                    if dimension["unit"] == spec["unit"] and dimension["rateCode"] == spec["rate_code"]:
                        end = dimension["endRange"]
                        matches.append({"sku": spec["sku"], "unit": spec["unit"], "currency": "USD",
                                        "usd": str(amount(dimension["pricePerUnit"]["USD"])),
                                        "effective": offer["effectiveDate"], "rate_code": spec["rate_code"],
                                        "begin": str(amount(dimension["beginRange"])), "end": end,
                                        "filters": spec["filters"]})
        if len(matches) != 1:
            raise ValueError(f"missing or ambiguous AWS rate: {name}")
        rates[name] = matches[0]
    return rates


def quote(rates, charges):
    if not charges:
        raise ValueError("empty cost ledger")
    total = Decimal(0)
    for name, quantity in charges.items():
        if name not in rates:
            raise ValueError("unpriced charge")
        rate, units = rates[name], amount(quantity)
        # Each quantity is allocated to a configured Price List dimension, in that dimension's unit.
        if units and rate["end"] != "Inf" and units > amount(rate["end"]) - amount(rate["begin"]):
            raise ValueError("quantity outside the approved AWS tier")
        total += amount(rate["usd"]) * units
    return micros(total)


def ec2_quota(ec2, quotas, terraform, *, reserved_vcpu):
    aws_region = terraform["aws_region"]
    if ec2.meta.region_name != aws_region or quotas.meta.region_name != aws_region:
        raise ValueError("AWS client and Terraform region disagree")
    actual = {}
    for page in pages(ec2, "describe_instances", Filters=[
        {"Name": "instance-state-name", "Values": ["pending", "running", "stopping"]},
    ]):
        for reservation in page["Reservations"]:
            for row in reservation["Instances"]:
                instance = row["InstanceId"]
                if instance in actual:
                    raise ValueError("duplicate EC2 instance")
                actual[instance] = row
    worker_type = terraform["worker_type"]
    types = sorted({worker_type} | {row["InstanceType"] for row in actual.values()})
    vcpus = {}
    for offset in range(0, len(types), 100):
        reply = ec2.describe_instance_types(InstanceTypes=types[offset:offset + 100])
        vcpus.update({typ["InstanceType"]: typ["VCpuInfo"]["DefaultVCpus"] for typ in reply["InstanceTypes"]})
    quota = quotas.get_service_quota(ServiceCode="ec2", QuotaCode="L-1216C47A")["Quota"]
    if quota["QuotaCode"] != "L-1216C47A" or quota.get("GlobalQuota", False):
        raise ValueError("wrong regional quota")
    owned = {}
    for key, node in terraform["nodes"].items():
        obj = actual.get(node["instance_id"], {})
        tags = {tag["Key"]: tag["Value"] for tag in obj.get("Tags", [])}
        if (node["instance_id"] in owned or obj.get("State", {}).get("Name") != "running"
                or obj.get("InstanceType") != node["instance_type"] or obj.get("PrivateIpAddress") != node["private_ip"]
                or obj.get("Placement", {}).get("AvailabilityZone") != node["availability_zone"]
                or obj.get("InstanceLifecycle") is not None or tags.get("Project") != "NT548"
                or tags.get("Cluster") != terraform["cluster_id"] or tags.get("Name") != key
                or tags.get("Role") != node["role"]):
            raise ValueError("EC2 ownership, readiness or Terraform identity mismatch")
        owned[node["instance_id"]] = key
    # Conservatively count all other non-Spot instances against Standard.
    used = sum(vcpus[row["InstanceType"]] for row in actual.values() if row.get("InstanceLifecycle") != "spot")
    worker_usage = sum(vcpus[node["instance_type"]] for node in terraform["nodes"].values() if node["role"] == "worker")
    value = int(amount(quota["Value"]))
    return {"aws_region": aws_region, "quota_vcpu": value, "used_vcpu": used,
            "headroom_vcpu": value - used - reserved_vcpu, "other_vcpu": used - worker_usage,
            "reserved_vcpu": reserved_vcpu, "worker_vcpu": vcpus[worker_type],
            "owned_instances": owned, "quota_code": "L-1216C47A"}


def incurred_cost(client, *, start, end, tag, value):
    query = dict(TimePeriod={"Start": start, "End": end}, Granularity="DAILY", Metrics=["UnblendedCost"],
                 Filter={"Tags": {"Key": tag, "Values": [value]}},
                 GroupBy=[{"Type": "DIMENSION", "Key": "REGION"}])
    intervals = []
    for _ in range(100):
        result = client.get_cost_and_usage(**query)
        intervals.extend(result["ResultsByTime"])
        if not result.get("NextPageToken"):
            return intervals
        query["NextPageToken"] = result["NextPageToken"]
    raise ValueError("Cost Explorer pagination bound exceeded")


def quantity(raw, resource, *, allocatable=False):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([a-zA-Z]*)", raw)
    if match is None:
        raise ValueError("unsupported Kubernetes resource quantity")
    value, suffix = match.groups()
    scales = ({"": 1000, "m": 1, "u": Decimal("0.001"), "n": Decimal("0.000001")}
              if resource == "cpu" else {"": 1, "m": Decimal("0.001"), "k": 1000, "M": 10**6,
                                        "G": 10**9, "Ki": 1024, "Mi": 1048576, "Gi": 1073741824, "Ti": 2**40})
    if suffix not in scales:
        raise ValueError("unsupported Kubernetes resource unit")
    multiplier = scales[suffix]
    if resource != "cpu":
        multiplier = Decimal(multiplier) / 1048576
    return int((amount(value) * multiplier).to_integral_value(rounding=ROUND_FLOOR if allocatable else ROUND_CEILING))


def pod_request(pod, resource):
    def units(resources):
        return quantity(resources.get(resource, "0"), resource)

    def request(container):
        return units(container.get("resources", {}).get("requests", {}))

    sidecars = peak = 0
    for container in pod.get("initContainers", []):
        if container.get("restartPolicy") == "Always":
            sidecars += request(container)
            peak = max(peak, sidecars)
        else:
            peak = max(peak, sidecars + request(container))
    running = sidecars + sum(map(request, pod["containers"]))
    return max(peak, running, units(pod.get("resources", {}).get("requests", {}))) + units(pod.get("overhead", {}))


def kube_list(client, path):
    token = ""
    seen = set()
    for _ in range(100):
        page = client.request(path, query={"limit": 500, **({"continue": token} if token else {})})
        yield from page["items"]
        token = page["metadata"].get("continue")
        if not token:
            return
        if token in seen:
            break
        seen.add(token)
    raise ValueError("Kubernetes pagination bound exceeded")


def kube_capacity(client, terraform, *, reserve_mcpu, reserve_mib, reserve_slots, removable):
    cluster = terraform["cluster_id"]
    nodes = {n["metadata"]["name"]: n for n in kube_list(client, "/api/v1/nodes")}
    if set(nodes) != set(terraform["nodes"]):
        raise ValueError("Kubernetes and Terraform node inventory differ")
    usage = {name: [reserve_mcpu, reserve_mib, reserve_slots] for name in nodes}
    for pod in kube_list(client, "/api/v1/pods"):
        spec = pod["spec"]
        node = spec.get("nodeName")
        if pod.get("status", {}).get("phase") in {"Failed", "Succeeded"} or not node:
            continue
        if node not in usage:
            raise ValueError("pod assigned to an unknown node")
        for index, delta in enumerate((pod_request(spec, "cpu"), pod_request(spec, "memory"), 1)):
            usage[node][index] += delta
    capacity = []
    for key, record in terraform["nodes"].items():
        node = nodes[key]
        labels = node["metadata"]["labels"]
        provider = f'aws:///{record["availability_zone"]}/{record["instance_id"]}'
        if (not node["metadata"].get("uid") or node["spec"]["providerID"] != provider
                or labels.get("topology.kubernetes.io/region") != terraform["aws_region"]
                or labels.get("platform.nt548/cluster-id") != cluster
                or labels.get("topology.kubernetes.io/zone") != record["availability_zone"]):
            raise ValueError("Kubernetes cluster identity mismatch")
        if record["role"] != "worker":
            continue
        if any(labels.get(k) != v for k, v in terraform["worker_selector"].items()):
            raise ValueError("worker pool label mismatch")
        ready = (any(c["type"] == "Ready" and c["status"] == "True" for c in node["status"]["conditions"])
                 and not node["spec"].get("unschedulable")
                 and not any(t["effect"] in {"NoSchedule", "NoExecute"} for t in node["spec"].get("taints", [])))
        alloc = node["status"]["allocatable"]
        cpu = quantity(alloc["cpu"], "cpu", allocatable=True)
        mem = quantity(alloc["memory"], "memory", allocatable=True)
        slots = int(alloc["pods"])
        reserved = usage[key]
        if any(used > maximum for used, maximum in zip(reserved, (cpu, mem, slots))):
            raise ValueError("current requests exceed allocatable resources")
        capacity.append({"node_id": key, "existing": True, "ready": ready,
                         "removable": key in removable and not record["protected"],
                         "cpu_mcpu": cpu, "memory_mib": mem, "pod_slots": slots,
                         "reserved_cpu_mcpu": reserved[0], "reserved_memory_mib": reserved[1],
                         "reserved_pod_slots": reserved[2]})
    return sorted(capacity, key=lambda node: node["node_id"])


def deployment_replicas(client, service_id):
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", service_id):
        raise ValueError("invalid service identity")
    try:
        state = client.request(f"/apis/apps/v1/namespaces/{service_id}/deployments/{service_id}")
    except APIError as error:
        if error.status == 404:
            return 0
        raise
    if state["metadata"].get("deletionTimestamp") or type(state["spec"]["replicas"]) is not int:
        raise ValueError("invalid current deployment state")
    return int(amount(state["spec"]["replicas"]))


def prometheus(client, expressions, now, *, max_age_seconds=60):
    readings = {}
    for name, query in expressions.items():
        response = client.request("/api/v1/query", query={"query": query, "time": now.timestamp()})
        if response["status"] != "success" or response.get("warnings") or response["data"]["resultType"] != "vector":
            raise ValueError("Prometheus returned an incomplete query")
        series = response["data"]["result"]
        if len(series) != 1:
            raise ValueError(f"missing or ambiguous Prometheus series: {name}")
        timestamp, value = series[0]["value"]
        when = datetime.fromtimestamp(timestamp, timezone.utc)
        if not now - timedelta(seconds=max_age_seconds) <= when <= now:
            raise ValueError("stale Prometheus result")
        readings[name] = {"value": str(amount(value)), "labels": series[0]["metric"],
                          "timestamp": when.isoformat(), "query": query}
    return readings

