"""Tests for the generic multi-instance delegation wrapper.

Uses a tiny fake single-instance toolset so the wrapper's behavior (config
decomposition, global fall-through, routing, param/list-tool injection, tolerant
health) is verified independently of any real toolset.
"""

from typing import ClassVar, List, Optional, Type

from holmes.core.tools import (
    CallablePrerequisite,
    StructuredToolResult,
    StructuredToolResultStatus,
    Tool,
    ToolParameter,
    Toolset,
    ToolsetTag,
)
from holmes.plugins.toolsets.elasticsearch.elasticsearch import (
    ElasticsearchClusterToolset,
    ElasticsearchDataToolset,
)
from holmes.plugins.toolsets.multi_instance import (
    INSTANCE_PARAM_NAME,
    ListInstancesTool,
    multi_instance,
)
from holmes.utils.pydantic_utils import ToolsetConfig
from tests.conftest import create_mock_tool_invoke_context

EU = "https://es-eu.internal:9200"


class _FakeConfig(ToolsetConfig):
    api_url: str
    api_key: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None


class _FakeTool(Tool):
    model_config = {"arbitrary_types_allowed": True}

    def __init__(self, toolset):
        super().__init__(
            name="fake_do",
            description="do a thing",
            parameters={"q": ToolParameter(type="string", required=False)},
        )
        self._toolset = toolset

    def _invoke(self, params, context) -> StructuredToolResult:
        cfg = self._toolset.config
        return StructuredToolResult(
            status=StructuredToolResultStatus.SUCCESS,
            data={
                "api_url": cfg.get("api_url"),
                "api_key": cfg.get("api_key"),
                "username": cfg.get("username"),
                "q": params.get("q"),
            },
            params=params,
        )

    def get_parameterized_one_liner(self, params) -> str:
        return "fake"


class _FakeToolset(Toolset):
    config_classes: ClassVar[List[Type]] = [_FakeConfig]

    def __init__(self):
        super().__init__(
            name="fake/svc",
            description="fake",
            tools=[],
            prerequisites=[CallablePrerequisite(callable=self.prerequisites_callable)],
            tags=[ToolsetTag.CORE],
            enabled=False,
        )
        self.tools = [_FakeTool(self)]

    def prerequisites_callable(self, config):
        # Validate + "health check" (no network): require api_url.
        if not config.get("api_url"):
            return False, "missing api_url"
        self.config = config
        return True, f"connected to {config['api_url']}"


def _wrap(config: dict):
    ts = multi_instance(_FakeToolset)
    ts.prerequisites_callable(config)
    return ts


def _call(ts, params):
    tool = next(t for t in ts.tools if t.name == "fake_do")
    return tool.invoke(params, create_mock_tool_invoke_context())


class TestFlatShape:
    def test_flat_config_single_default_instance(self):
        ts = _wrap({"api_url": "http://one"})
        assert list(ts._children) == ["default"]
        assert [t.name for t in ts.tools] == ["fake_do"]
        # no instance param, no list tool
        assert INSTANCE_PARAM_NAME not in ts.tools[0].parameters
        assert not any(isinstance(t, ListInstancesTool) for t in ts.tools)

    def test_flat_routes_to_default(self):
        ts = _wrap({"api_url": "http://one"})
        r = _call(ts, {})
        assert r.status is StructuredToolResultStatus.SUCCESS
        assert r.data["api_url"] == "http://one"

    def test_wrapper_mirrors_child_metadata(self):
        ts = multi_instance(_FakeToolset)
        assert ts.name == "fake/svc"
        # schema comes from the child's config class
        schema = ts.get_config_schema()
        assert "_FakeConfig" in schema


