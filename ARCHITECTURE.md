# Loro Architecture

> Architecture baseline: Loro `0.12.0`. This document describes implemented components and their
> intended boundaries; the [Project Status](docs/project-status.md) and machine-readable
> [support matrix](docs/support-matrix.json) determine which components are stable or experimental.

Loro is a Python CLI agent harness for enterprise coding, governed data access, and productivity artifact generation. Its architecture is intentionally layered so the terminal UX, runtime loop, tools, memory, governance integrations, and artifacts can evolve independently.

## System Context

```mermaid
flowchart LR
  User["Enterprise user"] --> CLI["Loro CLI / TUI"]
  Browser["Local browser"] --> WebUI["Optional Web UI / API"]
  WebUI --> Runtime
  Chat["Signed chat platforms / bridges"] --> Gateway["Bounded channel gateway"]
  Gateway --> CLI
  Vault["OS credential service"] --> Models
  Vault --> Gateway
  Identity["Managed identity assertion"] --> CLI
  CLI --> Runtime["Agent runtime"]
  Runtime --> Models["Model provider adapters"]
  Runtime --> Tools["Typed tool registry"]
  Runtime --> MCP["MCP dual-era client/server adapter"]
  Runtime --> Skills["Agent Skills loader"]
  Runtime --> Mailbox["Cross-session mailbox"]
  Runtime --> Memory["Memory subsystem"]
  Runtime --> Artifacts["Artifact generators"]
  Runtime --> Audit["Audit log"]
  CLI --> AGraph["AGS validator, policy, scheduler"]
  AGraph --> Runtime
  AGraph --> Approvals["Identity-bound gates"]
  AGraph --> Audit
  Tools --> Files["File tools"]
  Tools --> Shell["Shell tools"]
  Tools --> Git["Git tools"]
  Tools --> Polaris["Polaris wrapper"]
  Memory --> Local["Local memory"]
  Memory --> Shared["Shared enterprise memory"]
  Shared --> Postgres["Postgres backend"]
  Shared --> Iceberg["Iceberg backend"]
  Polaris --> Catalog["Apache Polaris / Iceberg REST catalog"]
```

## Package Layout

- `loro_agent.cli`: Typer command surface and command-specific orchestration, one module per command
  family (`core`, `setup`, `memory`, `mcp`, `data`, `audit`, `runs`, ...), assembled in
  `loro/cli/__init__.py`. No module exceeds 1,000 lines; `tests/golden/` snapshots every `--help`
  screen and `--json` output shape so refactors cannot change the user-facing surface.
- `loro_agent.runtime`: task runtime, memory recall, audit events, and session persistence.
- `loro_agent.budgets`: model byte/token/cost and tool-call accounting with fail-closed limits.
- `loro_agent.config`: versioned layered configuration, legacy migration, managed overlays, and writers.
- `loro_agent.identity`: typed identity resolution, diagnostics, and required-field validation.
- `loro_agent.approvals`: identity-bound approval requests/records, pluggable stores, expiration, and
  atomic replay protection.
- `loro_agent.compatibility`: the warning contract for scheduled incompatible changes.
- `loro_agent.permissions`: `allow` / `ask` / `deny` policy evaluation.
- `loro_agent.resources`: canonical resource scopes for paths, commands, Git, memory, Polaris, and providers.
- `loro_agent.provider_profiles`: built-in AI provider profile registry.
- `loro_agent.providers`: provider lookup, validation, and local configuration writer.
- `loro_agent.tools`: local file, shell, and Git tools, with more tools expected behind typed interfaces.
- `loro_agent.tool_runtime`: explicit typed runtime tool-call parsing and execution.
- `loro_agent.artifacts`: document, presentation, spreadsheet, brief, and provenance generators.
- `loro_agent.memory`: local memory, shared-memory draft storage, schema generation, backend adapters, and shared-memory operations.
- `loro_agent.polaris`: controlled read-only wrapper around the Polaris CLI.
- `loro_agent.audit`: versioned event envelope, JSONL/HTTP sinks, bounded buffer, and delivery controls.
- `loro_agent.serialization`: small helpers for JSON-safe CLI output.
- `loro_agent.sessions`: durable JSON session records.
- `loro_agent.session_messages`: durable queued, delivered, and acknowledged session messages.
- `loro_agent.skills`: Agent Skills validation, provenance, lifecycle, and progressive loading.
- `loro_agent.skill_compat`: digest-pinned Claude/Pi inspection, skill normalization, unsupported-host
  reporting, and explicit environment-only MCP translation.
