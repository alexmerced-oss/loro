# Known Bugs And Fix Queue

Generated 2026-11-24 from a live incident on the reference workstation. Each entry has a severity,
the verified symptom, the root cause, the evidence, a reproduction, the files to change, candidate
fixes, and acceptance criteria. Work top down. Add the regression test before the fix: none of the
entries below are caught by the current suite, which is why they shipped.

- Repository commit: `a6925a0` (`Release 0.23.0`), branch `main`
- Package: distribution `loro-agent` 0.23.0, import package `loro`, console scripts `loro` and `loro-webmcp`
- Environment: repo `.venv` (Python 3.12) for development, `pyenv 3.14.5` for the deployed CLI

## Baseline measured before writing this document

| Check | Command | Result |
|---|---|---|
| Unit + integration suite | `.venv/bin/pytest -q -x` | 1004 passed, 30 skipped, 62 warnings, 313.98s |
| Lint | `.venv/bin/ruff check src tests` | clean, all checks passed |
| Types | `.venv/bin/mypy src/loro` | clean, 156 source files |
| Entry points | import of `loro.cli:app` and `loro.webmcp_server:main` | both resolve |

A green suite is the baseline, not a contradiction: BUG-001 is an environment-level collision that no
in-process test observes, and BUG-002 to BUG-004 are deprecation and error-reporting defects.

---

## BUG-001 (P0): the `loro` import package collides with the PyPI distribution `loro`

### Symptom

```
$ loro --version
  File ".../site-packages/loro/cli/core.py", line 15, in <module>
    from loro import __version__
ImportError: cannot import name '__version__' from 'loro' (.../site-packages/loro/__init__.py)
```

The failure looks like a missing version string. It is not. The entire package has been partially
replaced by an unrelated project that owns the same import name, and only one file was actually
overwritten.

### Root cause

This repository ships a top-level import package named `loro` and a `loro` console script:

```toml
[project.scripts]
'loro' = "loro.cli:app"
loro-webmcp = "loro.webmcp_server:main"
```

PyPI distribution `loro` (the Python bindings for the Loro CRDT, theirs is `loro-py` at loro.dev)
also ships a top-level package named `loro`. The two distributions have different names
(`loro-agent` here, `loro` there), so pip detects no conflict and prints no warning, while the import
namespace is identical and the last install wins per file.

Exactly one path is claimed by both wheels:

```
loro/__init__.py
```

The CRDT wheel's file list is `loro/__init__.py`, `loro/__init__.pyi`,
`loro/loro.cpython-314-x86_64-linux-gnu.so`, `loro/py.typed`. This project's wheel has 180 files
under `loro/`, and `loro/__init__.py` is the only place that defines `__version__`. So the CRDT
install replaces that one file, adds a compiled extension, and leaves the other 179 files intact.
The resulting tree imports as a hybrid that satisfies neither project.

Five modules import the version at module scope, so the single overwritten file takes down the CLI,
evidence bundling, the agraph executor, telemetry, and release readiness all at once:

- `src/loro/cli/core.py:15`
- `src/loro/evidence.py:29`
- `src/loro/agraph/execute.py:19`
- `src/loro/telemetry.py:65`
- `src/loro/release_readiness.py:9`

### Evidence from the incident

On the reference workstation (`pyenv 3.14.5`):

- `site-packages` simultaneously held `loro_agent-0.19.2.dist-info` and `loro-1.18.0.dist-info`.
- `site-packages/loro/__init__.py` contained the CRDT module (no `__version__`), and
  `loro/loro.cpython-314-x86_64-linux-gnu.so` sat beside this project's own modules.
- `loro --version` raised the `ImportError` above.
- pip raised no conflict warning during the install.
- Recovery was to uninstall both distributions and reinstall this project: `pip install -U
  loro-agent` restores `__init__.py` from his own published wheel, and rebuilding a local wheel from
  the repo (`pip wheel --no-deps .`) is the fallback for testing unreleased commits. After that,
  `loro --version` reports `loro 0.23.0` and no foreign `.so` remains.

### Reproduction (verified end to end)