class TestMultiShape:
    def test_instances_expose_param_and_list_tool(self):
        ts = _wrap(
            {"instances": [
                {"name": "a", "api_url": "http://a"},
                {"name": "b", "api_url": "http://b"},
            ]}
        )
        names = [t.name for t in ts.tools]
        assert "fake_do" in names
        assert "fake_svc_list_instances" in names
        fake = next(t for t in ts.tools if t.name == "fake_do")
        assert INSTANCE_PARAM_NAME in fake.parameters

    def test_routing_selects_the_named_child(self):
        ts = _wrap(
            {"instances": [
                {"name": "a", "api_url": "http://a"},
                {"name": "b", "api_url": "http://b"},
            ]}
        )
        r = _call(ts, {INSTANCE_PARAM_NAME: "b"})
        assert r.data["api_url"] == "http://b"

    def test_missing_instance_param_errors(self):
        ts = _wrap(
            {"instances": [
                {"name": "a", "api_url": "http://a"},
                {"name": "b", "api_url": "http://b"},
            ]}
        )
        r = _call(ts, {})
        assert r.status is StructuredToolResultStatus.ERROR
        assert "instance" in r.error

    def test_unknown_instance_errors(self):
        ts = _wrap({"instances": [{"name": "a", "api_url": "http://a"}]})
        # single instance -> auto-selects, so force >1 to require the param
        ts = _wrap(
            {"instances": [
                {"name": "a", "api_url": "http://a"},
                {"name": "b", "api_url": "http://b"},
            ]}
        )
        r = _call(ts, {INSTANCE_PARAM_NAME: "zzz"})
        assert r.status is StructuredToolResultStatus.ERROR
        assert "Unknown" in r.error

    def test_list_instances_returns_summaries(self):
        ts = _wrap(
            {"instances": [
                {"name": "a", "api_url": "http://a"},
                {"name": "b", "api_url": "http://b"},
            ]}
        )
        tool = next(t for t in ts.tools if isinstance(t, ListInstancesTool))
        r = tool._invoke({}, create_mock_tool_invoke_context())
        got = {i["name"]: i.get("api_url") for i in r.data["instances"]}
        assert got == {"a": "http://a", "b": "http://b"}

    def test_duplicate_names_rejected(self):
        ts = multi_instance(_FakeToolset)
        ok, msg = ts.prerequisites_callable(
            {"instances": [
                {"name": "dup", "api_url": "http://a"},
                {"name": "dup", "api_url": "http://b"},
            ]}
        )
        assert ok is False
        assert "Duplicate instance name" in msg


class TestGlobalFallthrough:
    def test_global_inherited_when_instance_omits(self):
        ts = _wrap(
            {"api_key": "GLOBAL", "instances": [{"name": "a", "api_url": "http://a"}]}
        )
        r = _call(ts, {})  # single instance -> auto-select
        assert r.data["api_key"] == "GLOBAL"

    def test_auth_atomic_group_not_cross_wired(self):
        # Global api_key must NOT land on an instance that picked basic auth.
        ts = _wrap(
            {
                "api_key": "GLOBAL",
                "instances": [
                    {"name": "a", "api_url": "http://a", "username": "u", "password": "p"},
                ],
            }
        )
        r = _call(ts, {})
        assert r.data["username"] == "u"
        assert r.data["api_key"] is None  # atomic group dropped the global api_key


class TestHealthAggregation:
    def test_fails_only_when_all_unhealthy(self):
        ts = multi_instance(_FakeToolset)
        ok, msg = ts.prerequisites_callable(
            {"instances": [{"name": "a"}, {"name": "b"}]}  # no api_url -> both fail
        )
        assert ok is False

    def test_passes_when_any_healthy(self):
        ts = multi_instance(_FakeToolset)
        ok, msg = ts.prerequisites_callable(
            {"instances": [{"name": "a", "api_url": "http://a"}, {"name": "b"}]}
        )
        assert ok is True
        assert "failed:" in msg


class TestOfflineInstances:
    def _wrap_one_bad(self):
        # "good" is healthy; "bad" has no api_url -> fails prereqs -> offline.
        return _wrap(
            {"instances": [
                {"name": "good", "api_url": "http://good"},
                {"name": "bad"},
            ]}
        )

    def test_offline_instance_not_routable(self):
        ts = self._wrap_one_bad()
        assert list(ts._children) == ["good"]            # only healthy is routable
        assert "bad" in ts._offline_instances

    def test_param_and_list_tool_present_despite_offline(self):
        # >1 configured (1 healthy + 1 offline) -> instance param + list tool appear
        ts = self._wrap_one_bad()
        fake = next(t for t in ts.tools if t.name == "fake_do")
        assert INSTANCE_PARAM_NAME in fake.parameters
        assert any(isinstance(t, ListInstancesTool) for t in ts.tools)

    def test_calling_offline_instance_returns_reason(self):
        ts = self._wrap_one_bad()
        r = _call(ts, {INSTANCE_PARAM_NAME: "bad"})
        assert r.status is StructuredToolResultStatus.ERROR
        assert "offline" in r.error and "missing api_url" in r.error

    def test_list_instances_separates_offline(self):
        ts = self._wrap_one_bad()
        tool = next(t for t in ts.tools if isinstance(t, ListInstancesTool))
        r = tool._invoke({}, create_mock_tool_invoke_context())
        assert [i["name"] for i in r.data["instances"]] == ["good"]
        offline = r.data["offline_instances"]
        assert offline == [{"name": "bad", "reason": "missing api_url"}]


