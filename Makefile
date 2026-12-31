.PHONY: docs update-deps check-wait check-pins

# Targets run this uv release through uvx, whatever uv is installed: uv before 0.9.17 cannot read a wait given in days.
UV_VERSION := 0.14.0
PINNED_UV := uvx uv@$(UV_VERSION)
# check-wait imports tomllib, which needs Python 3.11, and the project also supports 3.10; update-deps uses the same interpreter.
PYTHON_311 := $(PINNED_UV) run --no-project --python '>=3.11' python

check:
	$(PINNED_UV) run pre-commit run -a

# An exception line under [tool.uv.exclude-newer-package]. update-deps deletes such a line once the wait has passed
# its date, and CI's check-wait accepts no other form.
export EXCEPTION_LINE := (?m)^"[\w.-]+" *= *"(\d{4}-\d\d-\d\d)T00:00:00Z".*\n

# Fails on a wait under 7 days, on an exception that is not such a line dated no later than tomorrow, on either
# setting anywhere but directly under [tool.uv], and on a uv.toml. uv reads a wait on an index entry for that index,
# one in [tool.uv.pip] for `uv pip` commands, and a uv.toml in place of [tool.uv].
check-wait:
	$(PYTHON_311) -c 'import os, re, tomllib, datetime as d; s = open("pyproject.toml", encoding="utf-8").read(); doc = tomllib.loads(s); uv = doc["tool"]["uv"]; latest = f"{d.datetime.now(d.timezone.utc).date() + d.timedelta(1)}T00:00:00Z"; \
	assert not os.path.exists("uv.toml"), "remove uv.toml and set the uv settings under [tool.uv]"; \
	assert int(uv["exclude-newer"].removesuffix(" days")) >= 7, "set exclude-newer to 7 days or more"; \
	left = tomllib.loads(re.sub(os.environ["EXCEPTION_LINE"], "", s))["tool"]["uv"].get("exclude-newer-package"); \
	assert not left and all(v <= latest for v in uv.get("exclude-newer-package", {}).values()), "write each exception on its own line as \"<package>\" = \"YYYY-MM-DDT00:00:00Z\", dated no later than tomorrow"; \
	find = lambda v, at: [p for k, x in (v.items() if isinstance(v, dict) else enumerate(v) if isinstance(v, list) else ()) for p in ([f"{at}{k}"] if k in ("exclude-newer", "exclude-newer-package") else find(x, f"{at}{k}."))]; \
	extra = [p for p in find(doc, "") if p not in ("tool.uv.exclude-newer", "tool.uv.exclude-newer-package")]; \
	assert not extra, "set exclude-newer and exclude-newer-package only directly under [tool.uv], not at " + ", ".join(extra)'

# The lowest Python uv.lock supports, from its requires-python: check-pins resolves the lock from there up.
LOCK_PYTHON = $(shell sed -n 's/^requires-python = "[=>]=\([0-9.]*[0-9]\).*/\1/p' uv.lock)
# Fails a version in uv.lock that the wait and its exceptions don't allow, however the lock was made.
check-pins:
	pins=$$(mktemp) && trap 'rm -f "$$pins"' EXIT && \
	$(PINNED_UV) export --quiet --frozen --all-groups --all-extras --no-hashes --no-emit-project -o "$$pins" && \
	$(PINNED_UV) pip compile --quiet --universal --python-version $(LOCK_PYTHON) "$$pins" > /dev/null

# First deletes each exception the wait has passed.
update-deps:
	$(PYTHON_311) -c 'import os, re, tomllib, datetime as d; p = "pyproject.toml"; s = open(p, encoding="utf-8").read(); days = int(tomllib.loads(s)["tool"]["uv"]["exclude-newer"].removesuffix(" days")); old = str(d.datetime.now(d.timezone.utc).date() - d.timedelta(days)); open(p, "w", encoding="utf-8").write(re.sub(os.environ["EXCEPTION_LINE"], lambda m: "" if m[1] <= old else m[0], s))'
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