```bash
python -m venv /tmp/repro
/tmp/repro/bin/pip install --no-deps loro_agent-0.23.0-py3-none-any.whl
/tmp/repro/bin/pip install typer rich pydantic pydantic-settings httpx structlog \
    pyyaml jsonschema tomli-w keyring click

/tmp/repro/bin/loro --version                                  # loro 0.23.0

/tmp/repro/bin/pip install loro                                # loro-dev CRDT bindings
/tmp/repro/bin/loro --version                                  # ImportError: cannot import name '__version__'
/tmp/repro/bin/python -c "import loro; print(hasattr(loro, '__version__'))"   # False
```

Install the runtime dependencies first. With `--no-deps` alone the first run fails earlier on
`typer`, which hides the real cause.

### Blast radius

Any environment where something installs `loro` into the same interpreter: a stray
`pip install loro`, a dependency that pulls it, an automated "update all installed tools" sweep that
resolves `loro` from PyPI, a fresh CI image that helpfully installs it, or a user following loro.dev
docs in the same virtual environment. The deployed CLI on the reference workstation was hit exactly
this way, with no user edit to any file.

### Fix options

**A. Rename the import package to `loro_agent` (recommended).** Keep the `loro-agent` distribution
name and the `loro` / `loro-webmcp` console scripts; only the import package changes. This removes
the collision permanently rather than detecting it. Scope:

- `src/loro/` to `src/loro_agent/`, and every `import loro` / `from loro import ...` across 180
  modules plus `tests/`
- `[project.scripts]` targets, `[tool.coverage.run] source`, packaging config in `pyproject.toml`
- entry point targets, the webui bundle, and the docs tree
- one deprecation note in `docs/compatibility.md` naming the old import path and the new one

**B. Keep the names and make the collapse loud.** Three parts, useful even if A is taken:

1. `src/loro/__init__.py` resolves `__version__` from `importlib.metadata.version("loro-agent")`
   instead of a hardcoded literal (see BUG-002).
2. A sentinel check in `__init__.py`: if `loro/cli` is not a directory next to it, raise a
   `RuntimeError` that names the collision and the remedy, instead of a bare `ImportError`.
3. `scripts/check_import_namespace.py`: fail if any installed distribution other than `loro-agent`
   lists `loro/__init__.py` in its `RECORD`. Wire it into `.github/workflows/ci.yml`.

**C. Do nothing in packaging, document only.** Not acceptable: the failure mode is silent at install
time and destroys a working CLI.

### Acceptance criteria

- `tests/test_distribution_namespace.py` asserting `importlib.metadata.version("loro-agent")`
  resolves, `loro.__version__` equals the `pyproject.toml` version, and no other installed
  distribution claims `loro/__init__.py`.
- `scripts/check_import_namespace.py` exits non-zero when the CRDT wheel is co-installed and zero on
  a clean install, and runs in CI.
- The user-facing error, if B2 is implemented, is documented verbatim in `docs/compatibility.md`.
- If A is chosen: `python -c "import loro_agent; print(loro_agent.__version__)"` works, `loro
  --version` still works, and the full suite is green.

---

## BUG-002 (P2): version resolution is eager and unguarded

**Files:** `src/loro/cli/core.py:15`, `src/loro/evidence.py:29`, `src/loro/agraph/execute.py:19`,
`src/loro/telemetry.py:65`, `src/loro/release_readiness.py:9`

**Cause:** every site does `from loro import __version__` at module import time. A missing or
replaced `__init__.py` therefore surfaces as an `ImportError` from an arbitrary deep module, with no
hint about what actually went wrong. `release_readiness.py` and `evidence.py` also embed the value in
generated artifacts, so a wrong version silently propagates into evidence bundles.

**Fix:** add `src/loro/_version.py` with a single resolver:

```python
from importlib.metadata import PackageNotFoundError, version

_DISTRIBUTION = "loro-agent"
UNKNOWN = "0.0.0+unknown"


def resolve_version() -> str:
    try:
        return version(_DISTRIBUTION)
    except PackageNotFoundError:
        return UNKNOWN
```

Re-export the result from `__init__.py`, and import `__version__` from `loro._version` in the five
sites. Keep one source of truth: `__init__.py` should not carry its own literal.

**Acceptance:** a unit test that monkeypatches `importlib.metadata.version` to raise
`PackageNotFoundError` and asserts import still succeeds with `UNKNOWN`, plus a test that the running
version matches `pyproject.toml` so a release bump cannot drift.

