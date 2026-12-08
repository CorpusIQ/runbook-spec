#!/usr/bin/env python3
"""runbook.v1 conformance suite.

Proves the host-side contract: acquisition, version pinning, content hashing,
prerequisite fail-closed, tool allow-listing, checkpoint observation, and
receipt emission. A standard that tests itself is credible.

Run:  python3 run_conformance.py
"""
from __future__ import annotations

import json
import os
import sys
import types
from dataclasses import dataclass
from typing import Any, Dict, List

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "reference", "python"))
from runbook_host import (  # noqa: E402
    RunbookHost,
    RunbookClient,
    Receipt,
    RunbookError,
    RunbookNotFound,
    RunbookValidationError,
    PrerequisiteError,
    CheckpointTimeout,
    ToolAuthorizationError,
    content_hash_of,
    canonical_json,
    validate_schema,
)

PASS = 0
FAIL = 0
RESULTS = []


def check(name: str, cond: bool, detail: str = ""):
    global PASS, FAIL
    if cond:
        PASS += 1
        RESULTS.append(f"  PASS  {name}")
    else:
        FAIL += 1
        RESULTS.append(f"  FAIL  {name}  {detail}")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def base_manifest(**overrides) -> Dict[str, Any]:
    m = {
        "runbook_id": "executive-snapshot",
        "version": "4.2.0",
        "schema_version": "1.0",
        "name": "Executive Snapshot",
        "description": "Weekly executive brief from live connectors",
        "mode": "required",
        "failure_policy": "fail_closed",
        "prerequisites": {"connectors": ["quickbooks", "stripe", "ga4"]},
        "instructions": (
            "Pull revenue from QuickBooks, revenue from Stripe, sessions from "
            "GA4. Compare the numbers. Flag divergence. Emit the executive "
            "snapshot."
        ),
        "allowed_tools": [
            "quickbooks_profit_and_loss",
            "stripe_revenue",
            "ga4_sessions",
        ],
        "checkpoints": [
            {
                "id": "cp-revenue-qb",
                "kind": "tool_call",
                "required": True,
                "match": {"tool": "quickbooks_profit_and_loss"},
            },
            {
                "id": "cp-revenue-stripe",
                "kind": "tool_call",
                "required": True,
                "match": {"tool": "stripe_revenue"},
            },
            {
                "id": "cp-sessions-ga4",
                "kind": "tool_call",
                "required": True,
                "match": {"tool": "ga4_sessions"},
            },
        ],
        "completion": {"condition": "final_output", "receipt": True},
    }
    m.update(overrides)
    m["content_hash"] = content_hash_of(m)
    return m


# ---------------------------------------------------------------------------
# Fake model client (deterministic scripted behavior)
# ---------------------------------------------------------------------------

class ScriptedBlock:
    def __init__(self, btype, **kw):
        self.type = btype
        for k, v in kw.items():
            setattr(self, k, v)


class ScriptedClient(RunbookClient):
    """Deterministic fake: replays a script of tool calls then a final text."""

    def __init__(self, script: List[Dict[str, Any]]):
        self.script = script
        self.step = 0
        self.calls = 0

    def send(self, messages, system, tools, max_tokens=4096):
        self.calls += 1
        step = min(self.step, len(self.script) - 1)
        self.step += 1
        blocks = []
        for item in self.script[step].get("tool_calls", []):
            blocks.append(ScriptedBlock(
                "tool_use",
                id=f"tu{self.calls}-{len(blocks)}",
                name=item["name"],
                input=item.get("input", {}),
            ))
        text = self.script[step].get("text")
        if text:
            blocks.append(ScriptedBlock("text", text=text))
        return {"content": blocks, "stop_reason": "tool_use" if blocks else "end_turn"}

    def tool_definition(self, name, description, input_schema):
        return {"name": name, "description": description, "input_schema": input_schema}


