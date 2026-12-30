.PHONY: docs update-deps

# Targets run this uv release through uvx, whatever uv is installed: uv before 0.9.17 cannot read a wait given in days.
UV_VERSION := 0.14.0
PINNED_UV := uvx uv@$(UV_VERSION)

check:
	$(PINNED_UV) run pre-commit run -a

# First deletes each exception under [tool.uv.exclude-newer-package] dated 7 days ago or earlier.
update-deps:
	python3 -c 'import re, datetime as d; p = "pyproject.toml"; old = str(d.datetime.now(d.timezone.utc).date() - d.timedelta(7)); s = open(p, encoding="utf-8").read(); open(p, "w", encoding="utf-8").write(re.sub(r"(?m)^\"?[\w.-]+\"? *= *\"(\d{4}-\d\d-\d\d)T00:00:00Z\".*\n", lambda m: "" if m[1] <= old else m[0], s))'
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