class TestInstanceStampAndMeta:
    def test_result_stamped_with_instance_when_multi(self):
        ts = _wrap(
            {"instances": [
                {"name": "a", "api_url": "http://a"},
                {"name": "b", "api_url": "http://b"},
            ]}
        )
        r = _call(ts, {INSTANCE_PARAM_NAME: "b"})
        assert r.params[INSTANCE_PARAM_NAME] == "b"

    def test_result_not_stamped_for_single_default(self):
        ts = _wrap({"api_url": "http://one"})
        r = _call(ts, {"q": "x"})
        assert INSTANCE_PARAM_NAME not in (r.params or {})

    def test_single_instance_publishes_no_meta_instances(self):
        # A flat/single toolset must look like a plain single toolset (the old way):
        # no per-instance meta, so the UI doesn't expand it.
        ts = _wrap({"api_url": "http://one"})
        assert "instances" not in (ts.meta or {})

    def test_meta_instances_published(self):
        ts = _wrap(
            {"instances": [
                {"name": "good", "api_url": "http://good"},
                {"name": "bad"},
            ]}
        )
        by_name = {i["name"]: i for i in ts.meta["instances"]}
        assert by_name["good"]["healthy"] is True
        assert by_name["good"]["api_url"] == "http://good"
        assert by_name["bad"]["healthy"] is False
        assert by_name["bad"]["reason"] == "missing api_url"


class TestConfigEditorCompat:
    def test_wrapper_surfaces_child_config_classes(self):
        # The CLI `toolset config` editor filters on `toolset.config_classes` and
        # reads it to build the form. The wrapper must surface the child's classes
        # so wrapped toolsets stay configurable (the flat single-instance way) and
        # don't silently disappear from the editor.
        ts = multi_instance(_FakeToolset)
        assert ts.config_classes == _FakeToolset.config_classes
        assert ts.config_classes  # non-empty


class _RuntimeInstructionsToolset(_FakeToolset):
    """Fake child that builds llm_instructions at prerequisite time, like
    Confluence does — the content depends on the configured endpoint."""

    def prerequisites_callable(self, config):
        ok, msg = super().prerequisites_callable(config)
        if ok:
            self.llm_instructions = f"Base URL: {config['api_url']}"
        return ok, msg


class TestLlmInstructionsPropagation:
    def test_runtime_instructions_reach_wrapper_for_flat_config(self):
        # Regression test: ConfluenceToolset builds llm_instructions inside
        # prerequisites_callable. The wrapper used to mirror instructions only
        # from the unconfigured template in __init__, so the system prompt had
        # no usage instructions and the LLM had to guess request URLs.
        ts = multi_instance(_RuntimeInstructionsToolset)
        ts.prerequisites_callable({"api_url": "http://one"})
        assert ts.llm_instructions == "Base URL: http://one"

    def test_runtime_instructions_labelled_per_instance_when_multi(self):
        ts = multi_instance(_RuntimeInstructionsToolset)
        ts.prerequisites_callable(
            {"instances": [
                {"name": "eu", "api_url": "http://eu"},
                {"name": "us", "api_url": "http://us"},
            ]}
        )
        assert "### Instance `eu`" in ts.llm_instructions
        assert "Base URL: http://eu" in ts.llm_instructions
        assert "### Instance `us`" in ts.llm_instructions
        assert "Base URL: http://us" in ts.llm_instructions

    def test_template_instructions_kept_when_children_build_none(self):
        # Children that never set llm_instructions must not clobber the
        # template-derived (static) instructions mirrored in __init__.
        ts = multi_instance(_FakeToolset)
        ts.llm_instructions = "static instructions"
        ts.prerequisites_callable({"api_url": "http://one"})
        assert ts.llm_instructions == "static instructions"

    def test_offline_instances_contribute_no_instructions(self):
        ts = multi_instance(_RuntimeInstructionsToolset)
        ts.prerequisites_callable(
            {"instances": [
                {"name": "good", "api_url": "http://good"},
                {"name": "bad"},
            ]}
        )
        assert "http://good" in ts.llm_instructions
        assert "bad" not in ts.llm_instructions