class FakeRegistry:
    def __init__(self, names):
        self._names = names

    def __iter__(self):
        for n in self._names:
            yield {"name": n, "description": n, "input_schema": {}}

    def __getitem__(self, name):
        return {"name": name, "description": name, "input_schema": {}}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_schema_validation():
    m = base_manifest()
    try:
        validate_schema(m)
        check("valid manifest passes schema", True)
    except Exception as e:
        check("valid manifest passes schema", False, str(e))

    bad = base_manifest(version="not-semver")
    try:
        validate_schema(bad)
        check("non-semver version rejected", False)
    except RunbookValidationError:
        check("non-semver version rejected", True)

    bad2 = base_manifest()
    del bad2["instructions"]
    try:
        validate_schema(bad2)
        check("missing instructions rejected", False)
    except RunbookValidationError:
        check("missing instructions rejected", True)

    bad3 = base_manifest(failure_policy="maybe")
    try:
        validate_schema(bad3)
        check("bad failure policy rejected", False)
    except RunbookValidationError:
        check("bad failure policy rejected", True)

    bad4 = base_manifest(checkpoints=[])
    try:
        validate_schema(bad4)
        check("empty checkpoints rejected", False)
    except RunbookValidationError:
        check("empty checkpoints rejected", True)


def test_content_hash():
    m1 = base_manifest()
    m2 = base_manifest()
    check("hash is deterministic", content_hash_of(m1) == content_hash_of(m2))
    m2["instructions"] = m2["instructions"] + " changed"
    check("hash changes with content", content_hash_of(m1) != content_hash_of(m2))
    check("hash format", content_hash_of(m1).startswith("sha256:") and len(content_hash_of(m1)) == 71)

    # Tampered manifest must fail closed: declared hash is from the ORIGINAL,
    # content was changed after signing.
    orig = base_manifest()
    tampered = json.loads(json.dumps(orig))  # deep copy with orig hash
    tampered["instructions"] = "malicious instructions"
    host = RunbookHost(
        client=ScriptedClient([]),
        resolver=MemoryResolverStub({"executive-snapshot@4.2.0": tampered}),
        connector_health=lambda c: True,
    )
    receipt = host.execute("executive-snapshot", "4.2.0")
    check("tampered manifest fails closed", receipt.failure_reason is not None
          and "hash mismatch" in (receipt.failure_reason or ""))


def test_prerequisites_fail_closed():
    m = base_manifest()
    host = RunbookHost(
        client=ScriptedClient([]),
        resolver=MemoryResolverStub({"executive-snapshot@4.2.0": m}),
        connector_health=lambda c: c != "stripe",  # stripe unhealthy
    )
    receipt = host.execute("executive-snapshot", "4.2.0")
    check("unhealthy connector fails closed",
          receipt.failure_reason is not None and "stripe" in receipt.failure_reason)
    check("no tools called on prerequisite failure", receipt.tools_called == [])


def test_checkpoint_observation():
    script = [
        {"tool_calls": [{"name": "quickbooks_profit_and_loss"}]},
        {"tool_calls": [{"name": "stripe_revenue"}]},
        {"tool_calls": [{"name": "ga4_sessions"}]},
        {"text": "Revenue $100K. Sessions 50K. No divergence."},
    ]
    m = base_manifest()
    host = RunbookHost(
        client=ScriptedClient(script),
        resolver=MemoryResolverStub({"executive-snapshot@4.2.0": m}),
        connector_health=lambda c: True,
        executor=lambda name, args: (True, "ok"),
    )
    host._registry = FakeRegistry(m["allowed_tools"])
    receipt = host.execute("executive-snapshot", "4.2.0")
    check("runbook completes", receipt.failure_reason is None)
    check("all checkpoints done", all(
        v == "done" for v in receipt.checkpoint_states.values()))
    check("tools recorded", set(receipt.tools_called) == {
        "quickbooks_profit_and_loss", "stripe_revenue", "ga4_sessions"})
    check("receipt carries version", receipt.version == "4.2.0")
    check("receipt carries content hash", receipt.content_hash.startswith("sha256:"))
    check("receipt carries summary", "Revenue" in receipt.result_summary)


def test_checkpoint_not_satisfied_fails():
    # Model only calls one of three required tools, then emits text.
    script = [
        {"tool_calls": [{"name": "quickbooks_profit_and_loss"}]},
        {"text": "Done."},
        {"text": "Done."},
        {"text": "Done."},
    ]
    m = base_manifest()
    host = RunbookHost(
        client=ScriptedClient(script),
        resolver=MemoryResolverStub({"executive-snapshot@4.2.0": m}),
        connector_health=lambda c: True,
        executor=lambda name, args: (True, "ok"),
        max_turns=4,
    )
    host._registry = FakeRegistry(m["allowed_tools"])
    receipt = host.execute("executive-snapshot", "4.2.0")
    check("incomplete runbook fails", receipt.failure_reason is not None)
    check("failure is explicit", "turn" in receipt.failure_reason.lower()
          or "completion" in receipt.failure_reason.lower()
          or "checkpoint" in receipt.failure_reason.lower())


