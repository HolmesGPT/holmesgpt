import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

import markdown
import pytest
import yaml
from mkdocs.commands.build import build
from mkdocs.config import load_config
from pydantic import BaseModel, ConfigDict, Field

from docs import custom_fences, fence_checks
from docs.custom_fences import SUPPORTED_OPENING_RE, TabFenceError
from holmes.config import Config
from holmes.core.llm import ModelEntry

REPO = Path(__file__).resolve().parents[2]
DOCS = REPO / "docs"

PAGES_WITH_FENCES = sorted(
    path
    for path in DOCS.rglob("*.md")
    if any(SUPPORTED_OPENING_RE.match(line) for line in path.read_text().split("\n"))
)


@pytest.fixture(scope="module")
def site_config():
    """The Markdown pipeline mkdocs.yml configures for every page."""
    return load_config(str(REPO / "mkdocs.yml"))


def test_there_are_pages_with_fences():
    assert PAGES_WITH_FENCES


@pytest.mark.parametrize(
    "path",
    PAGES_WITH_FENCES,
    ids=[str(path.relative_to(DOCS)) for path in PAGES_WITH_FENCES],
)
def test_every_fence_of_a_page_is_in_a_supported_form(site_config, monkeypatch, path):
    """The preprocessor raises on a fence in any form it does not support."""
    monkeypatch.chdir(REPO)  # pymdownx.snippets resolves base_path from the cwd
    page = path.relative_to(DOCS).as_posix()
    configs = {**site_config["mdx_configs"]}
    configs["docs.custom_fences"] = {"page": page}
    md = markdown.Markdown(
        extensions=site_config["markdown_extensions"], extension_configs=configs
    )
    assert md.convert(path.read_text())


# The holmes modules a process has imported, and whether it has the fence module.
LOADED = (
    "import sys; print(sorted(name for name in sys.modules if name.split('.')[0] == 'holmes'),"
    " 'docs.custom_fences' in sys.modules)"
)


@pytest.mark.parametrize(
    "load",
    [
        "import docs.custom_fences",
        "from mkdocs.config import load_config; load_config('mkdocs.yml')",
    ],
    ids=["the fence module", "mkdocs.yml"],
)
def test_expanding_the_fences_imports_nothing_from_holmes(load):
    result = subprocess.run(
        [sys.executable, "-c", f"{load}\n{LOADED}"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "[] True"


def test_two_builds_of_the_site_are_byte_identical(tmp_path):
    """Each build also runs the on_post_page check over every page."""
    sites = [tmp_path / "first", tmp_path / "second"]
    # Two processes at once: a build is about twenty seconds of the Markdown pipeline and Material, not of our code.
    builds = [
        subprocess.Popen(
            [sys.executable, "-m", "mkdocs", "build", "-q", "-d", str(site)],
            cwd=REPO,
            stderr=subprocess.PIPE,
            text=True,
        )
        for site in sites
    ]
    for process in builds:
        _, stderr = process.communicate()
        assert process.returncode == 0, stderr
    files = [
        sorted(path.relative_to(site) for path in site.rglob("*") if path.is_file())
        for site in sites
    ]
    assert files[0] == files[1]
    assert [
        path
        for path in files[0]
        if (sites[0] / path).read_bytes() != (sites[1] / path).read_bytes()
    ] == []


@pytest.mark.parametrize(
    "body, line",
    [
        ("toolsets:\n  newrelic: [enabled\n", 5),
        ("toolsets:\n  newrelic:\n    enabled: true\n---\ncli: [\n", 8),
    ],
    ids=["values", "fields"],
)
def test_a_fence_body_that_is_not_valid_yaml_fails_the_build_at_the_line_of_the_error(
    tmp_path, monkeypatch, body, line
):
    monkeypatch.chdir(REPO)
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "index.md").write_text(f"# Page\n\n```yaml-toolset-config\n{body}```\n")
    config = load_config(
        str(REPO / "mkdocs.yml"), docs_dir=str(docs), site_dir=str(tmp_path / "site")
    )
    with pytest.raises(
        TabFenceError, match=rf"^index\.md:{line}: the fence body is not valid YAML"
    ):
        build(config)


@pytest.mark.parametrize(
    "fence",
    [
        "```multi-instance\n```\n",
        "```multi-instance\n# a comment\n```\n",
        "```yaml-toolset-config\n# a comment\n```\n",
        "```yaml-toolset-config\ntoolsets:\n  newrelic:\n    enabled: true\n---\n# a comment\n```\n",
        "```yaml-toolset-config\ntoolsets:\n  newrelic:\n    enabled: true\n---\n```\n",
    ],
    ids=[
        "empty",
        "comment-only",
        "comment-only-values",
        "comment-only-fields",
        "empty-fields",
    ],
)
def test_an_empty_fence_body_fails_the_build_naming_the_fence(
    tmp_path, monkeypatch, fence
):
    monkeypatch.chdir(REPO)
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "index.md").write_text(f"# Page\n\n{fence}")
    config = load_config(
        str(REPO / "mkdocs.yml"), docs_dir=str(docs), site_dir=str(tmp_path / "site")
    )
    with pytest.raises(
        TabFenceError, match=r"^index\.md:3: unsupported form of a custom fence"
    ):
        build(config)


def build_page(tmp_path, text):
    """Build a site of one page, docs/index.md, with mkdocs.yml's pipeline."""
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "index.md").write_text(f"# Page\n\n{text}")
    build(
        load_config(
            str(REPO / "mkdocs.yml"),
            docs_dir=str(docs),
            site_dir=str(tmp_path / "site"),
        )
    )


