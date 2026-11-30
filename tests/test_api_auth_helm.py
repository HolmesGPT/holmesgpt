"""Default API key for the Holmes API: generated Secret and its wiring."""

import subprocess
from pathlib import Path
from typing import List, Optional

import yaml

HELM_DIR = Path(__file__).resolve().parents[1] / "helm" / "holmes"
RELEASE = "rel"
SECRET_NAME = f"{RELEASE}-holmes-api-auth"
USER_KEY_ENV = ["additionalEnvVars[0].name=HOLMES_API_KEY", "additionalEnvVars[0].value=mine"]


def render(*sets: str) -> List[dict]:
    cmd = ["helm", "template", RELEASE, str(HELM_DIR), "-n", "ns1", "--set", "operator.enabled=true"]
    for s in sets:
        cmd += ["--set", s]
    return [d for d in yaml.safe_load_all(subprocess.check_output(cmd, text=True)) if d]


def find(docs: List[dict], kind: str, name: str) -> Optional[dict]:
    return next((d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name), None)


def api_key_env(deployment: dict) -> List[dict]:
    env = deployment["spec"]["template"]["spec"]["containers"][0]["env"]
    return [e for e in env if e["name"] == "HOLMES_API_KEY"]


def test_secret_is_generated_by_default():
    secret = find(render(), "Secret", SECRET_NAME)
    assert len(secret["data"]["apiKey"]) > 0


def test_holmes_and_operator_read_the_secret():
    docs = render()
    expected = [{"name": "HOLMES_API_KEY", "valueFrom": {"secretKeyRef": {"name": SECRET_NAME, "key": "apiKey"}}}]
    assert api_key_env(find(docs, "Deployment", f"{RELEASE}-holmes")) == expected
    assert api_key_env(find(docs, "Deployment", f"{RELEASE}-operator")) == expected


def test_api_key_value_is_used():
    secret = find(render("apiAuth.apiKey=s3cret"), "Secret", SECRET_NAME)
    assert secret["data"]["apiKey"] == "czNjcmV0"


def test_existing_secret_is_used_and_nothing_is_generated():
    docs = render("apiAuth.existingSecret=my-auth")
    assert find(docs, "Secret", SECRET_NAME) is None
    env = api_key_env(find(docs, "Deployment", f"{RELEASE}-holmes"))
    assert env[0]["valueFrom"]["secretKeyRef"]["name"] == "my-auth"


def test_disabled_renders_no_secret_or_env():
    docs = render("apiAuth.enabled=false")
    assert find(docs, "Secret", SECRET_NAME) is None
    assert api_key_env(find(docs, "Deployment", f"{RELEASE}-holmes")) == []
    assert api_key_env(find(docs, "Deployment", f"{RELEASE}-operator")) == []


def test_key_already_set_in_env_vars_is_kept_and_nothing_is_generated():
    docs = render(*USER_KEY_ENV)
    assert find(docs, "Secret", SECRET_NAME) is None
    assert api_key_env(find(docs, "Deployment", f"{RELEASE}-holmes")) == [{"name": "HOLMES_API_KEY", "value": "mine"}]


def test_key_set_in_the_legacy_env_vars_list_also_turns_generation_off():
    docs = render("additional_env_vars[0].name=HOLMES_API_KEY", "additional_env_vars[0].value=mine")
    assert find(docs, "Secret", SECRET_NAME) is None


def test_similarly_named_env_var_does_not_turn_generation_off():
    docs = render("additionalEnvVars[0].name=HOLMES_API_KEY_HINT", "additionalEnvVars[0].value=x")
    assert find(docs, "Secret", SECRET_NAME) is not None