class TestCachedRunToolRegistration:
    """Cached CLI runs defer the callable prerequisite, but the executor
    registers tools at startup. The wrapper must register its routing tools
    before then, or llm_instructions advertise tools that cannot be called
    and lazy init can never trigger (it fires on a registered tool name)."""

    def test_flat_config_registers_tools_on_cached_run(self):
        ts = multi_instance(_FakeToolset)
        ts.config = {"api_url": "http://one"}
        ts.check_config_prerequisites()
        assert ts.needs_initialization  # callable prereq still deferred
        assert [t.name for t in ts.tools] == ["fake_do"]
        assert INSTANCE_PARAM_NAME not in ts.tools[0].parameters
        assert not any(isinstance(t, ListInstancesTool) for t in ts.tools)

    def test_multi_config_registers_instance_param_and_list_tool(self):
        ts = multi_instance(_FakeToolset)
        ts.config = {
            "instances": [
                {"name": "a", "api_url": "http://a"},
                {"name": "b", "api_url": "http://b"},
            ]
        }
        ts.check_config_prerequisites()
        fake = next(t for t in ts.tools if t.name == "fake_do")
        assert INSTANCE_PARAM_NAME in fake.parameters
        assert any(isinstance(t, ListInstancesTool) for t in ts.tools)

    def test_registered_tool_works_after_lazy_init(self):
        # The executor keeps the objects registered at startup; they must stay
        # valid after the deferred prerequisite rebuilds the tool list.
        ts = multi_instance(_FakeToolset)
        ts.config = {"api_url": "http://one"}
        ts.check_config_prerequisites()
        registered = next(t for t in ts.tools if t.name == "fake_do")
        assert ts.lazy_initialize()
        r = registered.invoke({}, create_mock_tool_invoke_context())
        assert r.status is StructuredToolResultStatus.SUCCESS
        assert r.data["api_url"] == "http://one"

    def test_registered_multi_tool_routes_after_lazy_init(self):
        ts = multi_instance(_FakeToolset)
        ts.config = {
            "instances": [
                {"name": "a", "api_url": "http://a"},
                {"name": "b", "api_url": "http://b"},
            ]
        }
        ts.check_config_prerequisites()
        registered = next(t for t in ts.tools if t.name == "fake_do")
        assert ts.lazy_initialize()
        r = registered.invoke(
            {INSTANCE_PARAM_NAME: "b"}, create_mock_tool_invoke_context()
        )
        assert r.status is StructuredToolResultStatus.SUCCESS
        assert r.data["api_url"] == "http://b"


class _ConfigFilteredToolset(_FakeToolset):
    """Child whose tool set depends on the config, like Azure Managed
    Prometheus dropping the APIs it does not implement."""

    _EXTRA = ("fake_extra",)
    _VARIANT_DROP = ("fake_extra",)

    def __init__(self):
        super().__init__()
        self.tools = [t for t in self.tools] + [
            _NamedTool(self, name) for name in self._EXTRA
        ]

    def tools_for_config(self, config):
        tools = list(self.tools)
        if (config or {}).get("variant") == "limited":
            tools = [t for t in tools if t.name not in self._VARIANT_DROP]
        return tools

    def prerequisites_callable(self, config):
        ok, msg = super().prerequisites_callable(config)
        if ok and config.get("variant") == "limited":
            self.tools = [t for t in self.tools if t.name not in self._VARIANT_DROP]
        return ok, msg


class _NamedTool(Tool):
    model_config = {"arbitrary_types_allowed": True}

    def __init__(self, toolset, name):
        super().__init__(name=name, description=name, parameters={})
        self._toolset = toolset

    def _invoke(self, params, context) -> StructuredToolResult:
        return StructuredToolResult(
            status=StructuredToolResultStatus.SUCCESS, data=self.name
        )

    def get_parameterized_one_liner(self, params) -> str:
        return self.name