@pytest.mark.parametrize(
    "opening",
    [
        "``` {.yaml-toolset-config}",
        "```YAML-toolset-config",
        "```Robusta-Region",
        "```robusta-region {.yaml}",
        "```yaml-toolset-confg",
        "```Yaml",
        "~~~yaml",
        "```robusta-region {lang=python}",
    ],
    ids=[
        "brace",
        "case",
        "region-case",
        "region-attribute",
        "name",
        "language-case",
        "tilde",
        "region-language",
    ],
)
def test_a_fence_opening_in_a_form_no_page_writes_fails_the_build(
    tmp_path, monkeypatch, opening
):
    monkeypatch.chdir(REPO)
    with pytest.raises(
        TabFenceError,
        match=rf"^index\.md:3: unsupported form of a fence: {re.escape(repr(opening))}",
    ):
        build_page(
            tmp_path,
            f'{opening}\nmodelList:\n  gpt:\n    api_key: "{{{{ env.OPENAI_API_KEY }}}}"\n```\n',
        )


@pytest.mark.parametrize(
    "line",
    [
        '===+ "Holmes CLI"',
        '===! "Holmes CLI"',
        "=== Holmes CLI",
        '==="Holmes CLI"',
        '  === "Holmes CLI"',
        '=== "Holmes CLI" ',
        "=====",
    ],
    ids=[
        "open",
        "select",
        "unquoted",
        "no-space",
        "indent",
        "trailing-space",
        "setext-underline",
    ],
)
def test_a_tab_line_in_a_form_no_page_writes_fails_the_build(
    tmp_path, monkeypatch, line
):
    monkeypatch.chdir(REPO)
    with pytest.raises(
        TabFenceError,
        match=rf"^index\.md:3: unsupported form of a tab line: {re.escape(repr(line))}",
    ):
        build_page(tmp_path, f"{line}\n\n    Run holmes.\n")


def test_an_indented_code_block_in_a_fences_cli_field_does_not_close_the_fence(
    tmp_path, monkeypatch
):
    """The fence ends at its own closing line, so a tab line between it and the next code block is checked."""
    monkeypatch.chdir(REPO)
    fence = "```yaml-toolset-config\ntoolsets:\n  kubernetes/core:\n    enabled: true\n---\ncli: |\n  ```bash\n  holmes ask\n  ```\n  Done.\n```\n"
    line = "=== Holmes CLI"
    with pytest.raises(
        TabFenceError,
        match=rf"^index\.md:15: unsupported form of a tab line: {re.escape(repr(line))}",
    ):
        build_page(tmp_path, f"{fence}\n{line}\n\n```text\nDone.\n```\n")


def test_a_tab_line_in_a_code_block_is_code(tmp_path, monkeypatch):
    monkeypatch.chdir(REPO)
    build_page(tmp_path, "```text\n=====\n```\n")


INCLUDE = '--8<-- "snippets/toolsets_that_provide_logging.md"\n\n'
FRONT_MATTER = "---\ntitle: Page\n---\n"


@pytest.mark.parametrize(
    "text, line, error",
    [
        (
            f"# Page\n\n{INCLUDE}```yaml-helm-values\nmodelList:\n```\n",
            6,
            "`modelList` has no value",
        ),
        (
            f"# Page\n\n{INCLUDE}```multi-instance\ntoolset: x\n```\n",
            5,
            "unsupported form",
        ),
        (
            f"{FRONT_MATTER}# Page\n\n```yaml-helm-values\nmodelList:\n```\n",
            7,
            "`modelList` has no value",
        ),
        (
            f"{FRONT_MATTER}# Page\n\n```multi-instance\ntoolset: x\n```\n",
            6,
            "unsupported form",
        ),
        (
            '# Page\n\n```yaml-helm-values\nextraEnvVarsSecrets:\n  - mine\nmodelList:\n  m:\n    api_key: "{{{{ env.KEY }}}}"\n```\n',
            4,
            "`extraEnvVarsSecrets` is written by the fence",
        ),
        (
            "# Page\n\n```yaml-helm-values\npodLabels:\n  a: b\nextraEnvVarsSecrets:\n  - mine\n---\nsecret:\n  - --from-literal=EXTRA=x\n```\n",
            6,
            "`extraEnvVarsSecrets` is written by the fence",
        ),
    ],
    ids=[
        "include-deployment",
        "include-multi-instance",
        "front-matter-deployment",
        "front-matter-multi-instance",
        "extra-env-var-secrets-with-a-derived-secret",
        "extra-env-var-secrets-with-an-explicit-secret",
    ],
)
def test_a_fence_error_names_the_line_in_the_page_source(
    tmp_path, monkeypatch, text, line, error
):
    monkeypatch.chdir(REPO)
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "index.md").write_text(text)
    with pytest.raises(TabFenceError, match=rf"^index\.md:{line}: {error}"):
        build(
            load_config(
                str(REPO / "mkdocs.yml"),
                docs_dir=str(docs),
                site_dir=str(tmp_path / "site"),
            )
        )


@pytest.mark.parametrize(
    "fence",
    [
        "```yaml-toolset-config\ntoolsets:\n  newrelic:\n    enabled: true\n```\n",
        "```yaml-helm-values\nmodelList:\n  gpt:\n    model: openai/gpt-4.1\n```\n",
    ],
    ids=["yaml-toolset-config", "yaml-helm-values"],
)
def test_a_fence_in_a_snippet_file_fails_the_build_naming_the_file(
    tmp_path, monkeypatch, fence
):
    monkeypatch.chdir(REPO)
    docs = tmp_path / "docs"
    (docs / "snippets").mkdir(parents=True)
    (docs / "index.md").write_text("# Page\n")
    (docs / "snippets" / "setup.md").write_text(f"Configure it:\n\n{fence}")
    # MkDocs loads the hook file as a module of its own, so the error is that module's TabFenceError.
    with pytest.raises(
        Exception, match=r"^snippets/setup\.md:3: unsupported form of a custom fence"
    ) as error:
        build(
            load_config(
                str(REPO / "mkdocs.yml"),
                docs_dir=str(docs),
                site_dir=str(tmp_path / "site"),
            )
        )
    assert type(error.value).__name__ == "TabFenceError"


