"""Pure manifests and read-side checks for private Argo CD targets."""
from base64 import b64decode
import ipaddress
import json

from .clients import https_origin
from .github import FORK_CONFIG_URL

REGIONS = {"singapore": "ap-southeast-1", "mumbai": "ap-south-1", "tokyo": "ap-northeast-1"}


def project(repository, targets, namespaces):
    if not isinstance(repository, str) or repository.casefold() != FORK_CONFIG_URL.casefold():
        raise ValueError("Argo source must be the approved personal config fork")
    if set(targets) != set(REGIONS) or not namespaces or any("*" in namespace for namespace in namespaces):
        raise ValueError("explicit namespaces and all three private targets are required")
    destinations = [https_origin(url, private=True) for url in targets.values()]
    if len(set(destinations)) != len(REGIONS):
        raise ValueError("cluster API endpoints must be unique")
    return {"apiVersion": "argoproj.io/v1alpha1", "kind": "AppProject",
            "metadata": {"name": "nt548-regional", "namespace": "argocd"},
            "spec": {"sourceRepos": [FORK_CONFIG_URL], "destinations": [
                {"server": url, "namespace": namespace} for url in destinations for namespace in sorted(namespaces)
            ], "clusterResourceWhitelist": [],
                "namespaceResourceWhitelist": [{"group": "apps", "kind": "Deployment"},
                                               {"group": "", "kind": "Service"}, {"group": "networking.k8s.io", "kind": "Ingress"}]}}


def cluster_secret(cluster, url, *, ca_data, token, namespaces):
    target = https_origin(url, private=True)
    if (cluster not in REGIONS or not token or not namespaces or any("*" in item for item in namespaces)
            or not b64decode(ca_data, validate=True).startswith(b"-----BEGIN CERTIFICATE-----")):
        raise ValueError("scoped cluster access with explicit CA is required")
    return {"apiVersion": "v1", "kind": "Secret", "metadata": {
        "name": "nt548-" + cluster, "namespace": "argocd",
        "labels": {"argocd.argoproj.io/secret-type": "cluster", "platform.nt548/cluster-id": cluster,
                   "platform.nt548/aws-region": REGIONS[cluster]},
    }, "stringData": {"name": cluster, "server": target, "namespaces": ",".join(sorted(namespaces)),
                      "clusterResources": "false", "project": "nt548-regional",
                      "config": json.dumps({"bearerToken": token, "tlsClientConfig": {"caData": ca_data, "insecure": False}})}}


def synced(kube, *, cluster, service, revision, destination, plan_id):
    resource = kube.request(f"/apis/argoproj.io/v1alpha1/namespaces/argocd/applications/{cluster}-{service}")
    spec, status = resource["spec"], resource["status"]
    if (spec["project"] != "nt548-regional" or spec["destination"]["server"] != destination
            or spec["destination"]["namespace"] != service or status["sync"]["revision"] != revision
            or status["sync"]["status"] != "Synced" or status["health"]["status"] != "Healthy"
            or status.get("operationState", {}).get("phase") != "Succeeded"
            or plan_id not in spec["source"]["helm"]["values"]):
        raise ValueError("Argo status does not match the approved release")
    return resource["metadata"]["uid"]


def regional_access(namespaces):
    if not namespaces or any(not n or len(n) > 40 or "*" in n for n in namespaces):
        raise ValueError("explicit service namespaces are required")
    subject = {"kind": "ServiceAccount", "namespace": "argocd", "name": "nt548-sync"}
    resources = [{"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {
        "namespace": "argocd", "name": "nt548-sync"}, "automountServiceAccountToken": False}]
    for namespace in sorted(set(namespaces)):
        resources.append({"apiVersion": "v1", "kind": "Namespace", "metadata": {
            "name": namespace, "labels": {"platform/guardrails": "enforced"}}})
        for kind in ("Role", "RoleBinding"):
            doc = {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": kind,
                   "metadata": {"namespace": namespace, "name": "nt548-sync"}}
            if kind == "Role":
                write = ["get", "list", "watch", "create", "patch", "update", "delete"]
                doc["rules"] = [
                    {"apiGroups": ["apps"], "resources": ["deployments"], "verbs": write},
                    {"apiGroups": ["apps"], "resources": ["replicasets"], "verbs": ["get", "list", "watch"]},
                    {"apiGroups": [""], "resources": ["services"], "verbs": write},
                    {"apiGroups": [""], "resources": ["pods", "events", "endpoints"], "verbs": ["get", "list", "watch"]},
                    {"apiGroups": ["networking.k8s.io"], "resources": ["ingresses"], "verbs": write},
                    {"apiGroups": ["discovery.k8s.io"], "resources": ["endpointslices"], "verbs": ["get", "list", "watch"]},
                ]
            else:
                doc["subjects"] = [subject]
                doc["roleRef"] = {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "nt548-sync"}
            resources.append(doc)
    return {"apiVersion": "v1", "kind": "List", "items": resources}

