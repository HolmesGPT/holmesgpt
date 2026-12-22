import re
from pathlib import Path

import markdown
import pytest

from holmes.plugins.toolsets import load_builtin_toolsets

DOCS = Path(__file__).resolve().parents[2] / "docs"
SITE = "https://holmesgpt.dev"
SITE_URL = re.compile(rf"{re.escape(SITE)}/latest/(?P<page>[^#]*?)/?(?:#(?P<anchor>.*))?$")

TOOLSETS = [
    t
    for t in load_builtin_toolsets(dal=None)
    if t.docs_url and t.docs_url.startswith(SITE)
]


def heading_ids(page: Path) -> set[str]:
    html = markdown.markdown(
        page.read_text(), extensions=["toc", "attr_list", "pymdownx.superfences"]
    )
    return set(re.findall(r'<h\d id="([^"]+)"', html))


@pytest.mark.parametrize("toolset", TOOLSETS, ids=lambda t: t.name)
def test_holmesgpt_dev_docs_url_names_a_published_page(toolset):
    match = SITE_URL.match(toolset.docs_url)
    assert match, f"{toolset.name}: {toolset.docs_url} is not a /latest/ page link"
    name = match.group("page")
    page = DOCS / f"{name}.md"
    if not page.exists():
        page = DOCS / name / "index.md"
    assert page.exists(), f"{toolset.name}: docs/{name}.md does not exist"
    anchor = match.group("anchor")
    if anchor:
        assert anchor in heading_ids(page), f"{toolset.name}: no #{anchor} in {page}"