class TestConfigAwareCatalog:
    """The startup catalog must reflect what initialization will admit.

    The cached-run registration happens before lazy init; if it advertises
    tools the configured backend cannot execute, the model keeps selecting
    them and every call is refused.
    """

    def test_config_dropped_tools_not_advertised_on_cached_run(self):
        ts = multi_instance(_ConfigFilteredToolset)
        ts.config = {"api_url": "http://x", "variant": "limited"}
        ts.check_config_prerequisites()
        assert ts.needs_initialization
        assert sorted(t.name for t in ts.tools) == ["fake_do"]

    def test_unrestricted_config_keeps_every_tool(self):
        ts = multi_instance(_ConfigFilteredToolset)
        ts.config = {"api_url": "http://x"}
        ts.check_config_prerequisites()
        assert sorted(t.name for t in ts.tools) == ["fake_do", "fake_extra"]

    def test_catalog_is_the_union_of_per_instance_tools(self):
        ts = multi_instance(_ConfigFilteredToolset)
        ts.config = {
            "instances": [
                {"name": "full", "api_url": "http://a"},
                {"name": "cut", "api_url": "http://b", "variant": "limited"},
            ]
        }
        ts.check_config_prerequisites()
        # The unrestricted instance can serve the extra tool, so it stays.
        names = sorted(t.name for t in ts.tools)
        assert names[0] == "fake_do"
        assert names[1] == "fake_extra"
        assert any(isinstance(t, ListInstancesTool) for t in ts.tools)

    def test_registered_catalog_matches_post_init_tools(self):
        ts = multi_instance(_ConfigFilteredToolset)
        ts.config = {"api_url": "http://x", "variant": "limited"}
        ts.check_config_prerequisites()
        before = sorted(t.name for t in ts.tools)
        assert ts.lazy_initialize()
        assert sorted(t.name for t in ts.tools) == before


class TestMalformedConfigFallback:
    """A config the parser rejects must not crash template discovery.

    The fallback builds a flat mapping with dict(); a scalar config makes that
    raise again, escaping the cached prerequisite path before deferred
    validation can mark the toolset failed.
    """

    def test_scalar_config_does_not_raise_before_deferred_validation(self):
        ts = multi_instance(_FakeToolset)
        ts.config = "invalid"
        ts.check_config_prerequisites()  # must not raise
        assert ts.config == "invalid"  # preserved for deferred validation
        assert ts.needs_initialization
        assert not ts.lazy_initialize()
        assert "configuration" in (ts.error or "").lower()

    def test_scalar_int_config_does_not_raise(self):
        ts = multi_instance(_FakeToolset)
        ts.config = 1
        ts.check_config_prerequisites()  # must not raise
        assert ts.config == 1

    def test_unparseable_mapping_config_falls_back_to_default_instance(self):
        ts = multi_instance(_FakeToolset)
        ts.config = {"instances": "not-a-list"}
        assert [name for name, _ in ts._config_instances()] == ["default"]
        assert ts.config == {"instances": "not-a-list"}  # untouched


class TestCachedRunToolRegistrationWithElasticsearch:
    """Cached CLI runs defer the multi-instance callable prerequisite, but the
    executor registers tools at startup. Whatever tools the real child template
    defines must be registered there, or the tools are unusable and lazy init
    can never recover (it fires on a registered tool name). Elasticsearch is
    used as a real child template here; the fake toolset cases above cover the
    generic routing surface."""

    def test_data_wrapper_registers_advertised_tools_on_cached_run(self):
        ts = multi_instance(ElasticsearchDataToolset)
        ts.config = {"api_url": EU}
        ts.check_config_prerequisites()
        registered = {t.name for t in ts.tools}
        expected = {
            "elasticsearch_search",
            "elasticsearch_mappings",
            "elasticsearch_list_indices",
        }
        assert expected <= registered, (
            f"expected tools unregistered on cached runs: {expected - registered}"
        )
        assert ts.needs_initialization  # health checks still deferred

    def test_cluster_wrapper_registers_advertised_tools_on_cached_run(self):
        ts = multi_instance(ElasticsearchClusterToolset)
        ts.config = {"api_url": EU}
        ts.check_config_prerequisites()
        registered = {t.name for t in ts.tools}
        expected = {
            "elasticsearch_cat",
            "elasticsearch_cluster_health",
            "elasticsearch_index_stats",
            "elasticsearch_allocation_explain",
            "elasticsearch_nodes_stats",
        }
        assert expected <= registered, (
            f"expected tools unregistered on cached runs: {expected - registered}"
        )