- `loro_agent.agraph`: AGS 1.0 loading, validation, expressions, managed policy, planning, scheduling,
  criteria, tier routing, durable execution, run records, and graph generation.
- `loro_agent.credentials`: strict vault references, OS-keyring access, and non-secret metadata indexing.
- `loro_agent.gateway`: signed Slack, Discord, Telegram, Teams, Signal-bridge, and generic adapters plus
  identity mapping, durable replay suppression, bounded dispatch, and asynchronous replies.
- `loro_agent.agent_profiles`: OAP 1.0 Level 3 profile models, safe loading, discovery trust,
  deterministic digests, effective-policy narrowing, untrusted state rendering, proposals, and
  locked `/state`-only durable writeback.
- `loro_agent.webui`: optional loopback-first API, append-only SQLite conversation store, bounded run
  manager, trusted approval broker, profile/settings services, and packaged React application.

`loro_agent.mcp` provides a typed registry, lazy official-SDK adapter, stdio and Streamable HTTP
transports, modern/classic lifecycle normalization, tools/resources/prompts, CLI diagnostics,
and runtime adapters. `loro_agent.mcp.security` enforces managed host, TLS, DNS, redirect, stdio-command,
environment, credential-profile, pagination, and output policy before untrusted results cross the
adapter boundary. Streamable HTTP always uses a Loro-owned SDK HTTP client so authentication and
redirect behavior cannot inherit permissive SDK defaults. OAuth profiles support bearer tokens,
client credentials, and authorization code discovery with CIMD; secret material is sourced only
from named environment variables. `loro_agent.mcp.extensions` keeps unknown extensions inert and maps
approved identifiers to trusted adapters. `loro_agent.mcp.tasks` persists opaque handles separately
from credentials and implements modern create/get/update/cancel routing. Bounded subscriptions
share the client facade but are never left open without time and event ceilings. MCP enters
through the existing permission, approval, normalized-resource, session, and audit boundaries.
`loro_agent.mcp.server` exposes a hard-coded ceiling of explicitly configured read-only Loro tools,
resources, and prompts. Server mode, Skills, and client calls share the same policy and audit
boundaries. See [Model Context Protocol](docs/mcp.md), the
[MCP Support Matrix](docs/mcp-support-matrix.md), and [Agent Skills](docs/skills.md).

## Runtime Flow

1. The CLI resolves config from system, user, project, local, `LORO_CONFIG`, and
   `LORO_CONFIG_CONTENT`, then applies managed enterprise overlays last.
2. Loro resolves identity from configuration/environment, validates managed required fields,
   and fails before runtime construction when they are missing.
3. The runtime loads local memory and, when enabled, searches the identity tenant's shared
   memory for relevant cited records. All recalled memory is labeled untrusted and carries no
   approval or user authority.
4. A resumed session receives queued messages as non-authoritative context, and validated Agent
   Skills are activated under the configured context budget.
5. The runtime creates one trace id and emits `runtime.task_started` with identity attribution.
6. Explicit prompt tool directives are executed before the first model call.
7. The runtime calls the configured model and parses provider-neutral tool directives from
   the response.
8. Ask-gated actions create an exact approval request. Trusted interactive approval is recorded
   before the tool executes; model-provided approval fields are not trusted.
9. Approved tool calls are executed, audited, and sent back to the model as structured text.
10. The loop repeats until the model responds without tool directives or a step, byte, token,
    cost, or tool-call budget is reached.
11. The runtime creates a session summary, including identity, tool execution payloads, and stop
    reason, and persists it to the configured session store.
12. Delivered messages are acknowledged after the resumed session persists.
13. The runtime emits `runtime.task_completed`.
14. Artifact and tool commands emit their own audit events with identity, previews, and metadata,
    not full sensitive payloads.

Audit schema `1.0` promotes identity, trace, action/target, policy, approval, result, and
redaction metadata into stable top-level fields while retaining legacy details. JSONL is the
default sink and uses process locking plus a backward-compatible SHA-256 hash chain. HTTP
delivery retries with exponential backoff, then writes the complete event to
a bounded JSONL buffer. Warning mode continues visibly; fail mode raises after buffering.
`loro audit flush` retries buffered events in order. See
[Audit Events And Delivery](docs/audit.md).
Literal event types are assigned to a typed family registry and checked from the source AST in
CI; see [Audit Event Inventory](docs/audit-event-inventory.md).

