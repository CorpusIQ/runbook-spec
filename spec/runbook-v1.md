# runbook.v1 Specification

**Status:** Proposal v1.0
**Date:** 2026-08-18
**Maintainer:** CorpusIQ (corpusiq.io)
**License:** MIT

## 1. Problem

The MCP interaction model gives the model full discretion. A server can
expose a tool or workflow, but the model decides whether to invoke it, in
what order, and how completely. For enterprise workflows (financial
reporting, compliance, reproducible analytics, product actions), execution
must be required, versioned, and auditable. Prompt compliance is not
governance.

## 2. Scope

runbook.v1 is an application-layer contract. It requires NO changes to the
MCP protocol. Manifests resolve through existing MCP resources. Enforcement
is host-side. MCP core remains exactly as thin as designed.

## 3. Terms

| Term | Meaning |
|---|---|
| Runbook | A versioned manifest describing a governed workflow |
| Host | The client executing the runbook (agent runtime, API wrapper) |
| Skills server | Trusted server resolving runbooks by ID + version |
| Checkpoint | A required gate observed by the host |
| Receipt | Machine-readable execution record emitted by the host |

## 4. Manifest

See `schema/runbook.v1.schema.json` for the authoritative JSON Schema.
Required fields: `runbook_id`, `version` (semver), `schema_version` (1.0),
`name`, `instructions`, `checkpoints`, `completion`, `failure_policy`.

### 4.1 Content hash

`content_hash` is `sha256:` of the canonical JSON (sorted keys, compact
separators) of the manifest EXCLUDING the `content_hash` field itself. The
host verifies it before the first model call. Mismatch fails closed.

### 4.2 Checkpoints

| Kind | Meaning | Observed how |
|---|---|---|
| `tool_call` | A specific tool with optional argument match must be called | Tool-call stream |
| `condition` | A host-evaluated predicate must hold | Host evaluation |
| `user_confirm` | A user approval gate | User input |
| `validation` | A validation step (e.g. divergence check) | Host evaluation |

`required: false` checkpoints are advisory. `timeout` sets the maximum turns
to reach the checkpoint; 0 = unlimited.

### 4.3 Failure policy

- `fail_closed`: if the host cannot honor the contract, return
  `runbook_failed` with a structured reason. Never downgrade silently.
- `fail_open`: proceed with unconstrained assistant behavior (visible notice
  required).

### 4.4 Completion and receipt

`completion.condition` is host-evaluated. On completion or failure the host
emits a receipt: `runbook_id`, `version`, `content_hash`, `tools_called`,
`checkpoint_states`, `result_summary`, `failure_reason`, `duration_ms`.

## 5. Host responsibilities

1. Resolve runbook by ID + version from the trusted skills server.
2. Verify content hash and schema.
3. Validate prerequisites (connector health, OAuth, schema) before the first
   model call.
4. Bind instructions into a host-controlled instruction layer (system-level,
   above user content and tool output).
5. Expose ONLY the allow-listed tools.
6. Observe the tool-call stream and track checkpoints.
7. Evaluate completion and emit the receipt.

## 6. Non-goals

- No change to the MCP transport protocol.
- No server-side execution model.
- No polling of status by the model (non-deterministic; rejected by design).
- No self-reported compliance.

## 7. Invocation

Any of: explicit user action (button, deep link, command), product event
(onboarding, connector connect), or schedule (weekly brief). All invocations
are user-visible and cancellable. This is deterministic orchestration with
user controls, not hidden automation.

## 8. Reference implementation

`reference/python/runbook_host.py` implements the host loop against the
Anthropic Messages API (via `AnthropicRunbookClient`). The same host can
wrap any model API by implementing the `RunbookClient` interface.

## 9. Conformance

`conformance/run_conformance.py` — 33 tests, all passing. The standard tests
itself.
