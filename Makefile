.PHONY: docs update-deps

# uv older than 0.9.17 ignores a wait in days, so run this release whichever uv is first on PATH.
UV_VERSION := 0.14.0
PINNED_UV := uvx uv@$(UV_VERSION)

check:
	$(PINNED_UV) run pre-commit run -a

update-deps:
	$(PINNED_UV) run --no-project --python '>=3.11' scripts/release_wait.py prune pyproject.toml
	$(PINNED_UV) lock --upgrade

test-llm-ask-holmes:
	$(PINNED_UV) run pytest tests/llm/test_ask_holmes.py -n 6 -vv

test-without-llm:
	$(PINNED_UV) run pytest tests -m "not llm"

docs:
	$(PINNED_UV) run mkdocs serve --dev-addr=127.0.0.1:7000

docs-build:
	$(PINNED_UV) run mkdocs build

docs-strict:
	$(PINNED_UV) run mkdocs serve --dev-addr=127.0.0.1:7000 --strict