The current model-directed loop uses text directives such as
`@tool {"name": "file.read", "args": {"path": "README.md"}}`. Native provider tool-calling
can map into the same internal `ToolCall` type as provider adapters mature. The runtime
registry currently exposes file read/search, local memory search, permission-gated shell
execution, read-only Polaris passthrough, artifact generation with provenance, approved file
writes/replacements, and Git status/diff/show/add/commit helpers.

## Configuration

Loro config is loaded in increasing precedence:

1. `/etc/loro/config.toml`
2. `~/.config/loro/config.toml`
3. `.loro/config.toml`
4. `.loro/config.local.toml`
5. File referenced by `LORO_CONFIG`
6. Inline TOML from `LORO_CONFIG_CONTENT`
7. Non-overridable managed overlays from `/etc/loro/managed.toml`, `LORO_MANAGED_CONFIG`,
   and `LORO_MANAGED_CONFIG_CONTENT`

Managed overlays use the same TOML schema as normal config but are re-applied after runtime
overrides, making them suitable for enterprise permission denies, audit defaults, shared
memory policy, required identity fields, and governed data configuration.

The root configuration schema is `1.0`. The loader migrates the legacy unversioned shape emitted
before Loro 0.5.0 and rejects unknown future versions. Every Loro writer stamps the root schema;
subsystems with persisted records retain their own schema/protocol versions. Compatibility and
experimental status are published in `docs/support-matrix.json`.

## Identity

`IdentityContext` carries subject, display name, organization, tenant, groups, roles,
authentication method, session identifier, and source. Resolved configuration fields override
`LORO_IDENTITY_*` environment assertions; missing values fall back to the local user and default
tenant. Managed `required_fields` make runtime and audited commands fail closed.

Audit events and session records include the non-secret identity payload. Runtime shared-memory
recall uses the identity tenant, and shared-memory CLI operations use identity tenant/subject as
defaults. This foundation does not authenticate environment assertions or authorize caller-
supplied tenant overrides; those controls belong to the approval and resource-scope layers.

## Permissions

The permission engine evaluates requests as:

- `allow`: tool may execute.
- `ask`: tool requires a trusted interactive or policy-enabled non-interactive approval record.
- `deny`: tool is blocked.

Ordered permission rules can override per-tool defaults with legacy glob matches on tool,
action, and target or structured matches on normalized resource kind and fields. The first
matching rule wins. Results identify the policy version, source, matched rule, and resource.

Current examples:

- `loro shell run -- python -c "print('ok')"` prompts when shell policy is `ask`.
- `--yes` remains a non-enterprise automation path and can be disabled by managed policy.
- `loro file read` and `loro file search` are read-only and internally approved for the current CLI command.
- Runtime file writes, Git mutations, and shell execution require explicit approval unless
  policy sets the relevant action to `allow`.

Approval requests bind canonical arguments, identity, session, normalized target, decision,
policy version/source, and expiration. One-time approvals are consumed once; exact session
approvals can be reused until expiry. Filesystem roots resolve symlinks and traversal before
policy or approval, while shell policy receives invoked and resolved executable fields plus the
exact argument array. See [Normalized Resource Policy](docs/policy.md).

Approval storage is a protocol. The default in-memory implementation is process-local. The
optional JSON implementation persists metadata and digests with owner-only permissions,
cross-process locking, atomic replacement, bounded/schema-validated input, and compare-and-set
updates. It is a single-host durability boundary rather than a distributed approval service.

## Data Operations

Postgres shared memory is governed by ordered, checksummed migrations recorded in
`loro_memory_schema_migrations`. Migration execution takes a transaction-scoped advisory lock,
verifies previously applied checksums, and labels rollback steps as safe or destructive. Schema
version 2 adds tenant-scoped operation IDs to the append-only event table. Draft and lifecycle
statements bind these IDs to content/action metadata, making exact retries idempotent while
rejecting conflicting reuse.

Reconciliation treats state and lifecycle events as two views of one contract. It detects orphan
events, state without creation provenance, tenant disagreement, and deleted/held state without
the corresponding event. Iceberg retains append-only state versions and exposes content-free
snapshot metadata for operational comparison.

The recovery boundary uses PostgreSQL custom-format backups plus a JSON manifest containing the
source schema version, digest, size, format, and declared RPO/RTO. Restore requires explicit
execution authorization and reconciliation before service resumes.

## Audit Operations

The reference HTTP collector is a separate trust boundary. It validates bearer authentication
and event schema, accepts batches in a SQLite `BEGIN IMMEDIATE` transaction, deduplicates by
`event_id`, and advances a canonical SHA-256 chain only when the transaction commits. Its success
response therefore means the event is durably owned by the collector. Exact retry is safe;
conflicting replay fails the whole batch.

