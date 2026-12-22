"""
The checks of a deployment fence's Helm values against what reads them: the Holmes chart, the
Kubernetes API for what its templates pass through into an object, and Holmes for what the chart
passes on to it. tests/docs runs `check_fence` on the values of every Holmes Helm Chart tab; the
MkDocs build does not run it, and needs none of Helm, Holmes or this module.

The chart passes `toolsets`, `mcp_servers` (with the servers of the enabled `mcpAddons`) and
`modelList` on to Holmes in the `custom-toolsets-configmap` ConfigMap, so the keys under them are
Holmes's, not the chart's; Holmes's own loaders check them, from the rendered ConfigMap, with each
`<placeholder>` replaced as a reader replaces it.
"""

import copy
import functools
import json
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

import yaml  # type: ignore
from pydantic import BaseModel, ValidationError

# Ahead of `holmes`, so that a missing package fails before the slow import.
try:
    import kubernetes_validate.utils
except ImportError as e:
    raise ImportError(
        "the chart checks need kubernetes-validate, a dev dependency: run `poetry install --with dev`"
    ) from e

from docs.custom_fences import empty_value, key_path
from holmes.core.llm import ModelEntry
from holmes.core.tools import Toolset, ToolsetStatusEnum
from holmes.core.toolset_manager import ToolsetManager, handle_deprecated_toolset_name
from holmes.plugins.toolsets import load_builtin_toolsets
from holmes.plugins.toolsets.multi_instance import InstancesError, MultiInstanceToolset, _parse_instances
from holmes.utils.env import replace_env_vars_values

# A placeholder the reader replaces, such as `<namespace>`.
PLACEHOLDER_RE = re.compile(r"<[A-Za-z0-9_-]+>")

class FenceError(str):
    """What a check refuses, as its message; `path` is the key path of the fence's values it
    refuses, `()` for a refusal of the values as a whole or of a key the fence does not write."""

    path: tuple

    def __new__(cls, message: str, path: tuple = ()):
        error = super().__new__(cls, message)
        error.path = path
        return error


# libyaml's loader, which reads the renders several times faster than PyYAML's own.
_Loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _load(text: str):
    return yaml.load(text, Loader=_Loader)


def _load_all(text: str):
    return yaml.load_all(text, Loader=_Loader)


# The release name the docs' commands install the chart as.
RELEASE = "holmes"

# The values the chart passes on to Holmes, which reads the keys under them.
PASSED_TO_HOLMES = ("toolsets", "mcp_servers", "modelList")


# The Kubernetes version whose API schemas, as kubernetes-validate bundles them, the rendered
# objects are checked against.
KUBERNETES_VERSION = "1.36"

def _helm() -> str:
    helm = shutil.which("helm")
    if helm is None:
        raise RuntimeError(
            "the chart checks need Helm on PATH: install Helm 3 or later, https://helm.sh/docs/intro/install/"
        )
    return helm


def _render(values: dict, chart_dir: Path) -> subprocess.CompletedProcess:
    """`helm template` of the chart with `values`, under the release name the docs' commands use (`RELEASE`)."""
    return subprocess.run(
        [_helm(), "template", RELEASE, str(chart_dir), "-f", "-"],
        input=yaml.safe_dump(values),
        capture_output=True,
        text=True,
    )


@functools.cache
def chart_defaults(chart_dir: Path) -> dict:
    """The chart's `values.yaml`, with each value it passes on to Holmes free-form."""
    defaults = _load((chart_dir / "values.yaml").read_text()) or {}
    return {**defaults, **dict.fromkeys(PASSED_TO_HOLMES, {})}


def unresolved_key_paths(values, defaults, path: tuple = ()) -> Iterator[tuple]:
    """Each key path of `values` that `defaults`, a chart's values, does not declare, at any
    depth. Under a key whose default is an empty mapping or list, or null, any key resolves;
    a list entry resolves against the first entry of its default."""
    if defaults is None or defaults == {} or defaults == []:
        return
    if isinstance(values, dict):
        for key, value in values.items():
            if isinstance(defaults, dict) and key in defaults:
                yield from unresolved_key_paths(value, defaults[key], path + (key,))
            else:
                yield path + (key,)
    elif isinstance(values, list):
        entry = defaults[0] if isinstance(defaults, list) else defaults
        for index, value in enumerate(values):
            yield from unresolved_key_paths(value, entry, path + (index,))


