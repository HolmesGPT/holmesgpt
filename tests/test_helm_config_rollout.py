"""Pods are replaced when configuration they read only at startup changes.

Kubernetes replaces a Deployment's pods only when the pod template changes, so each
check changes one input and compares the rendered pod templates. Secrets are read by
the chart through Helm's `lookup`, which a small stand-in for the Kubernetes API answers.
"""

import json
import subprocess
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Dict, Iterator, Set, Tuple

import pytest
import yaml

HELM_DIR = Path(__file__).resolve().parents[1] / "helm" / "holmes"


def secret_env(name: str) -> dict:
    return {"name": f"FROM_{name.upper().replace('-', '_')}", "valueFrom": {"secretKeyRef": {"name": name, "key": "k"}}}


VALUES = {
    "apiAuth": {"existingSecret": "api-key"},
    "additionalEnvVars": [secret_env("holmes-env")],
    "additional_env_vars": [secret_env("holmes-legacy-env")],
    "additional_env_froms": [{"secretRef": {"name": "holmes-env-from"}}, {"configMapRef": {"name": "a-configmap"}}],
    "extraEnvVarsSecrets": ["holmes-extra-env"],
    "additionalVolumes": [
        {"name": "a", "secret": {"secretName": "holmes-volume"}},
        {"name": "b", "projected": {"sources": [{"secret": {"name": "holmes-projected-volume"}}]}},
    ],
    "initContainers": [{"name": "init", "image": "init", "env": [secret_env("holmes-init-env")]}],
    "tls": {"enabled": True, "secretName": "holmes-tls", "keyfilePasswordSecretKey": "password"},
    "operator": {"enabled": True, "additionalEnvVars": [secret_env("operator-env")]},
    "mcpAddons": {
        "aws": {"enabled": True, "additionalEnvVars": [secret_env("aws-env")]},
        "azure": {
            "enabled": True,
            "secretName": "",  # the Deployment then reads "azure-mcp-creds"
            "config": {"authMethod": "service-principal", "namespace": "azure-ns"},
        },
        "gcp": {"enabled": True, "serviceAccountKey": {"secretName": "gcp-key"}},
        "github": {
            "enabled": True,
            "auth": {"secretName": "github-pat"},
            "config": {"customCACert": {"enabled": True, "secretName": "github-ca"}},
        },
        "gitlabMcp": {
            "enabled": True,
            "auth": {"secretName": "gitlab-token"},
            "config": {"apiUrl": "https://gitlab.example.com/api/v4", "caCert": {"secretName": "gitlab-ca"}},
        },
        "sentry": {"enabled": True, "auth": {"secretName": "sentry-token"}},
        "prefect": {
            "enabled": True,
            "auth": {"secretName": "prefect-key"},
            "config": {"apiUrl": "https://prefect.example.com/api"},
        },
        "kubernetes": {"enabled": True, "config": {"configSecret": {"secretName": "k8s-config"}}},
        "kubernetesRemediation": {"enabled": True, "additionalEnvVars": [secret_env("remediation-env")]},
        "confluenceMcp": {
            "enabled": True,
            "auth": {"secretName": "confluence-login"},
            "config": {"url": "https://example.atlassian.net"},
        },
        "auth": {"existingSecret": "mcp-token"},
    },
}
# Setups that cannot be combined with VALUES.
GITHUB_APP = {"mcpAddons": {"github": {"enabled": True, "auth": {"githubApp": {"secretName": "github-app"}}}}}
KUBECONFIG = {
    "toolsets": {"bash": {"enabled": False}},
    "mcpAddons": {
        "kubernetes": {
            "enabled": True,
            "config": {"kubeconfig": {"secretName": "kubeconfig"}, "configSecret": {"secretName": "k8s-config"}},
        }
    },
}
TLS_CLIENT_CA = {"tls": {"enabled": True, "secretName": "holmes-tls", "caCertsSecretKey": "ca.crt"}}
# The MCP token has an annotation of its own, and the robusta chart creates the other one.
HANDLED_ELSEWHERE = {"mcp-token", "robusta-playbooks-config-secret"}