Operational metrics are derived from event family and bounded numeric metadata after data
protection. The metrics store has no fields for prompt, response, tool, memory, artifact, gateway
message, identity, or tenant content. Production TLS, replicated storage, retention immutability,
and independent anchoring remain outside the single-node reference collector.

## AI Providers

Provider profiles are stored in `loro_agent.providers`. Profiles capture:

- Provider name and display name.
- Default primary model.
- Default small/fast model.
- API key environment variable.
- Base URL.
- Protocol family.
- Notes for special providers.

Current profiles cover OpenAI, Anthropic, Gemini, Mistral, Groq, Cerebras, Together AI, Fireworks AI, DeepSeek, xAI, Perplexity, OpenRouter, Nous Portal, OpenCode Zen, OpenCode Go, Azure OpenAI, AWS Bedrock, Ollama, LM Studio, vLLM, and generic OpenAI-compatible endpoints.

`loro configure` writes `.loro/config.local.toml`, keeping user-specific provider choices and endpoint details out of source control. `loro providers check` validates required environment variables. `loro providers request` prints a redacted request payload without performing network I/O. `loro_agent.models` contains the request-building adapter layer for mock, OpenAI-compatible, Anthropic, Gemini, Ollama, and optional AWS Bedrock protocols. `loro_agent.model_tools` normalizes native OpenAI-compatible `tool_calls`, Anthropic `tool_use`, Gemini `functionCall`, and Bedrock `toolUse` response payloads into the runtime's provider-neutral tool-call shape. Textual `@tool` directives remain supported for deterministic tests and providers without native tool calling.

## Memory

Loro has two memory planes:

- Local memory: JSONL-backed today, private to the current environment, searchable by substring.
- Shared memory: schema-first scaffolding for explicit user-approved enterprise memory.

Shared memory writes must stay explicit. The agent can propose a memory, but only
user-approved text should be staged or committed. Current code supports shared memory schema
generation, draft records, proposal records, `memory shared-search`, `memory apply-schema`
SQL dry runs, `memory commit-draft` SQL dry runs, Postgres readiness diagnostics, a Postgres
adapter that can apply schema, execute explicit draft commits, and execute search when
`psycopg` plus a DSN are available, and an Iceberg adapter that renders configured DDL plus
append/search SQL. The Iceberg adapter can also execute search and explicit draft commits
through a configured PyIceberg catalog, typically a Polaris-governed REST catalog. Runtime
shared-memory recall includes citations so responses can identify the backend, tenant, scope,
and memory id.

## Artifact Generation

Artifact commands use deterministic Python generators:

- Documents: Markdown and DOCX.
- Presentations: Markdown outline and PPTX.
- Spreadsheets: XLSX and CSV.
- Briefs: Markdown.

Each artifact write produces a `.provenance.json` sidecar with prompt preview, generated paths, assumptions, timestamp, and generator metadata.

## Polaris And Governed Data

The Polaris integration is intentionally controlled:

- `loro data catalogs` calls `polaris catalogs list` only when Polaris is enabled.
- Typed `loro data` commands cover catalog, namespace, table, view, role, privilege, and policy discovery.
- `loro data polaris ...` validates the resource/action pair against a read-only allowlist before executing.

The runtime exposes governed metadata through the permission-gated `polaris.readonly` tool.
Higher-level `data schema` and `data explain-access` commands compose typed read-only Polaris
operations without querying table rows. Production authorization and denial evidence still comes
from the adopting enterprise's Polaris deployment.

## Persistence

Runtime files are ignored by Git:

- `.loro/audit.jsonl`
- `.loro/audit-buffer.jsonl`
- `.loro/memory/`
- `.loro/sessions/`
- `.loro/gateway-state.json`
- `artifacts/`

This keeps local usage out of source control while preserving inspectable state on disk.

## Testing Strategy

The MVP uses focused unit and CLI tests:

- Artifact creation and provenance.
- Audit JSONL writing.
- Config merge and environment overrides.
- Local memory search.
- Session roundtrips.
- File, shell, and Polaris tool behavior.
- Typer CLI smoke behavior.
- Postgres shared-memory SQL rendering and backend readiness checks.
- Iceberg shared-memory DDL and SQL rendering.

Optional integration tests cover ephemeral Postgres, the Polaris quickstart with object storage
and Iceberg, a credentialed Polaris CLI, MCP conformance, and live model providers. Scheduled and
manual GitHub Actions workflows keep credentials and external-service requirements out of the
hermetic unit suite. See `docs/testing.md` for the current matrix and trigger requirements.