def _subtrees(node, path: tuple = ()) -> Iterator[Tuple[tuple, object]]:
    """(key path, value) of every mapping value and list entry under `node`, at any depth."""
    for key, value in node.items() if isinstance(node, dict) else enumerate(node):
        yield path + (key,), value
        if isinstance(value, (dict, list)):
            yield from _subtrees(value, path + (key,))


def _source_path(values: dict, rendered) -> tuple:
    """The key path of the one part of `values` a chart passes through as `rendered`, a
    mapping or list of a render, unchanged; `()` when `rendered` equals no part of the values
    or equals several (a chart may also have written it itself)."""
    if not isinstance(rendered, (dict, list)):
        return ()
    found = [path for path, value in _subtrees(values) if value == rendered]
    return found[0] if len(found) == 1 else ()


def _node_at(document, path: list):
    """The part of `document` at `path`, None where it has none."""
    for key in path:
        try:
            document = document[key]
        except (KeyError, IndexError, TypeError):
            return None
    return document


# The schema's verdict on each distinct rendered object, by its canonical JSON: most objects a
# fence renders (the chart's defaults) are the same in every fence, and validating one is the
# largest cost of a chart check. A verdict is () for a match, ("invalid", path, message)
# or ("no schema",); where the object came from in a fence's values is worked out per fence.
_SCHEMA_VERDICTS: Dict[str, tuple] = {}


def _schema_verdict(document) -> tuple:
    key = json.dumps(document, sort_keys=True, default=str)
    if key not in _SCHEMA_VERDICTS:
        try:
            kubernetes_validate.utils.validate(document, KUBERNETES_VERSION, strict=True)
            verdict: tuple = ()
        except kubernetes_validate.utils.ValidationError as e:
            verdict = ("invalid", list(e.path), e.message)
        except kubernetes_validate.utils.SchemaNotFoundError:
            verdict = ("no schema",)
        _SCHEMA_VERDICTS[key] = verdict
    return _SCHEMA_VERDICTS[key]


def _schema_errors(render: str, values: dict) -> List[FenceError]:
    """Why the Kubernetes API schemas refuse each object of the render, in strict mode, which
    refuses a field the schema does not declare. An error names the part of `values` the chart
    passed through as the object the schema refuses (`_source_path`), or the object's parent
    when the schema refuses a field of it."""
    errors = []
    for document in _load_all(render):
        if not document:
            continue
        name = f"{document['kind']} {document['metadata']['name']}"
        verdict = _schema_verdict(document)
        if verdict[:1] == ("invalid",):
            _, path, message = verdict
            where = ".".join(map(str, path))
            refused = _node_at(document, path)
            source = _source_path(values, refused) or _source_path(values, _node_at(document, path[:-1]))
            errors.append(
                FenceError(
                    f"the rendered {name} does not match its Kubernetes {KUBERNETES_VERSION} schema at `{where}`: {message}",
                    source,
                )
            )
        elif verdict[:1] == ("no schema",):
            errors.append(
                FenceError(
                    f"the rendered {name} has no Kubernetes {KUBERNETES_VERSION} schema in kubernetes-validate: "
                    f"kind {document['kind']}, apiVersion {document['apiVersion']}"
                )
            )
    return errors


# A dotted name in Helm's message, such as `tls.secretName`.
DOTTED_NAME_RE = re.compile(r"[A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*)+")


def _named_path(values: dict, message: str) -> tuple:
    """The longest key path of `values` that a dotted name in Helm's `message` starts with, `()`
    for a message naming none (the chart's `required` and `fail` messages name the values they
    refuse, as `tls.secretName`)."""
    best: tuple = ()
    for name in DOTTED_NAME_RE.findall(message):
        path, node = (), values
        for key in name.split("."):
            if not isinstance(node, dict) or key not in node:
                break
            path, node = path + (key,), node[key]
        best = max(best, path, key=len)
    return best