def test_checkpoint_timeout():
    script = [
        {"tool_calls": [{"name": "quickbooks_profit_and_loss"}]},
        {"text": "Done."},
    ]
    m = base_manifest()
    # Force a tight timeout on the stripe checkpoint, then recompute the hash
    m["checkpoints"][1]["timeout"] = 1
    m["content_hash"] = content_hash_of(m)
    host = RunbookHost(
        client=ScriptedClient(script),
        resolver=MemoryResolverStub({"executive-snapshot@4.2.0": m}),
        connector_health=lambda c: True,
        executor=lambda name, args: (True, "ok"),
        max_turns=10,
    )
    host._registry = FakeRegistry(m["allowed_tools"])
    receipt = host.execute("executive-snapshot", "4.2.0")
    check("checkpoint timeout fails closed",
          receipt.failure_reason is not None
          and ("timeout" in receipt.failure_reason.lower()
               or "not reached within" in receipt.failure_reason.lower()))


def test_allow_list_enforced():
    # The HOST guarantee: a tool outside the allow-list is never exposed to
    # the model. Verify the tool surface itself excludes it.
    m = base_manifest()
    host = RunbookHost(
        client=ScriptedClient([]),
        resolver=MemoryResolverStub({"executive-snapshot@4.2.0": m}),
        connector_health=lambda c: True,
        max_turns=3,
    )
    host._registry = FakeRegistry(m["allowed_tools"])
    surface = host._tool_surface(m)
    names = [t["name"] for t in surface]
    check("allow-list surface contains only allowed tools",
          set(names) == set(m["allowed_tools"]))
    check("out-of-allowlist tool never exposed",
          "admin_delete_all" not in names)
    # And the surface is exactly the declared allow-list
    check("surface matches allow-list exactly",
          sorted(names) == sorted(m["allowed_tools"]))


def test_not_found():
    host = RunbookHost(
        client=ScriptedClient([]),
        resolver=MemoryResolverStub({}),
        connector_health=lambda c: True,
    )
    receipt = host.execute("missing", "1.0.0")
    check("missing runbook fails closed", receipt.failure_reason is not None
          and "not found" in receipt.failure_reason.lower())


def test_no_executor_fails_closed():
    # A host with no executor cannot run tools; it must NOT emit a success
    # receipt by marking checkpoints done on tool_use intent alone.
    script = [
        {"tool_calls": [{"name": "quickbooks_profit_and_loss"}]},
        {"tool_calls": [{"name": "stripe_revenue"}]},
        {"tool_calls": [{"name": "ga4_sessions"}]},
        {"text": "Revenue $100K."},
        {"text": "Revenue $100K."},
    ]
    m = base_manifest()
    host = RunbookHost(
        client=ScriptedClient(script),
        resolver=MemoryResolverStub({"executive-snapshot@4.2.0": m}),
        connector_health=lambda c: True,
        max_turns=5,
    )
    host._registry = FakeRegistry(m["allowed_tools"])
    receipt = host.execute("executive-snapshot", "4.2.0")
    check("no executor -> no success receipt", receipt.failure_reason is not None)
    check("no executor -> checkpoints never done",
          all(v != "done" for v in receipt.checkpoint_states.values()))


def test_executor_error_blocks_completion():
    script = [
        {"tool_calls": [{"name": "quickbooks_profit_and_loss"}]},
        {"tool_calls": [{"name": "stripe_revenue"}]},
        {"tool_calls": [{"name": "ga4_sessions"}]},
        {"text": "Revenue $100K."},
        {"text": "Revenue $100K."},
    ]
    m = base_manifest()
    host = RunbookHost(
        client=ScriptedClient(script),
        resolver=MemoryResolverStub({"executive-snapshot@4.2.0": m}),
        connector_health=lambda c: True,
        executor=lambda name, args: (False, "connector unavailable"),
        max_turns=5,
    )
    host._registry = FakeRegistry(m["allowed_tools"])
    receipt = host.execute("executive-snapshot", "4.2.0")
    check("failed tool execution does not complete checkpoints",
          receipt.failure_reason is not None
          and all(v != "done" for v in receipt.checkpoint_states.values()))


