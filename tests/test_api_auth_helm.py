"""Default basic auth for the Holmes API: generated Secret and its wiring."""

import subprocess
from pathlib import Path
from typing import List, Optional

import yaml

HELM_DIR = Path(__file__).resolve().parents[1] / "helm" / "holmes"
RELEASE = "rel"
SECRET_NAME = f"{RELEASE}-holmes-api-auth"
AUTH_ENV_NAMES = ("HOLMES_API_USERNAME", "HOLMES_API_PASSWORD")


def render(*sets: str) -> List[dict]:
    cmd = ["helm", "template", RELEASE, str(HELM_DIR), "-n", "ns1", "--set", "operator.enabled=true"]
    for s in sets:
        cmd += ["--set", s]
    return [d for d in yaml.safe_load_all(subprocess.check_output(cmd, text=True)) if d]


def find(docs: List[dict], kind: str, name: str) -> Optional[dict]:
    return next((d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name), None)


def env_secret_refs(deployment: dict) -> dict:
    env = deployment["spec"]["template"]["spec"]["containers"][0]["env"]
    return {e["name"]: e["valueFrom"]["secretKeyRef"] for e in env if e["name"] in AUTH_ENV_NAMES}


def test_secret_is_generated_by_default():
    secret = find(render(), "Secret", SECRET_NAME)
    assert secret["data"]["username"] == "aG9sbWVzX2FkbWlu"  # holmes_admin
    assert len(secret["data"]["password"]) > 0


def test_holmes_and_operator_read_the_secret():
    docs = render()
    expected = {
        "HOLMES_API_USERNAME": {"name": SECRET_NAME, "key": "username"},
        "HOLMES_API_PASSWORD": {"name": SECRET_NAME, "key": "password"},
    }
    assert env_secret_refs(find(docs, "Deployment", f"{RELEASE}-holmes")) == expected
    assert env_secret_refs(find(docs, "Deployment", f"{RELEASE}-operator")) == expected


def test_password_value_is_used():
    secret = find(render("apiAuth.password=s3cret"), "Secret", SECRET_NAME)
    assert secret["data"]["password"] == "czNjcmV0"


def test_existing_secret_is_used_and_nothing_is_generated():
    docs = render("apiAuth.existingSecret=my-auth")
    assert find(docs, "Secret", SECRET_NAME) is None
    refs = env_secret_refs(find(docs, "Deployment", f"{RELEASE}-holmes"))
    assert {ref["name"] for ref in refs.values()} == {"my-auth"}


def test_disabled_renders_no_secret_or_env():
    docs = render("apiAuth.enabled=false")
    assert find(docs, "Secret", SECRET_NAME) is None
    assert env_secret_refs(find(docs, "Deployment", f"{RELEASE}-holmes")) == {}
    assert env_secret_refs(find(docs, "Deployment", f"{RELEASE}-operator")) == {}
