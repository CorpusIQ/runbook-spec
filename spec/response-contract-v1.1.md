# runbook.v1 — Response Contract Extension (v1.1 proposal)

**Status:** Proposal, not yet in the core spec
**Date:** 2026-08-19
**Maintainer:** CorpusIQ (corpusiq.io)

## 1. Why

runbook.v1 governs WHAT an agent does: process checkpoints, allow-lists,
fail-closed semantics. This extension governs WHAT THE ANSWER LOOKS LIKE.

Enterprise is not satisfied with "the model produced a report." It needs "the
model produced THE report" — the format the compliance team signed off on, the
layout the board expects, the visual recap that makes the numbers provable at
a glance. Format is a contract, not a preference.

## 2. The manifest field

```json
{
  "response_contract": {
    "format": "visual_recap",
    "template": "executive-v4",
    "required_elements": ["metric_cards", "trend_chart", "source_footer"],
    "fallback": "structured_text",
    "failure_policy": "fail_closed"
  }
}
```

| Field | Meaning |
|-------|---------|
| format | Named output shape (visual_recap, structured_report, table, raw) |
| template | Versioned render template, resolved by the host or a render tool |
| required_elements | Elements the final answer must contain (host-verifiable) |
| fallback | What to emit if the template render fails (never a silent downgrade) |
| failure_policy | fail_closed: runbook_failed if the contract cannot be honored |

## 3. How the host enforces it

1. The contract is bound into the host instruction layer, same as the workflow body.
2. The host (or a render tool in World B) produces the visual artifact deterministically.
3. On completion, the host validates the final answer against required_elements.
4. Missing elements = runbook_failed, never a normal answer.

## 4. The two enforcement worlds

**World A (host-side):** the host checks the final message. If the answer lacks
the required elements, it fails closed. Full enforcement.

**World B (third-party clients):** the server returns a rendered image content
block (PNG recap) plus the fact-layer text. The client renders the image
natively. Enforcement is soft (the model mediates the tool call) but the
visual itself is deterministic and cannot be corrupted by the model.

The render tool spec (vault/agent/research/render-tool-spec-world-b.md)
describes the World B implementation: chart_render and dashboard_render tools
returning text + image blocks with the CorpusIQ brand kit and source footer.

## 5. Open questions

1. Should required_elements be host-checked by DOM/schema inspection, or by
   presence of the render tool's artifact in the tool-call stream?
2. Should the receipt include a format_verified field? (Proposal: yes.)
3. Should templates be signed like runbooks? (Proposal: yes, v1.1.)

## 6. Conformance additions (planned)

- tc-25: valid response_contract accepted
- tc-26: missing required element -> runbook_failed
- tc-27: render tool output satisfies contract
- tc-28: fallback path emits structured_text, never silent
