"""Rendering checks for the GCP MCP add-on's Helm templates."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

HELM_DIR = Path(__file__).resolve().parents[1] / "helm" / "holmes"
METADATA_SERVER_RULE = {
    "to": [{"ipBlock": {"cidr": "169.254.169.254/32"}}],
    "ports": [{"protocol": "TCP", "port": 80}, {"protocol": "TCP", "port": 8080}],
}


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
@pytest.mark.parametrize(
    "gcp_values, has_rule",
    [
        pytest.param(
            {
                "serviceAccount": {
                    "annotations": {
                        "iam.gke.io/gcp-service-account": "holmes@example.iam.gserviceaccount.com"
                    }
                }
            },
            True,
            id="annotation",
        ),
        pytest.param({"workloadIdentity": {"enabled": True}}, True, id="flag"),
        pytest.param({}, False, id="neither"),
        pytest.param(
            {
                "serviceAccountKey": {"secretName": "gcp-sa-key"},
                "workloadIdentity": {"enabled": True},
            },
            False,
            id="key-secret",
        ),
    ],
)
def test_metadata_server_egress(gcp_values, has_rule):
    values = {"mcpAddons": {"gcp": {"enabled": True, **gcp_values}}}
    rendered = subprocess.run(
        [
            "helm",
            "template",
            "t",
            str(HELM_DIR),
            "--show-only",
            "templates/mcp-servers/gcp/networkpolicy.yaml",
            "--values",
            "-",
        ],
        input=yaml.safe_dump(values),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    egress = yaml.safe_load(rendered)["spec"]["egress"]
    assert (METADATA_SERVER_RULE in egress) is has_rule
