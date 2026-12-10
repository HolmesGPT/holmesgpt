"""Crossplane v2 XRs and managed resources can be namespaced.

Renders the crossplane/core commands the way ``YAMLTool`` does and checks
that a namespace is passed through when given and that listing falls back to
all namespaces when it is not. Without this, a namespaced resource reads as
NotFound and its events as empty.
"""

import os

import pytest
from jinja2 import Template

from holmes.plugins.toolsets import load_toolsets_from_file

CROSSPLANE_YAML = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))),
    "holmes",
    "plugins",
    "toolsets",
    "crossplane.yaml",
)


def _tools():
    toolsets = load_toolsets_from_file(CROSSPLANE_YAML, strict_check=False)
    return {tool.name: tool for toolset in toolsets for tool in toolset.tools}


TOOLS = _tools()


def _render(tool_name, params):
    tool = TOOLS[tool_name]
    template_str = tool.command if tool.command is not None else tool.script
    return Template(template_str).render(tool._build_context(params))


NAMED = {
    "crossplane_get_composite_resource": {"xr_kind": "xdatabases", "xr_name": "my-db"},
    "crossplane_get_managed_resource": {
        "resource_kind": "instances.sql.example.io",
        "resource_name": "my-db-abc12",
    },
}

LISTING = {
    "crossplane_list_managed_resources": {"resource_kind": "instances.sql.example.io"},
    "crossplane_get_resource_events": {"resource_name": "my-db-abc12"},
    "crossplane_list_managed_by_composite": {"composite_name": "my-db"},
}


@pytest.mark.parametrize("tool_name", [*NAMED, *LISTING])
def test_namespace_is_optional(tool_name):
    assert TOOLS[tool_name].parameters["namespace"].required is False


@pytest.mark.parametrize("tool_name,params", [*NAMED.items(), *LISTING.items()])
def test_given_namespace_is_passed(tool_name, params):
    rendered = _render(tool_name, {**params, "namespace": "team-a"})
    assert "-n team-a" in rendered
    assert " -A " not in rendered


@pytest.mark.parametrize("tool_name,params", NAMED.items())
def test_named_get_without_namespace_has_no_namespace_flag(tool_name, params):
    rendered = _render(tool_name, params)
    get_line = next(
        line
        for line in rendered.splitlines()
        if "kubectl get " in line and "events" not in line
    )
    assert " -n " not in get_line
    # `namespace` is also a Jinja2 global; an unguarded `{% if namespace %}` renders the class.
    assert "jinja2" not in rendered


@pytest.mark.parametrize("tool_name,params", LISTING.items())
def test_listing_without_namespace_spans_all_namespaces(tool_name, params):
    rendered = _render(tool_name, params)
    assert " -A " in rendered
    assert " -n " not in rendered


def test_managed_resource_events_follow_the_namespace():
    params = NAMED["crossplane_get_managed_resource"]
    with_ns = _render(
        "crossplane_get_managed_resource", {**params, "namespace": "team-a"}
    )
    without = _render("crossplane_get_managed_resource", params)
    assert "kubectl get events -n team-a " in with_ns
    assert "kubectl get events -A " in without


def test_list_managed_by_composite_scopes_to_the_xr_namespace():
    # The composite label carries only the XR name, so same-named XRs in two
    # namespaces share it; the namespace is what keeps their children apart.
    with_ns = _render(
        "crossplane_list_managed_by_composite",
        {"composite_name": "my-db", "namespace": "team-a"},
    )
    without = _render(
        "crossplane_list_managed_by_composite", {"composite_name": "my-db"}
    )
    assert "kubectl get managed -n team-a -l crossplane.io/composite=my-db" in with_ns
    assert "kubectl get managed -A -l crossplane.io/composite=my-db" in without