---

## BUG-003 (P3): deprecated FastAPI startup and shutdown hooks

**File:** `src/loro/webui/server.py:327` (`@app.on_event("startup")`), `:331` (`@app.on_event("shutdown")`)

**Cause:** `on_event` is deprecated in current FastAPI, and the suite emits the warning five times per
run:

```
server.py:331: DeprecationWarning: on_event is deprecated, use lifespan event handlers instead.
```

The pin is `fastapi>=0.115,<1`, so a minor release inside the allowed range can remove the hook and
break the local web UI with no packaging change.

**Fix:** move both handlers into an `asynccontextmanager` lifespan function and pass
`lifespan=` to `FastAPI(...)`. Keep the same ordering (startup before serving, shutdown after
draining in-flight work).

**Acceptance:** the `pytest -q` warnings summary no longer lists `on_event`, and a `TestClient`
context-manager test asserts the lifecycle runs once per client.

---

## BUG-004 (P3): MCP client-credentials profile omits `issuer`

**File:** `src/loro/mcp/client.py:570`

**Cause:** `ClientCredentialsOAuthProvider(...)` is constructed without `issuer`. MCP warns that the
argument becomes required in 3.0, and more importantly that omitting it lets the MCP server decide
which authorization server receives the client's credentials. That is a credential-redirection risk,
not only a deprecation.

**Fix:** derive the issuer from the configured server URL or the profile, pass it explicitly, and fail
closed with `MCPClientError` when no issuer can be derived rather than letting the remote decide.

**Acceptance:** a test asserting the provider is constructed with an issuer, and a test asserting an
incomplete profile raises `MCPClientError` instead of sending credentials.

---

## Verified not bugs (do not re-report)

- The 30 skipped tests are integration and conditional skips (containers, Postgres, Polaris, `npm`
  absence, Windows path case sensitivity). Run `pytest -q -rs` for the list.
- PyPI `loro` at 1.x is a different project (the Loro CRDT Python bindings, loro.dev). It is not a
  newer release of this repository and must never be used to update this tool.
- The deployed CLI on the reference workstation was at `loro-agent` 0.19.2 while the repo was at
  0.23.0, so that environment was simply stale, not broken. It has been rebuilt from a local wheel of
  this commit and now reports `loro 0.23.0`.

## Verification commands

```bash
cd ~/development/apps-and-tools/data-projects/Loro
.venv/bin/ruff check src tests
.venv/bin/mypy src/loro
.venv/bin/pytest -q -x
~/.pyenv/versions/3.14.5/bin/loro --version
~/.pyenv/versions/3.14.5/bin/python -c "import loro; print(loro.__version__, loro.__file__)"
```

## Agent work tracking

Reviewed 2026-11-24 at `336a7c3`. Incident report and source inspection. The checkout declares 0.23.0. Its existing development environment reports installed distribution metadata 0.21.0, so use a freshly built wheel for packaging evidence.

Claim a row by entering your name or task ID and setting the status to **In progress**. Use **Blocked** with the missing dependency if needed. Set **Done** after the acceptance check passes and record the fix commit or PR, the command or manual check, and its result. If a newer revision already resolves the item, record that evidence and close it. Keep status in this table.

| ID | Priority | Status | Owner | Fix and verification |
| --- | --- | --- | --- | --- |
| BUG-001 | P0 | Done | — | `9209000`. Real Loro and CRDT wheels installed successfully in both orders in clean Python 3.12 environments. Both console entry points passed. Merced AI dispatched to the installed wheel using the mock provider. |
| BUG-002 | P2 | Done | — | `9209000`. Wheel distribution metadata, CLI and bundled release contract agree on 0.23.0. Release metadata check passed. |
| BUG-003 | P3 | Done | — | `09a5f32`. The scheduler restart regression passed across two consecutive app lifecycles with bounded shutdown. |
| BUG-004 | P3 | Done | — | `9209000`. 11 MCP SDK tests passed, including the derived issuer and explicit issuer path. |

Work BUG-001 and BUG-002 together. Validate co-installation in both install orders. A clean interpreter alone cannot establish that both distributions can coexist. Follow the per-issue acceptance criteria above.