# What the chart renders, by API group version. Helm looks every kind up in the cluster.
KINDS = {
    "v1": ["Secret", "ConfigMap", "Service", "ServiceAccount"],
    "apps/v1": ["Deployment"],
    "batch/v1": ["Job"],
    "networking.k8s.io/v1": ["NetworkPolicy"],
    "rbac.authorization.k8s.io/v1": ["Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding"],
}


class FakeKubernetes(BaseHTTPRequestHandler):
    """Serves the Secrets in `versions`, a map of (namespace, name) to resourceVersion."""

    versions: Dict[Tuple[str, str], str]

    def do_GET(self):
        path = self.path.split("?")[0].strip("/").split("/")
        body: dict = {"kind": "Status", "apiVersion": "v1", "status": "Failure", "reason": "NotFound", "code": 404}
        if path == ["version"]:
            body = {"major": "1", "minor": "33", "gitVersion": "v1.33.0"}
        elif path == ["api"]:
            body = {"kind": "APIVersions", "versions": ["v1"]}
        elif path == ["apis"]:
            body = {"kind": "APIGroupList", "apiVersion": "v1", "groups": []}
            for group_version in KINDS.keys() - {"v1"}:
                version = {"groupVersion": group_version, "version": "v1"}
                group = {"name": group_version.split("/")[0], "versions": [version], "preferredVersion": version}
                body["groups"].append(group)
        elif (group_version := "/".join(path[1:])) in KINDS:
            resources = [
                {
                    "name": "networkpolicies" if kind == "NetworkPolicy" else f"{kind.lower()}s",
                    "singularName": kind.lower(),
                    "namespaced": not kind.startswith("Cluster"),
                    "kind": kind,
                    "verbs": ["get"],
                }
                for kind in KINDS[group_version]
            ]
            body = {"kind": "APIResourceList", "groupVersion": group_version, "resources": resources}
        elif len(path) == 6 and path[4] == "secrets" and (path[3], path[5]) in self.versions:
            metadata = {
                "name": path[5],
                "namespace": path[3],
                "resourceVersion": self.versions[(path[3], path[5])],
            }
            body = {"kind": "Secret", "apiVersion": "v1", "metadata": metadata, "data": {}}
        payload = json.dumps(body).encode()
        self.send_response(body.get("code", 200))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        pass


@contextmanager
def cluster(tmp_path: Path, versions: Dict[Tuple[str, str], str]) -> Iterator[Path]:
    """A kubeconfig for a cluster holding these Secrets."""
    handler = type("Handler", (FakeKubernetes,), {"versions": versions})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    port = server.server_address[1]
    kubeconfig = tmp_path / f"kubeconfig-{port}"
    kubeconfig.write_text(
        yaml.safe_dump(
            {
                "apiVersion": "v1",
                "kind": "Config",
                "clusters": [{"name": "c", "cluster": {"server": f"http://127.0.0.1:{port}"}}],
                "users": [{"name": "u", "user": {}}],
                "contexts": [{"name": "x", "context": {"cluster": "c", "user": "u"}}],
                "current-context": "x",
            }
        )
    )
    try:
        yield kubeconfig
    finally:
        server.shutdown()
        server.server_close()