def check_chart(chart_dir: Path, values: dict) -> Tuple[Optional[str], List[FenceError]]:
    """The render of the chart in `chart_dir` with `values`, None when Helm refuses them, and
    what the chart and the Kubernetes API refuse in them. Every key path must be one the
    chart's `values.yaml` declares (`unresolved_key_paths`); the values must render once with
    `helm template`, and every rendered object must match its Kubernetes schema."""
    errors = [
        FenceError(f"`{key_path(path)}` is not a key path of the chart's values.yaml", path)
        for path in unresolved_key_paths(values, chart_defaults(chart_dir))
    ]
    result = _render(values, chart_dir)
    if result.returncode != 0:
        return None, errors + [FenceError(f"helm template fails: {result.stderr.strip()}", _named_path(values, result.stderr))]
    return result.stdout, errors + _schema_errors(result.stdout, values)


@contextmanager
def _environment(variables: Dict[str, object]):
    """Run with only these environment variables set, each as the string Kubernetes gives the
    container (a YAML `value: 30` is 30). `os.environ` is the process's, so nothing else may
    run in the process meanwhile."""
    saved = dict(os.environ)
    try:
        os.environ.clear()
        os.environ.update({name: str(value) for name, value in variables.items()})
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


@functools.cache
def _builtin_toolsets() -> Dict[str, Toolset]:
    # Cached for every fence, so loaded with no fence's variables, nor the process's.
    with _environment({}):
        return {toolset.name: toolset for toolset in load_builtin_toolsets()}


def _undeclared(data, instance, path: tuple = ()) -> Iterator[Tuple[tuple, str]]:
    """(key path, model name) of each key in `data`, a mapping as written, that the model
    validated from it has no field or alias for, at any depth. Whatever the model does with
    such a key (refuse, ignore or keep it), nothing reads it under that name."""
    if isinstance(data, dict) and isinstance(instance, BaseModel):
        fields = type(instance).model_fields
        names = {name: name for name in fields}
        names.update({info.alias: name for name, info in fields.items() if info.alias})
        for key, value in data.items():
            if key in names:
                yield from _undeclared(value, getattr(instance, names[key]), path + (key,))
            else:
                yield path + (key,), type(instance).__name__
    elif isinstance(data, dict) and isinstance(instance, dict):
        for key, value in data.items():
            if key in instance:
                yield from _undeclared(value, instance[key], path + (key,))
    elif isinstance(data, list) and isinstance(instance, list):
        for index, (item, validated) in enumerate(zip(data, instance)):
            yield from _undeclared(item, validated, path + (index,))


def _not_fields(undeclared) -> str:
    return ", ".join(f"`{key_path(path)}` is not a field of {model}" for path, model in undeclared)


def _config_path(at: tuple, config: dict, index: int, blamed: tuple) -> tuple:
    """The key path in the values of what a toolset's config refuses: `blamed`, a key path of
    the instance's config, in the instance's own entry of `instances`, in the config's keys
    shared by every instance, or in the config of a toolset with no instances; the instance
    itself when no key is blamed."""
    if "instances" not in config:
        return at + ("config",) + blamed
    entry = ("config", "instances", index)
    if not blamed:
        return at + entry
    if isinstance(config["instances"][index], dict) and blamed[0] in config["instances"][index]:
        return at + entry + blamed
    return at + ("config",) + blamed