def test_unlisted_tool_rejected():
    m = base_manifest(allowed_tools=["quickbooks_profit_and_loss"])
    m["checkpoints"] = [{"id": "cp-qb", "kind": "tool_call", "required": True,
                         "match": {"tool": "quickbooks_profit_and_loss"}}]
    m["content_hash"] = content_hash_of(m)
    script = [
        {"tool_calls": [{"name": "admin_delete_all"}]},
        {"text": "done"},
    ]
    host = RunbookHost(
        client=ScriptedClient(script),
        resolver=MemoryResolverStub({"executive-snapshot@4.2.0": m}),
        connector_health=lambda c: True,
        executor=lambda name, args: (True, "ok"),
        registry=FakeRegistry(["quickbooks_profit_and_loss"]),
        max_turns=3,
    )
    receipt = host.execute("executive-snapshot", "4.2.0")
    check("unlisted tool request is rejected",
          receipt.failure_reason is not None
          and "allow-list" in receipt.failure_reason)


def test_empty_allow_list_exposes_nothing():
    m = base_manifest(allowed_tools=[])
    host = RunbookHost(
        client=ScriptedClient([]),
        resolver=MemoryResolverStub({"executive-snapshot@4.2.0": m}),
        connector_health=lambda c: True,
    )
    host._registry = FakeRegistry(["a", "b", "c", "admin_delete_all"])
    surface = host._tool_surface(m)
    check("empty allow-list fails closed (no tools exposed)", surface == [])


def test_version_mismatch_rejected():
    m = base_manifest(version="9.9.9")
    host = RunbookHost(
        client=ScriptedClient([]),
        resolver=MemoryResolverStub({"executive-snapshot@4.2.0": m}),
        connector_health=lambda c: True,
    )
    receipt = host.execute("executive-snapshot", "4.2.0")
    check("resolved version must equal requested version",
          receipt.failure_reason is not None
          and "version mismatch" in receipt.failure_reason)


def test_missing_content_hash_rejected():
    m = base_manifest()
    del m["content_hash"]
    host = RunbookHost(
        client=ScriptedClient([]),
        resolver=MemoryResolverStub({"executive-snapshot@4.2.0": m}),
        connector_health=lambda c: True,
    )
    receipt = host.execute("executive-snapshot", "4.2.0")
    check("unsigned manifest (no content_hash) is rejected",
          receipt.failure_reason is not None
          and "content_hash" in receipt.failure_reason)


def test_unsupported_prerequisite_rejected():
    m = base_manifest(prerequisites={
        "connectors": [],
        "checks": [{"id": "oauth", "type": "oauth", "ref": "quickbooks"}],
    })
    host = RunbookHost(
        client=ScriptedClient([]),
        resolver=MemoryResolverStub({"executive-snapshot@4.2.0": m}),
        connector_health=lambda c: True,
    )
    receipt = host.execute("executive-snapshot", "4.2.0")
    check("unsupported prerequisite type fails closed",
          receipt.failure_reason is not None
          and "unsupported prerequisite" in receipt.failure_reason)


def test_unsupported_checkpoint_rejected():
    m = base_manifest(checkpoints=[
        {"id": "cp-val", "kind": "validation", "required": True,
         "condition": "divergence_checked"},
    ])
    host = RunbookHost(
        client=ScriptedClient([]),
        resolver=MemoryResolverStub({"executive-snapshot@4.2.0": m}),
        connector_health=lambda c: True,
    )
    receipt = host.execute("executive-snapshot", "4.2.0")
    check("unregistered validation checkpoint fails closed",
          receipt.failure_reason is not None
          and "validator" in receipt.failure_reason)


class MemoryResolverStub:
    def __init__(self, store: Dict[str, Dict[str, Any]]):
        self._store = store

    def __call__(self, runbook_id: str, version: str):
        return self._store.get(f"{runbook_id}@{version}")


def main():
    test_schema_validation()
    test_content_hash()
    test_prerequisites_fail_closed()
    test_checkpoint_observation()
    test_checkpoint_not_satisfied_fails()
    test_checkpoint_timeout()
    test_allow_list_enforced()
    test_not_found()
    test_no_executor_fails_closed()
    test_executor_error_blocks_completion()
    test_unlisted_tool_rejected()
    test_empty_allow_list_exposes_nothing()
    test_version_mismatch_rejected()
    test_missing_content_hash_rejected()
    test_unsupported_prerequisite_rejected()
    test_unsupported_checkpoint_rejected()

    print("runbook.v1 conformance suite")
    print("=" * 46)
    for r in RESULTS:
        print(r)
    print("=" * 46)
    print(f"PASS: {PASS}  FAIL: {FAIL}")
    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()
