#!/usr/bin/env python3
"""Example usage of the donor-outreach decision organ.

Loads each sample fleet snapshot and prints the organ's decision:
which donor machines to wake, on which channel, how urgently, plus any
parsed inbound replies.
"""
import json
import sys
from pathlib import Path

# Make the parent dir importable so `from organ import decide` works.
sys.path.insert(0, str(Path(__file__).parent.parent))

from organ import decide  # noqa: E402


def print_decision(title: str, result: dict) -> None:
    output = result["output"]
    print("=" * 60)
    print(title)
    print("=" * 60)
    print(f"Overall: {output['overall'].upper()}")
    print(f"Confidence: {result['self_metric']['confidence']:.0%}")
    print(f"\n{result['rationale']}\n")

    if output["actions"]:
        print(f"Wake actions ({len(output['actions'])}):")
        for i, a in enumerate(output["actions"], 1):
            print(
                f"  {i}. machine #{a['machine_id']} ({a['display_name']}) "
                f"[{a['severity']}/{a['urgency']}] via {a['channel']} "
                f"— quiet {a['stale_minutes']}m"
            )
    if output["replies"]:
        print(f"\nParsed replies ({len(output['replies'])}):")
        for r in output["replies"]:
            print(
                f"  machine #{r['machine_id']}: intent={r['intent']} "
                f"paused_until={r['paused_until']}"
            )
    print()


def main() -> None:
    here = Path(__file__).parent
    samples = ["idle_fleet.json", "nudge_fleet.json", "escalate_fleet.json"]

    # The operator's own machines are excluded from outreach. In a real
    # deployment this comes from TELEGRAM_OPERATOR_CHAT_ID.
    context = {"operator_chat_ids": [700100]}

    for name in samples:
        with open(here / name) as f:
            state = json.load(f)
        print_decision(f"SAMPLE: {name}", decide(state, context))


if __name__ == "__main__":
    main()