def pod_templates(values: dict, *args: str) -> Dict[Tuple[str, str], dict]:
    """The pod template of every Deployment the chart renders, by (namespace, name)."""
    result = subprocess.run(
        ["helm", "template", "rel", str(HELM_DIR), "-n", "ns1", "-f", "-", *args],
        input=yaml.safe_dump(values),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return {
        (d["metadata"]["namespace"], d["metadata"]["name"]): d["spec"]["template"]
        for d in yaml.load_all(result.stdout, Loader=yaml.CSafeLoader)
        if d and d["kind"] == "Deployment"
    }


def secrets_read_at_startup(template: dict) -> Set[str]:
    """Secrets a pod uses as env vars or files, except the TLS certificate and key the server reloads."""
    spec = template["spec"]
    names = set()
    for volume in spec.get("volumes", []):
        secret = volume.get("secret", {})
        if volume["name"] != "holmes-tls" or {i["key"] for i in secret["items"]} != {"tls.crt", "tls.key"}:
            names.add(secret.get("secretName"))
        for source in volume.get("projected", {}).get("sources", []):
            names.add(source.get("secret", {}).get("name"))
    for container in spec["containers"] + spec.get("initContainers", []):
        for env in container.get("env", []):
            names.add(env.get("valueFrom", {}).get("secretKeyRef", {}).get("name"))
        for source in container.get("envFrom", []):
            names.add(source.get("secretRef", {}).get("name"))
    return names - {None}


@pytest.mark.parametrize("values", [VALUES, GITHUB_APP, KUBECONFIG, TLS_CLIENT_CA], ids=["all", "github-app", "kubeconfig", "tls-client-ca"])
def test_changed_secret_replaces_only_the_pods_reading_it(values, tmp_path):
    readers = defaultdict(set)
    for deployment, template in pod_templates(values).items():
        for name in secrets_read_at_startup(template):
            readers[(deployment[0], name)].add(deployment)
    # "rel-" is the prefix of the Secrets this chart creates.
    readers = {s: d for s, d in readers.items() if not s[1].startswith("rel-") and s[1] not in HANDLED_ELSEWHERE}
    assert readers

    def render(changed=None):
        versions = {secret: "2" if secret == changed else "1" for secret in readers}
        with cluster(tmp_path, versions) as kubeconfig:
            return pod_templates(values, "--dry-run=server", "--disable-openapi-validation", "--kubeconfig", str(kubeconfig))

    before = render()
    assert render() == before
    with ThreadPoolExecutor() as pool:
        renders = dict(zip(readers, pool.map(render, readers)))
    replaced = {secret: {d for d in after if after[d] != before[d]} for secret, after in renders.items()}
    assert replaced == readers


@pytest.mark.parametrize("tls", [None, {"enabled": True, "secretName": "unused"}], ids=["no-tls", "tls"])
def test_other_secrets_leave_the_pods_alone(tls, tmp_path):
    values = {
        "tls": tls,
        "apiAuth": {"existingSecret": "unused"},
        "additionalEnvVars": [{"name": "HOLMES_API_KEY", "value": "mine"}],
        "operator": {"enabled": True},
        "mcpAddons": {
            "azure": {"enabled": True, "secretName": "unused"},
            "github": {
                "enabled": True,
                "auth": {"secretName": "github-pat"},
                "config": {"customCACert": {"enabled": False, "secretName": "unused"}},
            },
        },
    }
    with cluster(tmp_path, {("ns1", "unused"): "1"}) as kubeconfig:
        templates = pod_templates(values, "--dry-run=server", "--disable-openapi-validation", "--kubeconfig", str(kubeconfig))
    assert not [d for d, t in templates.items() if "checksum/secrets" in t["metadata"].get("annotations", {})]


HOLMES = ("ns1", "rel-holmes")


@pytest.mark.parametrize("field", ["role_arn", "region", "credential_source"])
def test_changed_aws_account_replaces_the_holmes_pod(field):
    def values(value):
        account = {"account_id": "111111111111", "role_arn": "arn:aws:iam::111111111111:role/a", field: value}
        multi_account = {"enabled": True, "profiles": {"dev": account}}
        return {"mcpAddons": {"aws": {"enabled": True, "hosted": {"enabled": True}, "multiAccount": multi_account}}}

    assert pod_templates(values("one"))[HOLMES] != pod_templates(values("two"))[HOLMES]


@pytest.mark.parametrize("created", [True, False])
def test_changed_role_replaces_the_holmes_pod_when_the_chart_creates_its_service_account(created):
    def values(role):
        annotations = {"eks.amazonaws.com/role-arn": role}
        return {"createServiceAccount": created, "serviceAccount": {"annotations": annotations}}

    replaced = pod_templates(values("one"))[HOLMES] != pod_templates(values("two"))[HOLMES]
    assert replaced == created
