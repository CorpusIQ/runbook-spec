#!/usr/bin/env python3
"""runbook.v1 - reference host-side runbook executor for MCP.

Deterministic at the host boundary, free reasoning between checkpoints.

The host resolves a versioned runbook from a trusted skills server, pins it,
constrains the tool set, executes every requested tool through a supplied
executor, observes successful results for checkpoints, and emits a
machine-readable receipt. The model never self-reports compliance, and a
checkpoint can never be marked complete by a tool that did not actually run.

Usage (as a library):
    from runbook_host import RunbookHost, RunbookClient

    host = RunbookHost(
        client=AnthropicRunbookClient(api_key=...),
        resolver=resolver,
        registry=my_tool_registry,          # tools the host may expose
        executor=my_executor,               # callable(name, args) -> (ok, text)
        connector_health=my_health_check,   # callable(connector_name) -> bool
    )
    receipt = host.execute("executive-snapshot", "4.2.0")
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

try:
    import anthropic
except ImportError:  # pragma: no cover
    anthropic = None


SCHEMA_VERSION = "1.0"
MAX_TURNS_DEFAULT = 50

# Checkpoint conditions the base host evaluates without host-supplied hooks.
# A "condition" checkpoint must use one of these (or a registered predicate);
# "validation" requires a registered validator; "user_confirm" a confirmer.
# Anything not evaluable is rejected at acquisition, before the model runs.
SUPPORTED_CONDITIONS = ("final_output",)


class RunbookError(Exception):
    """Base error for runbook execution failures."""


class RunbookNotFound(RunbookError):
    """The requested runbook_id/version is not resolvable."""


class RunbookValidationError(RunbookError):
    """The manifest failed schema, identity, content-hash, or capability validation."""


class PrerequisiteError(RunbookError):
    """A declared prerequisite (connector health, OAuth) is not satisfied."""


class CheckpointTimeout(RunbookError):
    """The model did not reach a required checkpoint within its turn budget."""


class CompletionConditionError(RunbookError):
    """The completion condition was not satisfied within the turn budget."""


class ToolAuthorizationError(RunbookError):
    """The model requested a tool outside the runbook's allow-list."""


# ---------------------------------------------------------------------------
# Manifest validation
# ---------------------------------------------------------------------------

