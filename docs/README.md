# How to Build Documentation

This file explains how to build and serve the HolmesGPT documentation locally.

## Prerequisites

- Python 3.11–3.13 (see [contributor prerequisites](../CONTRIBUTING.md)); the documentation CI uses Python 3.11
- Poetry

## Installation

Install MkDocs and required dependencies using poetry:

```bash
poetry install --with=dev
```

## Building Documentation

### Development Server

To serve the documentation locally with live reload:

```bash
# From the repository root (serves on http://127.0.0.1:7000)
poetry run mkdocs serve --dev-addr=127.0.0.1:7000

# Or specify a different port
poetry run mkdocs serve --dev-addr=127.0.0.1:8001
```

The documentation will be available at `http://127.0.0.1:7000` (or the port you specified).

### Build Static Site

To build the static documentation site:

```bash
poetry run mkdocs build
```

This creates a `site/` directory with the built documentation.

### Strict Mode

To check for warnings and broken links:

```bash
poetry run mkdocs serve --strict
```

This will stop the build if there are any warnings.

## Configuration

The documentation is configured via `mkdocs.yml` in the repository root:

- **Source directory**: `docs/`
- **Theme**: Material for MkDocs
- **Navigation**: Defined by the `.nav.yml` file in each `docs/` directory (awesome-nav)

## File Organization

```
docs/
├── index.md                    # Homepage
├── installation/               # Installation guides
├── ai-providers/              # AI provider configuration
├── data-sources/              # Data source documentation
├── development/               # Development guides
├── reference/                 # Reference documentation
├── usage/                     # Usage guides
├── snippets/                  # Reusable content snippets
└── assets/                    # Images and static files
```

## Writing Documentation

### Markdown Guidelines

- Use ATX-style headers (`#`, `##`, `###`)
- Include relative links to other documentation pages
- Use code blocks with language specification
- Add alt text for images

### Navigation

To add a new page to the site navigation, add it to the `.nav.yml` file in the page's directory (for example `docs/reference/.nav.yml`). A page missing from every `.nav.yml` is still built and published, but appears in no menu.

### Snippets

Reusable content is stored in `docs/snippets/` and can be included using:

```markdown
--8<-- "snippets/filename.md"
```

### Links

Use relative links for internal documentation:

```markdown
[Link text](../other-section/page.md)
```

## Excluding Files

Files and directories are not published if they match a pattern in `exclude_docs` in `mkdocs.yml` (for example `_*`, `/design/`, `snippets/`, `README.md`). Add a pattern there to keep a page out of the site.

## Common Issues

### Broken Links
- Run `poetry run mkdocs serve --strict` to identify broken links
- Ensure all relative links use `.md` extension
- Check that linked files exist

### Missing Navigation
- Pages missing from every `.nav.yml` are still published but appear in no menu
- Add each page to the `.nav.yml` file in its directory, or list it in `exclude_docs` if it should not be published

### Asset Loading
- Place images in `docs/assets/`
- Use relative paths from the current page

## Deployment

The site is versioned with [mike](https://github.com/jimporter/mike) and published to the `gh-pages` branch by the `Build and Deploy HolmesGPT Documentation` workflow (`.github/workflows/build-and-deploy-docs.yaml`):

- A push to `master` runs `mike deploy --push dev`, which publishes the unreleased docs under `/dev/`.
- A stable release tag (`X.Y.Z`, without `alpha`, `beta` or `rc`) runs `mike deploy --push --update-aliases <version> latest` and `mike set-default --push latest`, which publishes `/<version>/`, points `/latest/` at it and makes `latest` the default.
- A manual run of the workflow from `master` rebuilds every published version with the current docs toolchain (`scripts/rebuild-published-docs.sh`), refuses a rebuild that changes anything but theme assets, and pushes `gh-pages`.

Do not run `mkdocs gh-deploy`: it overwrites the `gh-pages` branch and removes every published version. To preview locally, use `mkdocs serve`.
