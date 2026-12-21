import re
from pathlib import Path

import pytest

from holmes.plugins.toolsets import load_builtin_toolsets

DOCS = Path(__file__).resolve().parents[2] / "docs"
SITE_URL = re.compile(r"https://holmesgpt\.dev/latest/(?P<page>[^#]*?)/?(?:#.*)?$")

TOOLSETS = [t for t in load_builtin_toolsets(dal=None) if t.docs_url]


@pytest.mark.parametrize("toolset", TOOLSETS, ids=lambda t: t.name)
def test_holmesgpt_dev_docs_url_names_a_published_page(toolset):
    match = SITE_URL.match(toolset.docs_url)
    if toolset.docs_url.startswith("https://holmesgpt.dev"):
        assert match, f"{toolset.name}: {toolset.docs_url} is not a /latest/ page link"
        page = match.group("page")
        assert (DOCS / f"{page}.md").exists() or (
            DOCS / page / "index.md"
        ).exists(), f"{toolset.name}: docs/{page}.md does not exist"
