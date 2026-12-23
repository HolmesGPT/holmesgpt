import re
from pathlib import Path

import markdown
import pytest
from mkdocs.config import load_config
from mkdocs.structure.files import get_files

from holmes.plugins.toolsets import load_builtin_toolsets

REPO = Path(__file__).resolve().parents[2]
SITE = "https://holmesgpt.dev"
SITE_URL = re.compile(rf"{re.escape(SITE)}/latest/(?P<page>[^#]*?)/?(?:#(?P<anchor>.*))?$")

TOOLSETS = [
    t
    for t in load_builtin_toolsets(dal=None)
    if t.docs_url and t.docs_url.startswith(SITE)
]


# The pages the site publishes, by URL path: mkdocs leaves out `exclude_docs`.
PAGES = {
    f.url: Path(f.abs_src_path)
    for f in get_files(load_config(str(REPO / "mkdocs.yml"))).documentation_pages()
}


def heading_ids(page: Path) -> set[str]:
    html = markdown.markdown(
        page.read_text(), extensions=["toc", "attr_list", "pymdownx.superfences"]
    )
    return set(re.findall(r'<h\d id="([^"]+)"', html))


@pytest.mark.parametrize("toolset", TOOLSETS, ids=lambda t: t.name)
def test_holmesgpt_dev_docs_url_names_a_published_page(toolset):
    match = SITE_URL.match(toolset.docs_url)
    assert match, f"{toolset.name}: {toolset.docs_url} is not a /latest/ page link"
    page = PAGES.get(match.group("page") + "/")
    assert page, f"{toolset.name}: {toolset.docs_url} is not a published page"
    anchor = match.group("anchor")
    if anchor:
        assert anchor in heading_ids(page), f"{toolset.name}: no #{anchor} in {page}"