@pytest.mark.parametrize(
    "include",
    [
        '--8<-- "data-sources/builtin-toolsets/kafka.md"',
        "--8<--\nsnippets/toolset_refresh_warning.md\n--8<--",
        '--8<-- "snippets/toolsets_that_provide_loging.md"',
        '  --8<-- "snippets/toolset_refresh_warning.md"',
    ],
    ids=[
        "outside-snippets",
        "block",
        "missing-snippet",
        "indented-outside-a-cli-field",
    ],
)
def test_an_include_in_a_form_no_page_writes_fails_the_build(
    tmp_path, monkeypatch, include
):
    monkeypatch.chdir(REPO)
    with pytest.raises(
        TabFenceError, match=r"^index\.md:3: unsupported form of an include: ' *--8<--"
    ):
        build_page(tmp_path, f"{include}\n")


REFRESH_WARNING = '--8<-- "snippets/toolset_refresh_warning.md"'


@pytest.mark.parametrize(
    "block, line",
    [
        (f"```markdown\n{REFRESH_WARNING}\n```\n", 4),
        (f"```robusta-region\n{REFRESH_WARNING}\n```\n", 4),
        (
            f"```yaml-toolset-config\ntoolsets:\n  kubernetes/core:\n    enabled: true\n---\ncli: |\n  ```bash\n  {REFRESH_WARNING}\n  ```\n```\n",
            10,
        ),
    ],
    ids=["code-block", "robusta-region", "code-block-in-a-cli-field"],
)
def test_an_include_inside_a_block_fails_the_build(tmp_path, monkeypatch, block, line):
    """pymdownx.snippets would expand it inside the block."""
    monkeypatch.chdir(REPO)
    with pytest.raises(
        TabFenceError,
        match=rf"^index\.md:{line}: unsupported form of an include: ' *--8<--",
    ):
        build_page(tmp_path, block)


