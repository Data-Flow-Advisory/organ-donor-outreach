# organ-donor-outreach

A pure decision organ that decides **stale-donor fleet outreach** — which
compute-donor machines to nudge awake, on which channel, how urgently —
and parses inbound donor replies into intents.

Extracted from the discovery-engine service
[`app/services/donor_outreach.py`](https://github.com/Data-Flow-Advisory/discovery-engine/blob/main/app/services/donor_outreach.py)
(item #11567 Phase 2). The Flask service keeps the side effects (DB queries
over `WorkerMachine` rows, the Telegram relay send, the `PendingWidgetAction`
insert); this organ keeps only the **pure decision logic** those side effects
wrap.

## Overview

This organ implements the **pure organ contract** from the Data-Flow-Advisory
orchestrator. It:

- Takes a fleet snapshot as input (machines with `last_seen_at`, chat binding,
  pause state) plus a reference time
- Decides which donor machines are stale enough to wake, at what severity and
  urgency, on which channel (`telegram` when a chat_id is bound, `manual`
  otherwise), excluding operator-owned and paused machines
- Parses any inbound donor reply text into an intent
  (`restarted` / `out_until` / `stop` / `freeform`) plus the resulting
  `paused_until` instant and ack copy
- Returns structured output with a rationale and a confidence metric
- Is deterministic, side-effect-free, and stdlib-only (no external deps)
- Handles empty / time-less state gracefully (fail-safe)

## Signature

```python
def decide(state: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
    """Decide stale-donor outreach actions from a fleet snapshot."""
```

## Ports (connection standard)

Per the orchestrator's [`CONNECTORS.md`](https://github.com/Data-Flow-Advisory/orchestrator/blob/feat/drift-gate/CONNECTORS.md),
this organ declares a typed [`ports.json`](ports.json) so the composer can wire
it by type rather than by hand:

| Direction | Port (`state`/`output` key) | Type | Required |
|-----------|-----------------------------|------|----------|
| input  | `machines` | `FleetSnapshot`        | yes |
| output | `actions`  | `DonorOutreachActions` | —   |
| output | `replies`  | `DonorReplyAcks`       | —   |

**Not ports.** `now` (read from `state`/`context`) is the reference clock — a
control scalar supplied by the substrate, not a wired data input — so it is
not declared. The `overall` disposition string and the `summary` count bag are
derived diagnostics, not connectable typed wires, so they are excluded too.

**Proposed types.** None of the 19 seed types in the shared vocabulary
(`types.json`) describe a fleet-of-machines liveness snapshot, a list of donor
wake-actions, or a list of reply-acks. This PR therefore proposes three new
types — `FleetSnapshot`, `DonorOutreachActions`, `DonorReplyAcks` — carrying
`"proposed": true` in the vendored `types.json` so they are reviewed (not
silently minted) before the upstream vocabulary adopts them. The vendored
`types.json` is a snapshot of `orchestrator@feat/drift-gate`
(blob `97479ad`) for offline conformance.

The conformance Action runs [`ports_check.py`](ports_check.py), which asserts
`ports.json` parses, every declared type exists in the vocabulary, and `decide`
actually reads each declared input name (mutation witness) and writes each
declared output name.

## Input — fleet snapshot

```json
{
  "now": "2026-06-11T12:00:00",
  "machines": [
    {
      "id": 10,
      "display_name": "Ruth-Mac",
      "mac_address": "A1:B2:C3:D4:E5:F6",
      "last_seen_at": "2026-06-11T10:25:00",
      "operator_telegram_chat_id": 815200,
      "donor_outreach_paused_until": null,
      "reply_text": null
    }
  ]
}
```

`now` is the reference time (also accepted via `context["now"]`). The organ
**never reads the wall clock** — supplying `now` keeps it deterministic and
replayable. If no reference time is given, the organ returns `idle` (it cannot
compute staleness) but still parses replies that don't depend on `now`.

### Context (all optional)

| Key | Default | Meaning |
|-----|---------|---------|
| `stale_minutes` | `60` | Quiet-for threshold before a machine is "stale" |
| `escalate_multiple` | `4` | Stale × this → escalate (critical) |
| `escalate_hours` | `24` | OR quiet ≥ this many hours → escalate, whichever is smaller |
| `operator_chat_ids` | `[]` | Chat ids that are the operator's own machines (never nudged); list or CSV |
| `now` | — | Fallback reference time if `state["now"]` is absent |

## Output

```json
{
  "output": {
    "actions": [
      {
        "machine_id": 11,
        "display_name": "Chad-Mini",
        "channel": "manual",
        "severity": "critical",
        "urgency": "immediate",
        "reason": "stale_donor",
        "stale_minutes": 1620,
        "message": "Hey — quick one. The Mac thing we set up (Chad-Mini) ..."
      }
    ],
    "replies": [
      {
        "machine_id": 20,
        "intent": "out_until",
        "paused_until": "2026-06-20T00:00:00",
        "ack": "Got it — silenced until 2026-06-20. Safe travels."
      }
    ],
    "overall": "escalate",
    "summary": {
      "total": 3, "wake_now": 1, "escalate": 1, "paused": 0,
      "operator_excluded": 0, "unbound": 1, "fresh": 0,
      "unknown": 1, "replies": 1
    }
  },
  "rationale": "ESCALATE: 1 donor machine(s) critically quiet; ...",
  "self_metric": {"confidence": 0.667}
}
```

### Decision rules (faithful to the source service)

- **Stale** = `last_seen_at < now - stale_minutes`.
- **Escalate (critical/immediate)** when quiet ≥ `min(stale_minutes ×
  escalate_multiple, escalate_hours × 60)`; otherwise **warning/soon**.
- **Channel** = `telegram` if `operator_telegram_chat_id` is bound, else
  `manual` (the operator must copy/paste the body into WhatsApp — mirrors
  `send_wake_message`'s `channel="manual"` path).
- **Excluded**: machines whose chat_id is in `operator_chat_ids`
  (operator's own), machines with an active `donor_outreach_paused_until`,
  and machines with no `last_seen_at` (classified `unknown`, never nudged).
- **Reply grammar** (leading-word, case-insensitive — verbatim from the
  service regexes): `restarted/back/running/alive/awake/done/fixed/sorted/ok`
  → `restarted` (pause +4h); `out till|until YYYY-MM-DD` → `out_until`
  (pause to that date); `stop/unsubscribe/leave me alone/opt out` → `stop`
  (pause +30d); anything else → `freeform`.

### `overall`

- `escalate` — at least one critically-quiet donor
- `nudge` — stale donors to wake, none critical
- `idle` — nothing to do (or no reference time)

### Confidence

`0.5 + coverage × 0.5`, where `coverage` is the fraction of machines that
produced a definite disposition (i.e. had a usable `last_seen_at`). An empty
fleet is `1.0` (confidently nothing to do); an all-signal-less fleet floors at
`0.2`.

## Usage

```python
from organ import decide

state = {
    "now": "2026-06-11T12:00:00",
    "machines": [
        {"id": 11, "display_name": "Chad-Mini",
         "last_seen_at": "2026-06-09T09:00:00",
         "operator_telegram_chat_id": None},
    ],
}

result = decide(state, {"operator_chat_ids": [700100]})
# → output.overall == "escalate"
# → actions[0].channel == "manual" (no chat_id bound)
# → confidence reflects fleet signal coverage
```

Run the worked examples:

```bash
python samples/usage_example.py
```

## Integration with the orchestrator

1. discovery-engine collects the fleet snapshot (the same `WorkerMachine`
   rows `find_stale_donors` queries) into a plain dict.
2. Feed it to `decide(state, context)`.
3. The organ returns a prioritised wake-action list + parsed replies +
   confidence.
4. The orchestrator (Godmode / cron) executes the side effects: send via
   `telegram_relay` for `channel="telegram"`, surface a manual nudge for
   `channel="manual"`, apply `paused_until` from parsed replies.

**Properties for orchestration:** parallelisable (pure function), composable
(output feeds other decision layers), transparent (rationale explains every
decision), fail-safe (empty / time-less state → `idle`, no crash).

## Testing

```bash
python -m pytest test_organ.py -v
```

38 tests cover the signature/shape contract, empty + time-less fail-safe,
staleness thresholds, exclusions (paused / operator / unbound / unknown),
prioritisation ordering, the full reply grammar, message composition,
determinism + no-input-mutation, and ISO time parsing.

CI (`.github/workflows/conformance.yml`) runs the pure-organ conformance
checks across Python 3.8–3.12.

## Standing rule

`organ.py` must remain pure (stdlib-only: `re`, `datetime`, `typing`; no side
effects, no wall-clock reads). Flask/DB/Telegram coupling stays in
discovery-engine's `donor_outreach.py`; this organ consumes its state and
decides what to do about it.

**Related:** [organ-api-health](https://github.com/Data-Flow-Advisory/organ-api-health)