def _config_errors(toolset: Toolset, at: tuple) -> List[FenceError]:
    """Why no config class of the toolset takes its `config`, as Holmes substituted it; with
    `subtype:`, a class of that subtype when any class has one. A multi-instance toolset's
    config is each of its instances', as Holmes splits it, checked with the classes of the
    toolset it wraps. `at` is the key path of the toolset's block in the values."""
    where = ".".join(at)
    if not isinstance(toolset.config, dict):
        return []
    owner = _builtin_toolsets().get(toolset.name, toolset)
    if isinstance(owner, MultiInstanceToolset):
        classes = owner._child_cls.config_classes
        try:
            instances = _parse_instances(toolset.config)
        except InstancesError as e:
            return [
                FenceError(f"custom_toolset.yaml `{where}.config`: Holmes refuses its instances: {e}", at + ("config",) + e.path)
            ]
    else:
        classes = type(owner).config_classes
        instances = [("default", toolset.config)]
    if not classes:
        return []
    if toolset.subtype and any(cls._subtype for cls in classes):
        classes = [cls for cls in classes if cls._subtype == toolset.subtype]
        if not classes:
            return [
                FenceError(
                    f"custom_toolset.yaml `{where}.subtype`: no config class of the toolset has subtype {toolset.subtype!r}",
                    at + ("subtype",),
                )
            ]
    errors = []
    for index, (name, config) in enumerate(instances):
        refusals = []
        blamed: tuple = ()
        for cls in classes:
            try:
                validated = cls.model_validate(copy.deepcopy(config))
            except ValidationError as e:
                refusals.append(f"{cls.__name__}: {e}")
                # The first setting the class refuses that the config writes.
                blamed = blamed or next(
                    (loc for loc in (tuple(error["loc"]) for error in e.errors()) if loc and _node_at(config, list(loc)) is not None),
                    (),
                )
                continue
            undeclared = list(_undeclared(config, validated))
            if not undeclared:
                break
            refusals.append(_not_fields(undeclared))
            blamed = blamed or undeclared[0][0]
        else:
            instance = f" (instance `{name}`)" if "instances" in toolset.config else ""
            errors.append(
                FenceError(
                    f"custom_toolset.yaml `{where}.config`{instance}: no config class of the toolset takes it: " + "; ".join(refusals),
                    _config_path(at, toolset.config, index, blamed),
                )
            )
    return errors


