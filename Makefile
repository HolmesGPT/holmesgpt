.PHONY: docs update-deps upgrade-package

# Targets run this uv release through uvx, whatever uv is installed: uv before 0.9.17 cannot read a wait given in days.
UV_VERSION := 0.14.0
PINNED_UV := uvx uv@$(UV_VERSION)
PRUNE_EXCEPTIONS = $(PINNED_UV) run --no-project --python '>=3.11' scripts/release_wait.py prune pyproject.toml

check:
	$(PINNED_UV) run pre-commit run -a

update-deps:
	$(PRUNE_EXCEPTIONS)
	$(PINNED_UV) lock --upgrade

# Upgrades one package in uv.lock, such as to take a CVE fix sooner.
upgrade-package:
	$(PRUNE_EXCEPTIONS)
	$(PINNED_UV) lock --upgrade-package $(PACKAGE)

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
