# Development

This page is for people changing bacmap itself. The golden rules are in `AGENTS.md`; this is the
practical workflow.

## 1. Environment

```bash
pixi install          # runtime environment
pixi install -e dev   # tests/lint/mypy/contracts/docs
pixi shell
```

Never use the system Python for tests: `pixi run -e dev test` (without `-e dev`, pytest may fall
back to a Python without DBOS).

```bash
pixi run -e dev test          # pytest; current baseline 3527 passed
pixi run -e dev lint          # ruff (src + tests)
pixi run -e dev typecheck     # mypy on src/bacmap
pixi run -e dev contracts     # import-linter (6 contracts)
pixi run -e dev docs-build    # mkdocs (English + Chinese)
pixi run -e web web-install   # npm ci for the Vue console
pixi run -e web web-build     # rebuild static/console (commit the result)
```

All five must be green before a change is considered done. CI runs the same order;
the `web` job rebuilds the console and checks it matches the committed assets. The `web`
environment pins Node to 26.x (`nodejs = "26.*"` in `pixi.toml`, patch locked by `pixi.lock`) so
local and CI builds stay byte-identical; `static/console/` is marked generated in `.gitattributes`
(no text diff; on merge conflicts rebuild instead of merging text).

## Debug mode (development only)

For local feature testing, use the environment variable:

```bash
BACMAP_DEBUG=1 bacmap start web --host 127.0.0.1
BACMAP_DEBUG=1 bacmap start mcp --profile local-trusted
BACMAP_DEBUG=1 bacmap research ...
```

You can also persist it in `$BACMAP_HOME/config.toml` instead of prefixing every command:

```toml
[debug]
enabled = true
```

The environment variable takes precedence: `BACMAP_DEBUG=0` temporarily disables a file-enabled
debug mode.
It disables Web auth/CSRF, plan confirmation, task approvals, the four gates, MCP Profile
data-class ceilings (all profiles see D4), Research Claim/publication gates, and the
sandbox fallback. Every entry point prints a warning.

**Hard boundary:** debug mode (environment variable or configuration file) does **not** allow D3/D4 payloads to be sent to a cloud LLM
endpoint (ADR-16). Do not set it in production or on a shared host. Without the flag, all
controls above remain fail-closed.

## 2. Dependency direction

```text
core ← store ← tools ← workflow ← tasks ← application ← interfaces
```

Hard rules:

- `core`, `store`, `tools` may not import `agent`, `tasks`, `interfaces`, `workflow`.
- DBOS only in `tasks.engine`.
- MCP SDK only in `interfaces.mcp`, `store.knowledge`, `agent.llm`.
- pydantic-ai only in `agent.llm`.

Run `pixi run -e dev contracts` after touching imports. `tests/unit/test_import_boundaries.py`
also enforces the rules.

## 3. Adding a task type

1. Add the value to `TaskType` in `tasks/spec.py`.
2. Define a params model in `tasks/params.py` (plannable) or `tasks/records.py` (record).
3. Add a `@DBOS.workflow()` and `@DBOS.step()` in `tasks/engine/dbos_engine.py`; register it in
   `TaskEngine.submit` and the approval finalizer map if it needs a signature.
4. Add gates if the outcome is a claim (`tasks/gates.py`).
5. Expose it through the intended interface (plan model, CLI, Web, MCP); never add a direct store
   write.
6. Add tests for success, failure, gate rejection, recovery/idempotency and redaction.
7. Document it in this site (guide + reference) and add a frozen-doc revision if a frozen decision
   changes.

## 4. Adding a pipeline capability

Genome-only analysis belongs in an external tool (ADR-20), not in bacmap:

1. Implement/validate it in `gside`/`gspec`/`gmlst`.
2. Add an `.smk` rule + adapter/parser under `workflow/`.
3. Extend the summary schema and ingest if the result is evidence.
4. Add fixtures/gold-standard comparisons.
5. Bump the deployed workflow hash automatically via content; no manual step.
6. Update docs and evidence.

## 5. Adding a tool

1. Add a strict pydantic input model (`extra="forbid"`) in `tools/models.py` (with a tool
   description in `TOOL_DESCRIPTIONS`); the JSON Schema for MCP/chat is generated from it.
2. Implement the handler. It returns a `ToolResult` envelope (`ok/data/error/evidence`) by
   the typed path; legacy dict→JSON helpers stay JSON strings and are wrapped by
   `tools/typed.py`.
3. Register it in `tools/registry.py` with `effect`, `trust_layer`, `output_data_class` and the
   input model. Write tools must not be registered into MCP directly.
4. Add tests for happy path, invalid input (enum/extra fields), typed `ToolResult` envelope and
   data-class behaviour.
5. Update [Tool registry](../reference/tools.md) and the MCP docs if visibility changes.

```python
# tools/models.py
class BioMyToolInput(ToolInput):          # extra="forbid"
    target: str
    mode: Literal["fast", "full"] = "fast"

# tools/registry.py
("bio_my_tool", models.BioMyToolInput, my_module.my_tool),
"bio_my_tool": (TrustLayer.L2, Effect.COMPUTE, DataClass.D3, False),
```

## 6. Database changes

- Add a numbered migration; never edit a published one.
- Baseline migrations use `CREATE TABLE IF NOT EXISTS` for legacy adoption.
- Run migrations in one `BEGIN IMMEDIATE`; backup first (the helper does this).
- Add a test that opens an old schema and migrates it.
- Update the storage/data-model docs and backup notes.

## 7. Tests and fixtures

```text
tests/unit/        fast, deterministic; mock external binaries/DBOS (the current suite)
tests/fixtures/    gold-standard data and sample summaries
dev/               local-only research notes/scripts (not committed)
```

Guidelines:

- Do not delete tests for retained functionality to make a change pass.
- For a behavior change, first add a failing test that expresses the new contract.
- Use `monkeypatch` for paths/DBOS/network; never touch the real `BACMAP_HOME`.
- Keep tests independent; DBOS tests must call `shutdown_dbos()` in teardown.
- Update the baseline in `AGENTS.md`, the frozen revision and CHANGELOG only for legitimate
  functional deletions, with the reason recorded.

## 8. Documentation

- English is the default; Chinese is `*.zh.md` (same directory, same relative links).
- The site uses `mkdocs-static-i18n`: English at `/`, Chinese at `/zh/`.
- Add a page to `mkdocs.yml` nav and translate the label in `nav_translations`.
- Use relative `.md` links; the build is checked with `mkdocs build --strict`.
- For frozen decisions, add a `v1.9.x` revision row (reason, evidence, migration cost) and a
  matching `dev/research-framework-evidence.md` section.
- Run `pixi run -e dev docs-build` before committing.

## 9. Versioning

- Program version: `pyproject.toml` / `pixi.toml` (currently 0.1.13), changed only by explicit
  release decision.
- Frozen design revision: the title and revision table in
  `docs/concepts/frozen-design.zh.md` (v1.10.100), independent of the program version.
- Test baseline: `AGENTS.md` rule 7 (currently 3527).

## 10. Commit checklist

```bash
pixi run -e dev test
pixi run -e dev lint
pixi run -e dev typecheck
pixi run -e dev contracts
pixi run -e dev docs-build
git status --short
```

Do not commit secrets (`BACMAP_*_TOKEN`, API keys), `dev/` research notes, `site/`, or generated
caches.