def test_an_include_in_a_snippet_file_in_a_form_no_page_writes_fails_the_build(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(REPO)
    docs = tmp_path / "docs"
    (docs / "snippets").mkdir(parents=True)
    (docs / "index.md").write_text("# Page\n")
    (docs / "snippets" / "setup.md").write_text(
        'Configure it:\n\n--8<-- "data-sources/builtin-toolsets/kafka.md"\n'
    )
    with pytest.raises(
        Exception, match=r"^snippets/setup\.md:3: unsupported form of an include"
    ) as error:
        build(
            load_config(
                str(REPO / "mkdocs.yml"),
                docs_dir=str(docs),
                site_dir=str(tmp_path / "site"),
            )
        )
    assert type(error.value).__name__ == "TabFenceError"


TOOLSET = (
    'toolsets:\n  newrelic:\n    enabled: true\n    config:\n      nr_account_id: "1"\n'
)


@pytest.mark.parametrize(
    "fence, line, message",
    [
        (
            f"```yaml-toolset-config\n{TOOLSET}---\ncli:\n```\n",
            10,
            "`cli` has no value",
        ),
        (
            f"```yaml-toolset-config\n{TOOLSET}---\ntest:\n```\n",
            10,
            "`test` has no value",
        ),
        (
            f"```yaml-toolset-config\n{TOOLSET}---\nnamed-secrets: []\n```\n",
            10,
            "`named-secrets` has no value",
        ),
        (
            "```yaml-helm-values\nmodelList:\n  gpt:\n    model: openai/gpt-4.1\n---\ndeployment-values:\n```\n",
            8,
            "`deployment-values` has no value",
        ),
        (
            f"```yaml-toolset-config\n{TOOLSET}---\nsecrets:\n  - --from-literal=X=y\n```\n",
            10,
            "`secrets`: Extra inputs are not permitted",
        ),
        (
            f"```yaml-toolset-config\n{TOOLSET}---\ntest: |\n  holmes toolset list\n  holmes ask hi\n```\n",
            10,
            "`test`: ",
        ),
    ],
    ids=[
        "cli",
        "test",
        "named-secrets",
        "deployment-values",
        "unknown-field",
        "multi-line-test",
    ],
)
def test_a_field_written_with_no_value_or_outside_the_list_fails_the_build_at_its_line(
    tmp_path, monkeypatch, fence, line, message
):
    monkeypatch.chdir(REPO)
    # The fence opens on line 3 of the page.
    with pytest.raises(
        TabFenceError, match=rf"^index\.md:{line}: {re.escape(message)}"
    ):
        build_page(tmp_path, fence)


# A rule whose `apiGroups: [""]`, the core API group, is an empty string that stays accepted.
RULE = 'customClusterRoleRules:\n  - apiGroups: [""]\n    resources: ["pods"]\n    verbs:\n'


@pytest.mark.parametrize(
    "values, path, line",
    [
        ("toolsets:\n", "toolsets", 4),
        ("toolsets: {}\n", "toolsets", 4),
        ("toolsets:\n  newrelic:\n", "toolsets.newrelic", 5),
        ("modelList:\n", "modelList", 4),
        (
            'modelList:\n  gpt:\n    model: openai/gpt-4.1\n    api_key: ""\n',
            "modelList.gpt.api_key",
            7,
        ),
        ("serviceAccount:\n  annotations: {}\n", "serviceAccount.annotations", 5),
        (
            "mcpAddons:\n  aws:\n    enabled: true\n    tolerations: []\n",
            "mcpAddons.aws.tolerations",
            7,
        ),
        (
            'additionalEnvVars:\n  - name: TIMEOUT_SECONDS\n    value: ""\n',
            "additionalEnvVars[0].value",
            6,
        ),
        (f"{RULE}      - get\n      -\n", "customClusterRoleRules[0].verbs[1]", 9),
        (f"{RULE}      - get\n      - null\n", "customClusterRoleRules[0].verbs[1]", 9),
        (f"{RULE}      - get\n  - {{}}\n", "customClusterRoleRules[1]", 9),
        (f"{RULE}      - get\n  - []\n", "customClusterRoleRules[1]", 9),
        ("replicas: 1\n42:\n", "[42]", 5),
        (
            "serviceAccount: &sa\n  create: true\nholmes:\n  <<: *sa\n  name:\n",
            "holmes.name",
            8,
        ),
        # `safe_load` puts merged keys first, so the empty key is `holmes.b`, written at the anchor.
        ("holmes:\n  a: &x\n    b:\n  <<: *x\n", "holmes.b", 6),
    ],
    ids=[
        "toolsets",
        "toolsets-{}",
        "toolset-block",
        "modelList",
        "free-form-map-value",
        "nested-{}",
        "nested-[]",
        "list-entry",
        "list-item",
        "list-item-null",
        "list-item-{}",
        "list-item-[]",
        "int-key",
        "merge-key",
        "merged-key",
    ],
)
def test_a_value_written_with_no_value_fails_the_build(
    tmp_path, monkeypatch, values, path, line
):
    monkeypatch.chdir(REPO)
    # The fence opens on line 3 of the page, so its first values line is 4.
    with pytest.raises(
        TabFenceError, match=rf"^index\.md:{line}: `{re.escape(path)}` has no value"
    ):
        build_page(tmp_path, f"```yaml-toolset-config\n{values}```\n")


DATADOG = 'toolsets:\n  datadog/general:\n    enabled: true\n    config:\n      api_key: "{{ env.DD_API_KEY }}"\n'


@pytest.mark.parametrize(
    "fence",
    [
        f"```yaml-toolset-config {{reuse}}\n{DATADOG}---\nsecret:\n  - --from-literal=DD_API_KEY=x\n```\n",
        f"```yaml-toolset-config {{reuse}}\n{DATADOG}---\nnamed-secrets:\n  - name: dd-ca\n    keys:\n      - --from-file=ca.crt=./ca.crt\n```\n",
        f"```yaml-toolset-config {{reuse}}\n{DATADOG}---\ntest: holmes toolset list\n```\n",
        '```yaml-helm-values {reuse}\nmodelList:\n  gpt:\n    api_key: "{{ env.OPENAI_API_KEY }}"\n---\ndeployment-values: [service-account]\n```\n',
    ],
    ids=["secret", "named-secrets", "test", "deployment-values"],
)
def test_a_reuse_fence_with_a_field_other_than_cli_fails_the_build(
    tmp_path, monkeypatch, fence
):
    monkeypatch.chdir(REPO)
    field = fence.split("---\n")[1].split(":")[0]
    line = fence.split("\n").index("---") + 4
    with pytest.raises(
        TabFenceError, match=rf"^index\.md:{line}: `{field}` is not allowed in a `\{{reuse\}}` fence"
    ):
        build_page(tmp_path, fence)


@pytest.mark.parametrize(
    "fields, line, message",
    [
        ("secret: invalid\n", 10, "`secret`: "),
        (
            "named-secrets:\n  - name: dd-ca\n    keys: 5\n",
            12,
            "`named-secrets[0].keys`: ",
        ),
        (
            "cli: holmes toolset list\ntest: holmes toolset list\n",
            10,
            "Value error, `test` ends a derived CLI tab",
        ),
    ],
    ids=["field", "nested-field", "fields-together"],
)
def test_refused_fields_fail_the_build_at_the_refused_line(
    tmp_path, monkeypatch, fields, line, message
):
    monkeypatch.chdir(REPO)
    # The fence opens on line 3 of the page and its `---` is on line 9.
    with pytest.raises(
        TabFenceError, match=rf"^index\.md:{line}: {re.escape(message)}"
    ):
        build_page(tmp_path, f"```yaml-toolset-config\n{DATADOG}---\n{fields}```\n")


CHART = REPO / "helm" / "holmes"


@pytest.mark.parametrize(
    "path",
    PAGES_WITH_FENCES,
    ids=[str(path.relative_to(DOCS)) for path in PAGES_WITH_FENCES],
)
def test_the_chart_the_kubernetes_schemas_and_holmes_take_every_helm_tab_of_a_page(
    path,
):
    page = path.relative_to(DOCS).as_posix()
    errors = [
        f"{page}:{fence.line_of(error.path)}: {error}"
        for fence in custom_fences.deployment_fences(path.read_text(), page)
        if fence.values
        for error in fence_checks.check_fence(fence.values, fence.environment, CHART)
    ]
    assert not errors, "\n".join(errors)


@pytest.mark.parametrize(
    "values, error",
    [
        (
            {"crdPermissions": {"argoo": True}},
            r"`crdPermissions\.argoo` is not a key path of the chart's values\.yaml$",
        ),
        (
            {
                "mcpAddons": {
                    "github": {
                        "enabled": True,
                        "auth": {"secretName": "s"},
                        "config": {"customCACert": {"enable": True}},
                    }
                }
            },
            r"`mcpAddons\.github\.config\.customCACert\.enable` is not a key path of the chart's values\.yaml$",
        ),
        (
            # The chart's default is a list of strings.
            {
                "mcpAddons": {
                    "kubernetesRemediation": {
                        "enabled": True,
                        "approvalRequiredTools": [{"name": "x"}],
                    }
                }
            },
            r"`mcpAddons\.kubernetesRemediation\.approvalRequiredTools\[0\]\.name` is not a key path of the chart's values\.yaml$",
        ),
        (
            {"additionalEnvVars": [{"value": "30"}]},
            r"the rendered Deployment holmes-holmes does not match its Kubernetes 1\.36 schema at `spec\.template\.spec\.containers\.0\.env\.\d+`: 'name' is a required property",
        ),
        (
            {"tls": {"enabled": True}},
            r"helm template fails: .*tls\.enabled requires tls\.secretName",
        ),
        (
            # Only strict mode refuses a field the schema does not declare.
            {
                "additionalVolumeMounts": [
                    {"name": "x", "mountPath": "/x", "mountPth": "/x"}
                ]
            },
            r"the rendered Deployment holmes-holmes does not match .*: Additional properties are not allowed \('mountPth' was unexpected\)",
        ),
    ],
    ids=[
        "unknown-key",
        "unknown-nested-key",
        "key-in-a-list-of-strings",
        "kubernetes-schema",
        "helm-refuses",
        "undeclared-field",
    ],
)
def test_a_value_the_chart_or_kubernetes_refuses_is_an_error(values, error):
    _, errors = fence_checks.check_chart(CHART, values)
    assert len(errors) == 1 and re.match(error, errors[0]), errors


def test_every_dead_key_is_an_error_of_one_render(monkeypatch):
    """The keys pages have shipped that no template reads, in one fence."""
    render = fence_checks._render
    renders = []

    def counted(values, chart_dir):
        renders.append(values)
        return render(values, chart_dir)

    monkeypatch.setattr(fence_checks, "_render", counted)
    values = {
        "config": {"x": "y"},
        "podLabels": {"team": "sre"},
        "extraVolumes": [{"name": "x", "emptyDir": {"medium": "Memory"}}],
        "customToolsets": {"x": {"enabled": True}},
    }
    assert fence_checks.check_fence(values, {}, CHART) == [
        f"`{key}` is not a key path of the chart's values.yaml" for key in values
    ]
    assert len(renders) == 1


@pytest.mark.parametrize(
    "values",
    [
        {
            "serviceAccount": {
                "annotations": {
                    "eks.amazonaws.com/role-arn": "arn:aws:iam::1:role/holmes"
                }
            }
        },
        {
            "tolerations": [
                {"key": "dedicated", "operator": "Exists", "effect": "NoSchedule"}
            ]
        },
        {"nodeSelector": {"kubernetes.io/os": "linux"}},
        {"toolsets": {"newrelic": {"enabled": True, "config": {"nr_account_id": "1"}}}},
        {
            "mcpAddons": {
                "kubernetesRemediation": {
                    "enabled": True,
                    "approvalRequiredTools": ["run_kubectl_command"],
                }
            }
        },
    ],
    ids=[
        "under-an-empty-mapping",
        "under-an-empty-list",
        "under-null",
        "passed-to-holmes",
        "a-list-of-strings",
    ],
)
def test_any_key_resolves_under_a_free_form_default(values):
    _, errors = fence_checks.check_chart(CHART, values)
    assert errors == []


@pytest.mark.parametrize(
    "values, path",
    [
        ({"serviceAccount": {"annotations": {}}}, "serviceAccount.annotations"),
        ({"createServiceAccount": None}, "createServiceAccount"),
        ({"additionalEnvVars": [None]}, "additionalEnvVars[0]"),
    ],
    ids=["empty-mapping", "null", "null-list-entry"],
)
def test_an_empty_value_is_an_error_off_the_pages_too(values, path):
    assert fence_checks.check_fence(values, {}, CHART) == [f"`{path}` has no value"]


def chart(directory: Path, template: str) -> Path:
    """A chart in `directory` with no values and one template."""
    (directory / "templates").mkdir()
    (directory / "Chart.yaml").write_text(
        "apiVersion: v2\nname: test\nversion: 0.1.0\n"
    )
    (directory / "values.yaml").write_text("")
    (directory / "templates" / "object.yaml").write_text(template)
    return directory


def test_a_rendered_kind_with_no_kubernetes_schema_is_an_error(tmp_path):
    service_monitor = chart(
        tmp_path,
        "apiVersion: monitoring.coreos.com/v1\nkind: ServiceMonitor\nmetadata:\n  name: holmes\nspec: {}\n",
    )
    assert fence_checks.check_fence({}, {}, service_monitor) == [
        "the rendered ServiceMonitor holmes has no Kubernetes 1.36 schema in kubernetes-validate: "
        "kind ServiceMonitor, apiVersion monitoring.coreos.com/v1"
    ]


def test_the_fence_checks_without_helm_fail_saying_what_to_install(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(
        RuntimeError, match=r"the chart checks need Helm on PATH: install Helm"
    ):
        fence_checks.check_fence({}, {}, CHART)


def test_the_fence_checks_without_kubernetes_validate_fail_saying_what_to_install():
    hidden = "import sys; sys.modules['kubernetes_validate'] = None; import docs.fence_checks"
    result = subprocess.run(
        [sys.executable, "-c", hidden], cwd=REPO, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert (
        "the chart checks need kubernetes-validate, a dev dependency: run `poetry install --with dev`"
        in result.stderr
    )


def test_the_keys_a_derived_cli_tab_shows_are_holmes_config_keys():
    assert custom_fences.CLI_CONFIG_KEYS <= set(Config.model_fields)


# A custom YAML toolset, as docs/data-sources/custom-toolsets.md writes one.
YAML_TOOLSET = {
    "description": "View Grafana dashboards",
    "prerequisites": [{"env": ["GRAFANA_URL"]}],
    "tools": [
        {
            "name": "view_dashboard",
            "description": "View a dashboard",
            "command": "curl -s ${GRAFANA_URL}",
        }
    ],
}
KUBERNETES_MCP = {
    "enabled": True,
    "serviceAccount": {"create": True, "name": "k8s-mcp-sa"},
}


def with_tool(**fields) -> dict:
    return {**YAML_TOOLSET, "tools": [{**YAML_TOOLSET["tools"][0], **fields}]}


@pytest.mark.parametrize(
    "values, error",
    [
        (
            {"toolsets": {"kubernetes/core": {"enabeld": True}}},
            r"custom_toolset\.yaml `toolsets\.kubernetes/core`: Holmes refuses it: 1 validation error for ToolsetYamlFromConfig\nenabeld\n  Extra inputs are not permitted",
        ),
        (
            # The class of a YAML tool ignores a key it does not declare.
            {"toolsets": {"grafana": with_tool(timeout=30)}},
            r"custom_toolset\.yaml `toolsets\.grafana`: `tools\[0\]\.timeout` is not a field of YAMLTool$",
        ),
        (
            # Of the prerequisite classes, the one validated from this entry ignores the key.
            {
                "toolsets": {
                    "grafana": {
                        **YAML_TOOLSET,
                        "prerequisites": [{"enf": ["GRAFANA_URL"]}],
                    }
                }
            },
            r"custom_toolset\.yaml `toolsets\.grafana`: `prerequisites\[0\]\.enf` is not a field of ToolsetEnvironmentPrerequisite$",
        ),
        (
            # NewrelicConfig keeps a key it does not declare.
            {
                "toolsets": {
                    "newrelic": {
                        "enabled": True,
                        "config": {
                            "api_key": "k",
                            "account_id": "1",
                            "is_eu_datacentre": True,
                        },
                    }
                }
            },
            r"custom_toolset\.yaml `toolsets\.newrelic\.config`: no config class of the toolset takes it: `is_eu_datacentre` is not a field of NewrelicConfig$",
        ),
        (
            {
                "toolsets": {
                    "prometheus/metrics": {
                        "enabled": True,
                        "subtype": "prometheuss",
                        "config": {"prometheus_url": "http://p:9090"},
                    }
                }
            },
            r"custom_toolset\.yaml `toolsets\.prometheus/metrics\.subtype`: no config class of the toolset has subtype 'prometheuss'$",
        ),
        (
            {
                "toolsets": {
                    "prometheus/metrics": {
                        "enabled": True,
                        "config": {
                            "instances": [
                                {
                                    "name": "prod",
                                    "prometheus_url": "http://p:9090",
                                    "timout": 30,
                                }
                            ]
                        },
                    }
                }
            },
            r"custom_toolset\.yaml `toolsets\.prometheus/metrics\.config` \(instance `prod`\): no config class of the toolset takes it: .*`timout` is not a field of PrometheusConfig",
        ),
        (
            {
                "toolsets": {
                    "newrelic": {"enabled": True, "config": {"instances": "prod"}}
                }
            },
            r"custom_toolset\.yaml `toolsets\.newrelic\.config`: Holmes refuses its instances: `instances` must be a list$",
        ),
        (
            {"toolsets": {"newrelic": True}},
            r"Holmes fails to load custom_toolset\.yaml: TypeError: 'bool' object does not support item assignment$",
        ),
        (
            {"toolsets": {"kubectl-run": {"enabled": True}}},
            r"custom_toolset\.yaml `toolsets\.kubectl-run`: Holmes loads no toolset of this name$",
        ),
        (
            # Holmes renames it with a warning.
            {"toolsets": {"coralogix/logs": {"enabled": True}}},
            r"custom_toolset\.yaml `toolsets\.coralogix/logs`: a deprecated name, which Holmes reads as `coralogix`$",
        ),
        (
            # Holmes keeps the MCP server and drops the toolset, whose misspelled tool field nothing reads.
            {
                "toolsets": {"grafana": with_tool(nmae="x")},
                "mcp_servers": {
                    "grafana": {
                        "description": "Grafana",
                        "config": {
                            "url": "http://grafana-mcp:8000/mcp",
                            "mode": "streamable-http",
                        },
                    }
                },
            },
            r"custom_toolset\.yaml `toolsets\.grafana`: Holmes drops it for `mcp_servers\.grafana`, of the same name$",
        ),
        (
            {
                "mcp_servers": {
                    "grafana": {
                        "description": "Grafana",
                        "config": {
                            "url": "http://grafana-mcp:8000/mcp",
                            "mode": "streamable-http",
                            "verify_sssl": False,
                        },
                    }
                }
            },
            r"custom_toolset\.yaml `mcp_servers\.grafana\.config`: no config class of the toolset takes it: `verify_sssl` is not a field of MCPConfig; StdioMCPConfig: ",
        ),
        (
            # The chart writes the addon's server into custom_toolset.yaml, its oauth
            # passed through; MCPOAuthConfig ignores a key it does not declare.
            {
                "mcpAddons": {
                    "kubernetes": {
                        **KUBERNETES_MCP,
                        "config": {"oauth": {"enabled": True, "client-id": "c"}},
                    }
                }
            },
            r"custom_toolset\.yaml `mcp_servers\.kubernetes\.config`: no config class of the toolset takes it: `oauth\.client-id` is not a field of MCPOAuthConfig; StdioMCPConfig: ",
        ),
        (
            {"modelList": {"gpt": {"modle": "openai/gpt-4.1"}}},
            r"model_list\.yaml `gpt`: Holmes refuses it: 1 validation error for ModelEntry\nmodel\n  Field required",
        ),
    ],
    ids=[
        "built-in-toolset-key",
        "yaml-tool-key",
        "yaml-toolset-prerequisite",
        "config-key-kept-as-extra",
        "subtype",
        "instance-config-key",
        "instances-not-a-list",
        "block-not-a-mapping",
        "removed-toolset",
        "deprecated-toolset-name",
        "toolset-and-mcp-server-of-one-name",
        "mcp-server-config-key",
        "mcp-addon-oauth-key",
        "model-entry-without-model",
    ],
)
def test_a_value_holmes_refuses_is_an_error(values, error):
    errors = fence_checks.check_fence(values, {}, CHART)
    assert len(errors) == 1 and re.match(error, errors[0], re.DOTALL), errors


class Thinking(BaseModel):
    budget_tokens: int


class EntryWithThinking(ModelEntry):
    """A ModelEntry with a nested model, which ModelEntry itself has none of."""

    thinking: Optional[Thinking] = None


def test_a_model_entry_keeps_its_own_extra_keys_and_refuses_an_undeclared_nested_key(
    monkeypatch,
):
    monkeypatch.setattr(fence_checks, "ModelEntry", EntryWithThinking)
    entry = {
        "model": "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
        "aws_region_name": "us-east-1",
    }
    assert (
        fence_checks.check_fence(
            {"modelList": {"sonnet": {**entry, "thinking": {"budget_tokens": 1}}}},
            {},
            CHART,
        )
        == []
    )
    assert fence_checks.check_fence(
        {
            "modelList": {
                "sonnet": {**entry, "thinking": {"budget_tokens": 1, "type": "enabled"}}
            }
        },
        {},
        CHART,
    ) == ["model_list.yaml `sonnet`: `thinking.type` is not a field of Thinking"]


def fence_of(text: str) -> custom_fences.DeploymentFence:
    (fence,) = custom_fences.deployment_fences(f"# Page\n\n{text}", "index.md")
    return fence


@pytest.mark.parametrize(
    "timeout, errors",
    [
        ("45", []),
        (
            "forty-five",
            [
                "custom_toolset.yaml `toolsets.newrelic.config`: no config class of the toolset takes it: "
                "NewrelicConfig: 1 validation error for NewrelicConfig\ntimeout_seconds\n  Input should be a valid integer, "
                "unable to parse string as an integer [type=int_parsing, input_value='forty-five', input_type=str]"
            ],
        ),
    ],
    ids=["integer", "not-an-integer"],
)
def test_holmes_reads_a_config_value_after_substituting_the_fence_environment(
    timeout, errors
):
    """`timeout_seconds` is an int, which `{{ env.NR_TIMEOUT }}` is only once substituted."""
    fence = fence_of(
        "```yaml-toolset-config\n"
        f'additionalEnvVars:\n  - name: NR_TIMEOUT\n    value: "{timeout}"\n'
        "toolsets:\n  newrelic:\n    enabled: true\n    config:\n"
        '      api_key: "{{ env.NR_API_KEY }}"\n      account_id: "1"\n'
        '      timeout_seconds: "{{ env.NR_TIMEOUT }}"\n```\n'
    )
    assert fence.environment == {"NR_API_KEY": "value", "NR_TIMEOUT": timeout}
    assert [
        error.split("\n    For further information")[0]
        for error in fence_checks.check_fence(fence.values, fence.environment, CHART)
    ] == errors


def test_a_placeholder_in_a_variable_is_replaced_as_in_the_values():
    """`url` is a URL, which `http://grafana.<namespace>:8000/mcp` is only once its placeholder is
    replaced, as a reader replaces it."""
    fence = fence_of(
        "```yaml-toolset-config\n"
        'additionalEnvVars:\n  - name: GRAFANA_MCP_URL\n    value: "http://grafana.<namespace>:8000/mcp"\n'
        "mcp_servers:\n  grafana:\n    description: Grafana\n    config:\n"
        '      url: "{{ env.GRAFANA_MCP_URL }}"\n      mode: streamable-http\n```\n'
    )
    assert fence_checks.check_fence(fence.values, fence.environment, CHART) == []


def test_holmes_runs_with_only_the_fence_environment_which_is_then_restored(
    monkeypatch,
):
    monkeypatch.setenv("OPENAI_API_KEY", "from the test process")
    environ = dict(os.environ)
    values = {
        "modelList": {
            "gpt": {"model": "openai/gpt-4.1", "api_key": "{{ env.OPENAI_API_KEY }}"}
        }
    }
    errors = fence_checks.check_fence(values, {}, CHART)
    assert len(errors) == 1 and re.match(
        r"model_list\.yaml `gpt`: Holmes refuses it: ENV var replacement OPENAI_API_KEY does not exist$",
        errors[0],
    ), errors
    assert fence_checks.check_fence(values, {"OPENAI_API_KEY": "value"}, CHART) == []
    assert dict(os.environ) == environ


class Tool(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str
    timeout: int = Field(default=10, alias="timeoutSeconds")


class Server(BaseModel):
    model_config = ConfigDict(extra="ignore")
    tools: list[Tool]
    headers: dict[str, Tool]
    single: Tool | str


def test_the_undeclared_key_walk_pairs_what_was_written_with_what_was_validated():
    """Through lists and mappings of models and a union, an alias taken as the field's name."""
    written = {
        "tools": [{"name": "a", "timeoutSeconds": 5}, {"name": "b", "nmae": "c"}],
        "headers": {"x": {"name": "d", "extra": 1}},
        "single": {"name": "e", "timout": 1},
        "toolz": [],
    }
    assert list(fence_checks._undeclared(written, Server.model_validate(written))) == [
        (("tools", 1, "nmae"), "Tool"),
        (("headers", "x", "extra"), "Tool"),
        (("single", "timout"), "Tool"),
        (("toolz",), "Server"),
    ]


def test_a_non_string_environment_value_is_set_as_a_string_and_the_process_environment_is_restored():
    before = dict(os.environ)
    with fence_checks._environment({"RETRIES": 30, "DEBUG": True}):
        assert dict(os.environ) == {"RETRIES": "30", "DEBUG": "True"}
    assert dict(os.environ) == before


@pytest.mark.parametrize(
    "values, line, message",
    [
        (
            "podAnnotations:\n  team: sre\npodLabelz:\n  team: sre\n",
            6,
            "`podLabelz` is not a key path",
        ),
        (
            'toolsets:\n  newrelic:\n    enabled: true\n    config:\n      api_key: x\n      account_id: "1"\n      timeout_secondz: 3\n',
            10,
            "`timeout_secondz` is not a field of NewrelicConfig",
        ),
        (
            "modelList:\n  gpt:\n    model: openai/gpt-4.1\n  bad:\n    modle: x\n",
            7,
            "model_list.yaml `bad`: Holmes refuses it",
        ),
        # A field the model refuses is blamed, not the entry or the config.
        (
            "modelList:\n  gpt:\n    model: 5\n",
            6,
            "model_list.yaml `gpt`: Holmes refuses it",
        ),
        (
            'toolsets:\n  newrelic:\n    enabled: true\n    config:\n      api_key: x\n      account_id: "1"\n      timeout_seconds: abc\n',
            10,
            "no config class of the toolset takes it",
        ),
        # Helm's message names `tls.enabled` and `tls.secretName`; only the first is written.
        ("tls:\n  enabled: true\n", 5, "helm template fails"),
        # The Deployment's env entry is the values' entry, passed through.
        (
            'additionalEnvVars:\n  - name: A\n    value: a\n  - value: "30"\n',
            7,
            "'name' is a required property",
        ),
        (
            "additionalVolumeMounts:\n  - name: x\n    mountPath: /x\n    mountPth: /x\n",
            5,
            "Additional properties are not allowed",
        ),
        # The chart generates the `kubernetes` server for the addon.
        (
            "mcpAddons:\n  aws:\n    enabled: false\n  kubernetes:\n    enabled: true\n    config:\n      oauth:\n        enabled: true\n        client-id: c\n",
            7,
            "`oauth.client-id` is not a field of MCPOAuthConfig",
        ),
        # The second instance's own key, and a key every instance shares.
        (
            "toolsets:\n  prometheus/metrics:\n    enabled: true\n    config:\n      instances:\n"
            "        - name: prod\n          prometheus_url: http://p:9090\n"
            "        - name: dev\n          prometheus_url: http://d:9090\n          timout: 30\n",
            13,
            "`timout` is not a field",
        ),
        (
            "toolsets:\n  prometheus/metrics:\n    enabled: true\n    config:\n      timout: 30\n      instances:\n"
            "        - name: prod\n          prometheus_url: http://p:9090\n",
            8,
            "`timout` is not a field",
        ),
        (
            "toolsets:\n  prometheus/metrics:\n    enabled: true\n    config:\n      instances:\n"
            "        - name: prod\n          prometheus_url: http://p:9090\n"
            "        - name: dev\n          prometheus_url: [x]\n",
            12,
            "instance `dev`",
        ),
    ],
    ids=[
        "chart-key",
        "toolset-config-key",
        "model-entry",
        "model-entry-field",
        "config-field",
        "helm-names-a-key",
        "kubernetes-schema-env-entry",
        "kubernetes-schema-undeclared-field",
        "addon-mcp-server",
        "instance-key",
        "key-shared-by-instances",
        "instance-field",
    ],
)
def test_an_error_names_the_line_of_the_key_it_refuses(values, line, message):
    """The fence opens on line 3 of the page."""
    fence = fence_of(f"```yaml-helm-values\n{values}```\n")
    (error,) = fence_checks.check_fence(fence.values, fence.environment, CHART)
    assert message in error
    assert fence.line_of(error.path) == line


def test_a_helm_message_that_names_no_key_of_the_values_names_none():
    assert (
        fence_checks._named_path(
            {"tls": {"enabled": True}},
            "Error: boom at holmes/templates/holmes.yaml:3:4",
        )
        == ()
    )
    assert fence_checks._named_path(
        {"tls": {"enabled": True}}, "tls.enabled and tls.secretName"
    ) == ("tls", "enabled")


def test_the_chart_generates_each_mcp_server_for_the_addon_the_blame_names():
    """`_addon_path` matches server names to addon names; every server the chart renders for an
    addon must match that addon."""
    # `mcpAddons.auth` holds the token every addon server shares; it is not an addon.
    addons = {
        name: block
        for name, block in yaml.safe_load((CHART / "values.yaml").read_text())[
            "mcpAddons"
        ].items()
        if name != "auth"
    }
    required = {
        "prefect": {"config": {"apiUrl": "http://prefect:4200/api"}},
        "confluenceMcp": {"config": {"url": "http://c"}},
    }

    def needs(addon):
        return {
            **({"auth": {"secretName": "s"}} if "auth" in addons[addon] else {}),
            **required.get(addon, {}),
        }

    for addon in addons:
        values = {"mcpAddons": {addon: {"enabled": True, **needs(addon)}}}
        render = fence_checks._render(values, CHART)
        assert render.returncode == 0, (addon, render.stderr)
        (configmap,) = [
            document
            for document in yaml.safe_load_all(render.stdout)
            if document
            and document["kind"] == "ConfigMap"
            and document["metadata"]["name"] == "custom-toolsets-configmap"
        ]
        servers = (
            yaml.safe_load(configmap["data"]["custom_toolset.yaml"]).get("mcp_servers")
            or {}
        )
        assert servers, addon
        assert {fence_checks._addon_path(values, server) for server in servers} == {
            ("mcpAddons", addon)
        }, (addon, list(servers))