def _normalized(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _addon_path(values: dict, server: str) -> tuple:
    """`("mcpAddons", <addon>)` for the addon of `values` the chart adds the `mcp_servers`
    entry `server` for, `()` for none. The chart names an addon's servers after the addon
    (`kubernetes_remediation` of `kubernetesRemediation`, `gcp_gcloud` of `gcp`); the best
    match among the addons the values write is the exact name, then the addon whose name
    starts the server's, then the server whose name starts the addon's."""
    server = _normalized(server)
    ranked = []
    for addon in values.get("mcpAddons") or {}:
        name = _normalized(addon)
        if name == server:
            ranked.append((0, addon))
        elif server.startswith(name):
            ranked.append((1, addon))
        elif name.startswith(server):
            ranked.append((2, addon))
    return ("mcpAddons", min(ranked)[1]) if ranked else ()


def _toolset_errors(path: Path, written: dict, values: dict) -> List[FenceError]:
    """What Holmes refuses in `written`, the `custom_toolset.yaml` at `path`, loaded as Holmes
    loads the file the chart mounts: a block it loads as a FAILED placeholder, under another
    name or not at all, a key of a block or of its config that the model it validates has no
    field for. An error about an `mcp_servers` entry `values` does not write is about the
    `mcpAddons` entry the chart generates it for (`_addon_path`)."""
    try:
        loaded = ToolsetManager()._load_toolsets_from_paths([str(path)], list(_builtin_toolsets()))
    except Exception as e:  # Holmes fails to load the file at all, whatever it raises.
        return [FenceError(f"Holmes fails to load custom_toolset.yaml: {type(e).__name__}: {e}")]
    toolsets = {toolset.name: toolset for toolset in loaded}
    errors = []
    for part in ("toolsets", "mcp_servers"):
        for name, block in (written.get(part) or {}).items():
            at = (part, name)
            where = ".".join(at)
            first = len(errors)
            if part == "toolsets" and name in (written.get("mcp_servers") or {}):
                errors.append(FenceError(f"custom_toolset.yaml `{where}`: Holmes drops it for `mcp_servers.{name}`, of the same name", at))
                continue
            read_as = handle_deprecated_toolset_name(name, list(_builtin_toolsets()))
            if read_as != name:
                errors.append(FenceError(f"custom_toolset.yaml `{where}`: a deprecated name, which Holmes reads as `{read_as}`", at))
            toolset = toolsets.get(read_as)
            if toolset is None:
                errors.append(FenceError(f"custom_toolset.yaml `{where}`: Holmes loads no toolset of this name", at))
            elif toolset.status == ToolsetStatusEnum.FAILED:
                errors.append(FenceError(f"custom_toolset.yaml `{where}`: Holmes refuses it: {toolset.error}", at))
            else:
                undeclared = list(_undeclared(block, toolset))
                if undeclared:
                    errors.append(FenceError(f"custom_toolset.yaml `{where}`: {_not_fields(undeclared)}", at + undeclared[0][0]))
                errors += _config_errors(toolset, at)
            if part == "mcp_servers" and name not in (values.get("mcp_servers") or {}):
                addon = _addon_path(values, name)
                errors[first:] = [FenceError(error, addon) for error in errors[first:]]
    return errors


def _filled(value):
    """`value` with each `<placeholder>` in a string replaced by its name, as a reader replaces it."""
    if isinstance(value, dict):
        return {key: _filled(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_filled(item) for item in value]
    if isinstance(value, str):
        return PLACEHOLDER_RE.sub(lambda match: match[0][1:-1], value)
    return value


def _model_errors(model_list: dict) -> List[FenceError]:
    """Each entry of the rendered `model_list.yaml` that Holmes refuses, loaded as Holmes
    loads the file: its env references substituted, then validated as a `ModelEntry`. A key
    below the entry's own keys that the model validated has no field for is refused too; the
    entry's own extra keys are not, as `ModelEntry` passes them on to LiteLLM."""
    errors = []
    for name, entry in model_list.items():
        try:
            substituted = replace_env_vars_values(entry)
            validated = ModelEntry.model_validate(substituted)
        except ValueError as e:
            # A `ValidationError` names the field it refuses; a missing field is not written, so the entry's line serves.
            fields = e.errors() if isinstance(e, ValidationError) else []
            loc = tuple(fields[0]["loc"]) if fields else ()
            errors.append(FenceError(f"model_list.yaml `{name}`: Holmes refuses it: {e}", ("modelList", name) + loc))
            continue
        nested = [(path, model) for path, model in _undeclared(substituted, validated) if len(path) > 1]
        if nested:
            errors.append(FenceError(f"model_list.yaml `{name}`: {_not_fields(nested)}", ("modelList", name) + nested[0][0]))
    return errors


def _holmes_errors(render: str, environment: Dict[str, str], values: dict) -> List[FenceError]:
    """What Holmes refuses in the `custom-toolsets-configmap` ConfigMap of the render of
    `values`, with only `environment`, its placeholders replaced too, set while Holmes's code
    runs."""
    data = next(
        (
            document["data"]
            for document in _load_all(render)
            if document and document["kind"] == "ConfigMap" and document["metadata"]["name"] == "custom-toolsets-configmap"
        ),
        None,
    )
    if data is None:
        return []
    custom_toolset = _filled(_load(data["custom_toolset.yaml"]) or {})
    model_list = _filled(_load(data["model_list.yaml"]) or {})
    _builtin_toolsets()
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "custom_toolset.yaml"
        path.write_text(yaml.safe_dump(custom_toolset))
        with _environment(_filled(environment)):
            return _toolset_errors(path, custom_toolset, values) + _model_errors(model_list)


def check_fence(values: dict, environment: Dict[str, str], chart_dir: Path) -> List[FenceError]:
    """What the chart in `chart_dir`, the Kubernetes API and Holmes refuse in a fence's Helm
    values, as the Holmes Helm Chart tab shows them; `environment` is the variables the group
    gives Holmes, its secret's keys and its `additionalEnvVars`.

    No value may be empty (a list entry `""` excepted), as on the pages. The chart and the
    Kubernetes API must take the values (`check_chart`), and Holmes must load what the render
    passes on to it. Each error names the key path of the values it refuses (`FenceError`)."""
    empty = empty_value(values)
    if empty:
        return [FenceError(f"`{key_path(empty)}` has no value", empty)]
    render, errors = check_chart(chart_dir, values)
    if render is None:
        return errors
    return errors + _holmes_errors(render, environment, values)
