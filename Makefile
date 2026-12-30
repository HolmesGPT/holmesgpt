.PHONY: docs update-deps check-wait

# Targets run this uv release through uvx, whatever uv is installed: uv before 0.9.17 cannot read a wait given in days.
UV_VERSION := 0.14.0
PINNED_UV := uvx uv@$(UV_VERSION)
# scripts/dependency_wait.py imports tomllib, which needs Python 3.11, and the project also supports 3.10.
PYTHON_311 := $(PINNED_UV) run --no-project --python '>=3.11' python

check:
	$(PINNED_UV) run pre-commit run -a

# Fails when the wait on new package versions, or an exception to it, is not as the script describes.
check-wait:
	$(PYTHON_311) scripts/dependency_wait.py check

# First deletes each exception the wait has passed.
update-deps:
	$(PYTHON_311) scripts/dependency_wait.py prune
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
