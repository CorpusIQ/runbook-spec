#!/usr/bin/env python3
"""runbook.v1 - reference host-side runbook executor for MCP.

Deterministic at the host boundary, free reasoning between checkpoints.

The host resolves a versioned runbook from a trusted skills server, pins it,
constrains the tool set, observes the tool-call stream for checkpoints, and
emits a machine-readable receipt. The model never self-reports compliance.

Usage (as a library):
    from runbook_host import RunbookHost, RunbookClient

    host = RunbookHost(client=AnthropicRunbookClient(api_key=...))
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


class RunbookError(Exception):
    """Base error for runbook execution failures."""


class RunbookNotFound(RunbookError):
    """The requested runbook_id/version is not resolvable."""


class RunbookValidationError(RunbookError):
    """The manifest failed schema or content-hash validation."""


class PrerequisiteError(RunbookError):
    """A declared prerequisite (connector health, OAuth) is not satisfied."""


class CheckpointTimeout(RunbookError):
    """The model did not reach a required checkpoint within its turn budget."""


class CompletionConditionError(RunbookError):
    """The completion condition was not satisfied within the turn budget."""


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
    Schema (schema/runbook.v1.schema.json) with a validator like jsonschema."""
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
        connector_health: Optional[Callable[[str], bool]] = None,
        max_turns: int = MAX_TURNS_DEFAULT,
    ):
        self.client = client
        self.resolver = resolver
        self.connector_health = connector_health or (lambda c: True)
        self.max_turns = max_turns

    # -- acquisition --------------------------------------------------------

    def _resolve_and_verify(self, runbook_id: str, version: str) -> Dict[str, Any]:
        manifest = self.resolver(runbook_id, version)
        if manifest is None:
            raise RunbookNotFound(f"{runbook_id}@{version} not found")
        validate_schema(manifest)
        declared = manifest.get("content_hash")
        actual = content_hash_of(manifest)
        if declared and declared != actual:
            raise RunbookValidationError(
                f"content hash mismatch: declared {declared}, computed {actual}"
            )
        return manifest

    # -- prerequisites ------------------------------------------------------

    def _check_prerequisites(self, manifest: Dict[str, Any]) -> None:
        prereq = manifest.get("prerequisites") or {}
        for connector in prereq.get("connectors", []):
            if not self.connector_health(connector):
                raise PrerequisiteError(f"connector not healthy: {connector}")
        for check in prereq.get("checks", []):
            if check.get("type") == "connector_health":
                ref = check.get("ref", "")
                if ref and not self.connector_health(ref):
                    raise PrerequisiteError(f"prerequisite failed: {check}")

    # -- tool surface -------------------------------------------------------

    def _tool_surface(self, manifest: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The host exposes ONLY the runbook's allowed tools. The model cannot
        see or call anything outside the allow-list."""
        allow = manifest.get("allowed_tools", [])
        surface = []
        for t in self._registry:
            if not allow or t["name"] in allow:
                surface.append(t)
        return surface

    # -- checkpoint observation ---------------------------------------------

    def _observe(self, content, manifest, state: Dict[str, Any]) -> None:
        """Track required checkpoints from the tool-call stream. The model
        never self-reports compliance; the host derives it from the stream."""
        for block in content:
            if getattr(block, "type", None) != "tool_use":
                continue
            name = block.name
            state["tools_called"].append(name)
            args = block.input or {}
            for cp in manifest["checkpoints"]:
                cid = cp["id"]
                if state["checkpoints"].get(cid) in ("done", "failed"):
                    continue
                if cp["kind"] == "tool_call":
                    match = cp.get("match") or {}
                    if match.get("tool") == name:
                        args_ok = all(
                            args.get(k) == v for k, v in (match.get("args") or {}).items()
                        )
                        if args_ok:
                            state["checkpoints"][cid] = "done"

    def _checkpoint_timeout(self, manifest, state) -> None:
        for cp in manifest["checkpoints"]:
            cid = cp["id"]
            limit = cp.get("timeout", 0)
            if limit and state["checkpoints"].get(cid) != "done":
                turns = state["turns"]
                if turns >= limit:
                    raise CheckpointTimeout(
                        f"checkpoint {cid} not reached within {limit} turns"
                    )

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
        # Custom predicates can be injected via subclassing.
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
        tools = self._tool_surface(manifest)
        messages: List[Dict] = []
        if user_input:
            messages.append({"role": "user", "content": user_input})

        try:
            while state["turns"] < self.max_turns:
                state["turns"] += 1
                self._checkpoint_timeout(manifest, state)

                resp = self.client.send(messages, system=system, tools=tools)
                content = resp["content"]
                self._observe(content, manifest, state)

                # If the model produced text and no tool calls, and completion
                # is satisfied, we are done.
                text_blocks = [b for b in content if getattr(b, "type", None) == "text"]
                tool_blocks = [b for b in content if getattr(b, "type", None) == "tool_use"]
                if tool_blocks:
                    messages.append({"role": "assistant", "content": [
                        {"type": "text", "text": b.text} for b in text_blocks
                    ] + [
                        {"type": "tool_use", "id": b.id, "name": b.name, "input": b.input}
                        for b in tool_blocks
                    ]})
                    # Tool results (in a real host these come from the MCP
                    # server; here the loop continues after injecting them).
                    for b in tool_blocks:
                        messages.append({"role": "user", "content": [
                            {"type": "tool_result", "tool_use_id": b.id, "content": "<result>"}
                        ]})
                    continue

                if text_blocks:
                    state["final_output"] = text_blocks[-1].text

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
        manifest = self._store.get(key)
        return manifest