def canonical_json(obj: Any) -> str:
    """Canonical serialization used for content hashing (stable key order)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def content_hash_of(manifest: Dict[str, Any]) -> str:
    """sha256 of the canonical manifest EXCLUDING the content_hash field
    itself (a manifest cannot hash its own hash). Format sha256:<hex>."""
    body = {k: v for k, v in manifest.items() if k != "content_hash"}
    return "sha256:" + hashlib.sha256(canonical_json(body).encode()).hexdigest()


def validate_schema(manifest: Dict[str, Any]) -> None:
    """Minimal structural validation. In production, run against the JSON
    Schema (schema/runbook.v1-schema.json) with a validator like jsonschema."""
    required = [
        "runbook_id", "version", "schema_version", "name",
        "instructions", "checkpoints", "completion", "failure_policy",
    ]
    missing = [k for k in required if k not in manifest]
    if missing:
        raise RunbookValidationError(f"missing required fields: {missing}")
    if manifest["schema_version"] != SCHEMA_VERSION:
        raise RunbookValidationError(
            f"unsupported schema_version {manifest['schema_version']}"
        )
    if not re.match(r"^[0-9]+\.[0-9]+\.[0-9]+$", manifest["version"]):
        raise RunbookValidationError(
            f"version must be semver, got {manifest['version']!r}"
        )
    if manifest["failure_policy"] not in ("fail_closed", "fail_open"):
        raise RunbookValidationError(
            f"failure_policy must be fail_closed or fail_open"
        )
    if not manifest["checkpoints"]:
        raise RunbookValidationError("checkpoints must not be empty")
    for cp in manifest["checkpoints"]:
        if "id" not in cp or "kind" not in cp:
            raise RunbookValidationError(f"malformed checkpoint: {cp}")
        if cp["kind"] not in ("tool_call", "condition", "user_confirm", "validation"):
            raise RunbookValidationError(f"unknown checkpoint kind: {cp['kind']}")


# ---------------------------------------------------------------------------
# Receipt
# ---------------------------------------------------------------------------

@dataclass
class Receipt:
    runbook_id: str
    version: str
    content_hash: str
    tools_called: List[str] = field(default_factory=list)
    checkpoint_states: Dict[str, str] = field(default_factory=dict)
    result_summary: str = ""
    failure_reason: Optional[str] = None
    duration_ms: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "runbook_id": self.runbook_id,
            "version": self.version,
            "content_hash": self.content_hash,
            "tools_called": self.tools_called,
            "checkpoint_states": self.checkpoint_states,
            "result_summary": self.result_summary,
            "failure_reason": self.failure_reason,
            "duration_ms": self.duration_ms,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


# ---------------------------------------------------------------------------
# Host-side execution
# ---------------------------------------------------------------------------

class RunbookClient:
    """Abstract client. Implementations wrap a model API (e.g. Messages API).

    The contract mirrors the Anthropic Messages API: send messages + tools,
    receive assistant turns with text and tool_use blocks.
    """

    def send(self, messages: List[Dict], system: str, tools: List[Dict],
             max_tokens: int) -> Dict[str, Any]:
        raise NotImplementedError

    def tool_definition(self, name: str, description: str,
                        input_schema: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError


class AnthropicRunbookClient(RunbookClient):
    """RunbookClient against the Anthropic Messages API."""

    def __init__(self, api_key: str, model: str = "claude-sonnet-4-5"):
        if anthropic is None:
            raise RunbookError("anthropic package not installed")
        self._client = anthropic.Anthropic(api_key=api_key)
        self.model = model

    def send(self, messages, system, tools, max_tokens=4096):
        resp = self._client.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            system=system,
            tools=tools,
            messages=messages,
        )
        return {"content": resp.content, "stop_reason": resp.stop_reason}

    def tool_definition(self, name, description, input_schema):
        return {
            "name": name,
            "description": description,
            "input_schema": input_schema,
        }


class RunbookHost:
    """Executes a versioned runbook with fail-closed semantics."""

    def __init__(
        self,
        client: RunbookClient,
        resolver: Callable[[str, str], Dict[str, Any]],
        registry: Optional[Any] = None,
        executor: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
        connector_health: Optional[Callable[[str], bool]] = None,
        validators: Optional[Dict[str, Callable[[Dict[str, Any], Dict[str, Any]], bool]]] = None,
        confirmer: Optional[Callable[[Dict[str, Any], Dict[str, Any]], bool]] = None,
        max_turns: int = MAX_TURNS_DEFAULT,
    ):
        self.client = client
        self.resolver = resolver
        # A missing registry exposes NOTHING (fail closed) rather than
        # crashing on a missing attribute or leaking every tool.
        self._registry = registry if registry is not None else []
        # Tool execution. If absent, tools cannot run and no tool_call
        # checkpoint can ever complete - we never fabricate a result.
        self.executor = executor
        # Connector health. If absent while the manifest declares connector
        # prerequisites, acquisition fails closed rather than assuming healthy.
        self.connector_health = connector_health
        self.validators = validators or {}
        self.confirmer = confirmer
        self.max_turns = max_turns

    # -- acquisition --------------------------------------------------------

    def _resolve_and_verify(self, runbook_id: str, version: str) -> Dict[str, Any]:
        manifest = self.resolver(runbook_id, version)
        if manifest is None:
            raise RunbookNotFound(f"{runbook_id}@{version} not found")
        validate_schema(manifest)

        # Identity pinning: the resolved manifest MUST be the one requested.
        if manifest["runbook_id"] != runbook_id:
            raise RunbookValidationError(
                f"identity mismatch: requested {runbook_id!r}, resolved "
                f"{manifest['runbook_id']!r}"
            )
        if manifest["version"] != version:
            raise RunbookValidationError(
                f"version mismatch: requested {version!r}, resolved "
                f"{manifest['version']!r}"
            )

        # Content hash is REQUIRED - an unsigned manifest is not trusted.
        declared = manifest.get("content_hash")
        if not declared:
            raise RunbookValidationError("missing content_hash (manifest not pinned)")
        actual = content_hash_of(manifest)
        if declared != actual:
            raise RunbookValidationError(
                f"content hash mismatch: declared {declared}, computed {actual}"
            )

        # Capability check: every checkpoint kind must be evaluable by THIS
        # host, or the run is rejected before the first model call.
        for cp in manifest["checkpoints"]:
            kind = cp["kind"]
            if kind == "tool_call":
                continue
            if kind == "condition":
                cond = cp.get("condition")
                if cond not in SUPPORTED_CONDITIONS and cond not in self.validators:
                    raise RunbookValidationError(
                        f"checkpoint {cp['id']}: condition {cond!r} is not "
                        f"supported by this host (no registered predicate)"
                    )
            elif kind == "validation":
                if cp.get("condition") not in self.validators:
                    raise RunbookValidationError(
                        f"checkpoint {cp['id']}: validation "
                        f"{cp.get('condition')!r} has no registered validator"
                    )
            elif kind == "user_confirm":
                if self.confirmer is None:
                    raise RunbookValidationError(
                        f"checkpoint {cp['id']}: user_confirm requires a confirmer"
                    )
        return manifest

    # -- prerequisites ------------------------------------------------------

    def _check_prerequisites(self, manifest: Dict[str, Any]) -> None:
        prereq = manifest.get("prerequisites") or {}
        connectors = prereq.get("connectors", [])
        checks = prereq.get("checks", [])
        health = self.connector_health
        if (connectors or checks) and health is None:
            raise PrerequisiteError(
                "manifest declares connector prerequisites but the host has no "
                "connector_health checker configured"
            )
        for connector in connectors:
            if health is not None and not health(connector):
                raise PrerequisiteError(f"connector not healthy: {connector}")
        for check in checks:
            ctype = check.get("type")
            if ctype == "connector_health":
                ref = check.get("ref", "")
                if ref and (health is None or not health(ref)):
                    raise PrerequisiteError(f"prerequisite failed: {check}")
            else:
                # OAuth, schema, version, and any other declared check type
                # must NOT be silently skipped - fail closed.
                raise PrerequisiteError(
                    f"unsupported prerequisite check type: {ctype!r} "
                    f"(check {check.get('id', '?')})"
                )

    # -- tool surface -------------------------------------------------------

    def _tool_surface(self, manifest: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The host exposes ONLY the runbook's allowed tools.

        An empty or absent allow-list exposes NOTHING (fail closed). The model
        cannot see or call anything outside the allow-list.
        """
        allow = set(manifest.get("allowed_tools") or [])
        if not allow:
            return []
        surface = []
        for t in self._registry:
            name = t["name"] if isinstance(t, dict) else t
            if name in allow:
                surface.append(t)
        return surface

    # -- tool execution -----------------------------------------------------

    def _execute_tool(self, name: str, args: Dict[str, Any]):
        """Run the tool through the host executor. Returns (ok, result_text).

        With no executor, execution is unavailable and returns (False, ...) so
        no checkpoint can be marked done on a fabricated result.
        """
        if self.executor is None:
            return False, "tool execution unavailable: no executor configured"
        try:
            out = self.executor(name, args)
        except Exception as e:  # noqa: BLE001 - surface any executor error
            return False, f"tool execution error: {e}"
        if isinstance(out, tuple) and len(out) == 2:
            return bool(out[0]), str(out[1])
        if out is None:
            return False, "tool returned no result"
        return True, str(out)

    def _mark_tool_checkpoints(self, name: str, args: Dict[str, Any],
                               manifest: Dict[str, Any],
                               state: Dict[str, Any]) -> None:
        """Mark matching tool_call checkpoints done - ONLY after a successful
        execution, never from mere tool_use intent."""
        for cp in manifest["checkpoints"]:
            if cp["kind"] != "tool_call":
                continue
            cid = cp["id"]
            if state["checkpoints"].get(cid) in ("done", "failed"):
                continue
            match = cp.get("match") or {}
            if match.get("tool") != name:
                continue
            args_ok = all(args.get(k) == v for k, v in (match.get("args") or {}).items())
            if args_ok:
                state["checkpoints"][cid] = "done"

    # -- checkpoint timeout -------------------------------------------------

    def _checkpoint_timeout(self, manifest, state) -> None:
        for cp in manifest["checkpoints"]:
            # Advisory (non-required) checkpoints never terminate a run.
            if not cp.get("required", True):
                continue
            limit = cp.get("timeout", 0)
            if limit and state["checkpoints"].get(cp["id"]) != "done":
                # '>' not '>=': a timeout of N allows N turns of model work;
                # timeout=1 must not fail before the first model call.
                if state["turns"] > limit:
                    raise CheckpointTimeout(
                        f"checkpoint {cp['id']} not reached within {limit} turns"
                    )

    # -- non-tool checkpoint evaluation -------------------------------------

    def _evaluate_conditions(self, manifest, state) -> None:
        for cp in manifest["checkpoints"]:
            cid = cp["id"]
            if state["checkpoints"].get(cid) in ("done", "failed"):
                continue
            kind = cp["kind"]
            try:
                if kind == "condition":
                    cond = cp.get("condition")
                    if cond == "final_output" and state.get("final_output"):
                        state["checkpoints"][cid] = "done"
                    elif cond in self.validators and self.validators[cond](state, manifest):
                        state["checkpoints"][cid] = "done"
                elif kind == "validation":
                    fn = self.validators.get(cp.get("condition"))
                    if fn and fn(state, manifest):
                        state["checkpoints"][cid] = "done"
                elif kind == "user_confirm":
                    if self.confirmer and self.confirmer(state, manifest):
                        state["checkpoints"][cid] = "done"
            except Exception:
                state["checkpoints"][cid] = "failed"

    # -- completion ---------------------------------------------------------

    def _completion_satisfied(self, manifest, state) -> bool:
        """Host-evaluated completion predicate. Required checkpoints done and
        a final text output was produced (default policy)."""
        required = [cp for cp in manifest["checkpoints"] if cp.get("required", True)]
        for cp in required:
            if state["checkpoints"].get(cp["id"]) != "done":
                return False
        cond = (manifest.get("completion") or {}).get("condition", "final_output")
        if cond == "final_output":
            return bool(state.get("final_output"))
        return self.evaluate_condition(cond, state)

    def evaluate_condition(self, condition: str, state: Dict[str, Any]) -> bool:
        raise CompletionConditionError(f"unknown completion condition: {condition}")

    # -- main loop ----------------------------------------------------------

    def execute(self, runbook_id: str, version: str,
                user_input: str = "") -> Receipt:
        start = time.monotonic()
        try:
            manifest = self._resolve_and_verify(runbook_id, version)
            self._check_prerequisites(manifest)
        except RunbookError as e:
            return Receipt(
                runbook_id=runbook_id,
                version=version,
                content_hash="",
                failure_reason=str(e),
                duration_ms=int((time.monotonic() - start) * 1000),
            )

        state: Dict[str, Any] = {
            "tools_called": [],
            "checkpoints": {cp["id"]: "pending" for cp in manifest["checkpoints"]},
            "turns": 0,
            "final_output": None,
        }

        # Host-controlled instruction layer: bound above user content.
        system = (
            f"You are executing runbook {manifest['runbook_id']} "
            f"version {manifest['version']}.\n\n"
            f"{manifest['instructions']}\n\n"
            f"Mode: {manifest.get('mode', 'required')}. "
            f"Failure policy: {manifest['failure_policy']}. "
            f"You must complete every required checkpoint. Never claim "
            f"completion without emitting the final output."
        )

        try:
            # Fail-closed surface build: any error here becomes a failure
            # receipt, never an uncaught exception.
            tools = self._tool_surface(manifest)
            # The set of names actually offered to the model this run. A tool
            # is executable only if it was exposed (allow-list AND registry).
            exposed = {(t["name"] if isinstance(t, dict) else t) for t in tools}
            messages: List[Dict] = []
            if user_input:
                messages.append({"role": "user", "content": user_input})

            while state["turns"] < self.max_turns:
                state["turns"] += 1
                self._checkpoint_timeout(manifest, state)

                resp = self.client.send(messages, system=system, tools=tools)
                content = resp["content"]

                text_blocks = [b for b in content if getattr(b, "type", None) == "text"]
                tool_blocks = [b for b in content if getattr(b, "type", None) == "tool_use"]

                if tool_blocks:
                    # Echo the assistant turn (text + tool_use) as one message.
                    assistant_content = [
                        {"type": "text", "text": b.text} for b in text_blocks
                    ] + [
                        {"type": "tool_use", "id": b.id, "name": b.name, "input": b.input}
                        for b in tool_blocks
                    ]
                    messages.append({"role": "assistant", "content": assistant_content})

                    # Execute each requested tool and answer in ONE user turn
                    # with the real results (all tool_results for a turn belong
                    # in the following user message).
                    tool_results: List[Dict] = []
                    for b in tool_blocks:
                        name = b.name
                        args = b.input or {}
                        if name not in exposed:
                            raise ToolAuthorizationError(
                                f"tool {name!r} is not exposed by this runbook "
                                f"(not in the allow-list or registry)"
                            )
                        state["tools_called"].append(name)
                        ok, result_text = self._execute_tool(name, args)
                        if ok:
                            self._mark_tool_checkpoints(name, args, manifest, state)
                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": b.id,
                            "content": result_text,
                            "is_error": not ok,
                        })
                    messages.append({"role": "user", "content": tool_results})
                    continue

                if text_blocks:
                    state["final_output"] = text_blocks[-1].text

                # Evaluate condition/validation/confirm checkpoints this turn.
                self._evaluate_conditions(manifest, state)

                if self._completion_satisfied(manifest, state):
                    duration = int((time.monotonic() - start) * 1000)
                    return Receipt(
                        runbook_id=runbook_id,
                        version=version,
                        content_hash=content_hash_of(manifest),
                        tools_called=state["tools_called"],
                        checkpoint_states=state["checkpoints"],
                        result_summary=(state["final_output"] or "")[:500],
                        duration_ms=duration,
                    )

                # Not complete and no tool calls: ask the model to continue.
                messages.append({"role": "user", "content": (
                    "Required checkpoints are not all complete. Continue "
                    "executing the runbook."
                )})

            raise CompletionConditionError(
                f"runbook not completed within {self.max_turns} turns"
            )
        except RunbookError as e:
            duration = int((time.monotonic() - start) * 1000)
            return Receipt(
                runbook_id=runbook_id,
                version=version,
                content_hash=content_hash_of(manifest),
                tools_called=state["tools_called"],
                checkpoint_states=state["checkpoints"],
                failure_reason=str(e),
                duration_ms=duration,
            )


# ---------------------------------------------------------------------------
# Memory resolver: a trusted skills server backed by a JSON manifest store
# ---------------------------------------------------------------------------

class MemoryResolver:
    """Resolves (runbook_id, version) from a local manifest store. In
    production this is an HTTP endpoint on a trusted skills server."""

    def __init__(self, store: Dict[str, Dict[str, Any]]):
        self._store = store

    def __call__(self, runbook_id: str, version: str) -> Optional[Dict[str, Any]]:
        key = f"{runbook_id}@{version}"
        return self._store.get(key)
