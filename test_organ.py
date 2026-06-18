"""Test suite for the donor-outreach decision organ.

Verifies the pure-organ contract: deterministic, side-effect-free,
fail-safe on empty state, returns {output, rationale, self_metric}.
"""
import copy
import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from organ import (
    compose_wake_message,
    decide,
    parse_reply_intent,
)


SAMPLES_DIR = Path(__file__).parent / "samples"


# A fixed reference time so every test is deterministic.
NOW = "2026-06-11T12:00:00"
NOW_DT = datetime(2026, 6, 11, 12, 0, 0)


def _machine(**overrides):
    base = {
        "id": 1,
        "display_name": "Ruth-Mac",
        "mac_address": "A1:B2:C3:D4:E5:F6",
        "last_seen_at": None,
        "operator_telegram_chat_id": 555,
        "donor_outreach_paused_until": None,
        "reply_text": None,
    }
    base.update(overrides)
    return base


def _iso(dt):
    return dt.isoformat()


class TestSignatureAndShape(unittest.TestCase):
    def test_decide_signature(self):
        import inspect

        params = list(inspect.signature(decide).parameters.keys())
        self.assertEqual(params, ["state", "context"])

    def test_returns_envelope(self):
        result = decide({"now": NOW, "machines": []}, {})
        self.assertIn("output", result)
        self.assertIn("rationale", result)
        self.assertIn("self_metric", result)
        self.assertIsInstance(result["rationale"], str)
        self.assertIn("confidence", result["self_metric"])

    def test_confidence_in_range(self):
        result = decide({"now": NOW, "machines": []}, {})
        c = result["self_metric"]["confidence"]
        self.assertGreaterEqual(c, 0.0)
        self.assertLessEqual(c, 1.0)

    def test_output_has_required_fields(self):
        out = decide({"now": NOW, "machines": []}, {})["output"]
        self.assertIn("actions", out)
        self.assertIn("replies", out)
        self.assertIn("overall", out)
        self.assertIn("summary", out)
        self.assertIsInstance(out["actions"], list)
        self.assertIn(out["overall"], ["idle", "nudge", "escalate"])


class TestEmptyAndFailSafe(unittest.TestCase):
    def test_empty_state(self):
        result = decide({}, {})
        self.assertEqual(result["output"]["overall"], "idle")
        self.assertEqual(result["output"]["actions"], [])

    def test_none_state(self):
        result = decide(None, None)
        self.assertEqual(result["output"]["actions"], [])

    def test_no_now_returns_idle(self):
        """Without a reference time, staleness is uncomputable → idle."""
        state = {"machines": [_machine(last_seen_at="2026-01-01T00:00:00")]}
        result = decide(state, {})
        self.assertEqual(result["output"]["overall"], "idle")
        self.assertEqual(result["output"]["actions"], [])
        self.assertEqual(result["self_metric"]["confidence"], 0.1)

    def test_no_now_still_parses_out_until_reply(self):
        """out_until needs no 'now', so it resolves even without one."""
        state = {
            "machines": [_machine(reply_text="out till 2026-07-01")],
        }
        result = decide(state, {})
        replies = result["output"]["replies"]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]["intent"], "out_until")
        self.assertTrue(replies[0]["paused_until"].startswith("2026-07-01"))

    def test_empty_fleet_confident(self):
        result = decide({"now": NOW, "machines": []}, {})
        self.assertEqual(result["self_metric"]["confidence"], 1.0)


class TestStaleness(unittest.TestCase):
    def test_fresh_machine_no_action(self):
        fresh = _iso(NOW_DT - timedelta(minutes=5))
        state = {"now": NOW, "machines": [_machine(last_seen_at=fresh)]}
        result = decide(state, {})
        self.assertEqual(result["output"]["overall"], "idle")
        self.assertEqual(result["output"]["summary"]["fresh"], 1)

    def test_stale_machine_warns(self):
        stale = _iso(NOW_DT - timedelta(minutes=90))
        state = {"now": NOW, "machines": [_machine(last_seen_at=stale)]}
        result = decide(state, {})
        self.assertEqual(result["output"]["overall"], "nudge")
        actions = result["output"]["actions"]
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["severity"], "warning")
        self.assertEqual(actions[0]["urgency"], "soon")
        self.assertEqual(actions[0]["channel"], "telegram")

    def test_very_stale_escalates(self):
        # 30h quiet > escalate floor (min(4*60, 24*60)=240min) → critical.
        stale = _iso(NOW_DT - timedelta(hours=30))
        state = {"now": NOW, "machines": [_machine(last_seen_at=stale)]}
        result = decide(state, {})
        self.assertEqual(result["output"]["overall"], "escalate")
        self.assertEqual(result["output"]["actions"][0]["severity"], "critical")
        self.assertEqual(result["output"]["actions"][0]["urgency"], "immediate")
        self.assertEqual(result["output"]["summary"]["escalate"], 1)

    def test_exactly_at_threshold_is_fresh(self):
        # last_seen == cutoff is treated as fresh (>=).
        at = _iso(NOW_DT - timedelta(minutes=60))
        state = {"now": NOW, "machines": [_machine(last_seen_at=at)]}
        result = decide(state, {})
        self.assertEqual(result["output"]["summary"]["fresh"], 1)

    def test_custom_stale_minutes(self):
        seen = _iso(NOW_DT - timedelta(minutes=20))
        state = {"now": NOW, "machines": [_machine(last_seen_at=seen)]}
        result = decide(state, {"stale_minutes": 10})
        self.assertEqual(result["output"]["overall"], "nudge")


class TestExclusions(unittest.TestCase):
    def test_paused_machine_excluded(self):
        stale = _iso(NOW_DT - timedelta(hours=5))
        future_pause = _iso(NOW_DT + timedelta(days=2))
        state = {
            "now": NOW,
            "machines": [
                _machine(
                    last_seen_at=stale, donor_outreach_paused_until=future_pause
                )
            ],
        }
        result = decide(state, {})
        self.assertEqual(result["output"]["overall"], "idle")
        self.assertEqual(result["output"]["summary"]["paused"], 1)

    def test_expired_pause_does_not_exclude(self):
        stale = _iso(NOW_DT - timedelta(hours=5))
        past_pause = _iso(NOW_DT - timedelta(days=1))
        state = {
            "now": NOW,
            "machines": [
                _machine(
                    last_seen_at=stale, donor_outreach_paused_until=past_pause
                )
            ],
        }
        result = decide(state, {})
        self.assertEqual(result["output"]["summary"]["wake_now"], 1)

    def test_operator_machine_excluded(self):
        stale = _iso(NOW_DT - timedelta(hours=5))
        state = {
            "now": NOW,
            "machines": [_machine(last_seen_at=stale, operator_telegram_chat_id=999)],
        }
        result = decide(state, {"operator_chat_ids": [999]})
        self.assertEqual(result["output"]["summary"]["operator_excluded"], 1)
        self.assertEqual(result["output"]["actions"], [])

    def test_operator_chat_ids_csv(self):
        stale = _iso(NOW_DT - timedelta(hours=5))
        state = {
            "now": NOW,
            "machines": [_machine(last_seen_at=stale, operator_telegram_chat_id=42)],
        }
        result = decide(state, {"operator_chat_ids": "42, 99"})
        self.assertEqual(result["output"]["summary"]["operator_excluded"], 1)

    def test_unbound_chat_id_is_manual_channel(self):
        stale = _iso(NOW_DT - timedelta(hours=5))
        state = {
            "now": NOW,
            "machines": [
                _machine(last_seen_at=stale, operator_telegram_chat_id=None)
            ],
        }
        result = decide(state, {})
        action = result["output"]["actions"][0]
        self.assertEqual(action["channel"], "manual")
        self.assertEqual(result["output"]["summary"]["unbound"], 1)

    def test_missing_last_seen_is_unknown(self):
        state = {"now": NOW, "machines": [_machine(last_seen_at=None)]}
        result = decide(state, {})
        self.assertEqual(result["output"]["summary"]["unknown"], 1)
        self.assertEqual(result["output"]["actions"], [])


class TestPrioritisation(unittest.TestCase):
    def test_critical_sorts_before_warning(self):
        machines = [
            _machine(id=1, last_seen_at=_iso(NOW_DT - timedelta(minutes=90))),
            _machine(id=2, last_seen_at=_iso(NOW_DT - timedelta(hours=40))),
        ]
        result = decide({"now": NOW, "machines": machines}, {})
        actions = result["output"]["actions"]
        self.assertEqual(actions[0]["machine_id"], 2)  # critical first
        self.assertEqual(actions[0]["severity"], "critical")
        self.assertEqual(actions[1]["severity"], "warning")

    def test_longer_quiet_sorts_first_within_severity(self):
        machines = [
            _machine(id=1, last_seen_at=_iso(NOW_DT - timedelta(minutes=70))),
            _machine(id=2, last_seen_at=_iso(NOW_DT - timedelta(minutes=200))),
        ]
        result = decide({"now": NOW, "machines": machines}, {})
        actions = result["output"]["actions"]
        self.assertEqual(actions[0]["machine_id"], 2)


class TestReplyGrammar(unittest.TestCase):
    def test_restarted(self):
        intent, pu = parse_reply_intent("RESTARTED", NOW_DT)
        self.assertEqual(intent, "restarted")
        self.assertEqual(pu, NOW_DT + timedelta(hours=4))

    def test_restarted_synonyms(self):
        # Note: the ported regex anchors on \b, so a bare emoji ("✅")
        # does NOT match alone — a faithful quirk of donor_outreach.py.
        for word in ["back", "running", "done", "fixed", "ok", "alive"]:
            intent, _ = parse_reply_intent(word, NOW_DT)
            self.assertEqual(intent, "restarted", word)

    def test_out_until(self):
        intent, pu = parse_reply_intent("out till 2026-12-25", NOW_DT)
        self.assertEqual(intent, "out_until")
        self.assertEqual(pu, datetime(2026, 12, 25))

    def test_out_until_with_until_spelling(self):
        intent, pu = parse_reply_intent("OUT UNTIL 2026-08-01", NOW_DT)
        self.assertEqual(intent, "out_until")

    def test_stop(self):
        intent, pu = parse_reply_intent("stop", NOW_DT)
        self.assertEqual(intent, "stop")
        self.assertEqual(pu, NOW_DT + timedelta(days=30))

    def test_freeform(self):
        intent, pu = parse_reply_intent("what is this about?", NOW_DT)
        self.assertEqual(intent, "freeform")
        self.assertIsNone(pu)

    def test_empty_reply_is_freeform(self):
        self.assertEqual(parse_reply_intent("", NOW_DT)[0], "freeform")
        self.assertEqual(parse_reply_intent(None, NOW_DT)[0], "freeform")

    def test_reply_surfaced_in_decide(self):
        stale = _iso(NOW_DT - timedelta(hours=5))
        state = {
            "now": NOW,
            "machines": [_machine(last_seen_at=stale, reply_text="restarted")],
        }
        result = decide(state, {})
        replies = result["output"]["replies"]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]["intent"], "restarted")
        self.assertIn("4h", replies[0]["ack"])


class TestMessageComposition(unittest.TestCase):
    def test_wake_message_includes_name_and_duration(self):
        msg = compose_wake_message("Ruth-Mac", "3 hours")
        self.assertIn("Ruth-Mac", msg)
        self.assertIn("3 hours", msg)
        self.assertIn("RESTARTED", msg)

    def test_decide_message_uses_name_without_domain(self):
        stale = _iso(NOW_DT - timedelta(hours=2))
        state = {
            "now": NOW,
            "machines": [
                _machine(last_seen_at=stale, display_name="box.local.lan")
            ],
        }
        result = decide(state, {})
        self.assertIn("(box)", result["output"]["actions"][0]["message"])


class TestPurity(unittest.TestCase):
    def test_determinism(self):
        machines = [
            _machine(id=1, last_seen_at=_iso(NOW_DT - timedelta(minutes=90))),
            _machine(id=2, last_seen_at=_iso(NOW_DT - timedelta(hours=40))),
        ]
        state = {"now": NOW, "machines": machines}
        r1 = decide(copy.deepcopy(state), {})
        r2 = decide(copy.deepcopy(state), {})
        self.assertEqual(json.dumps(r1, sort_keys=True), json.dumps(r2, sort_keys=True))

    def test_no_input_mutation(self):
        machines = [_machine(id=1, last_seen_at=_iso(NOW_DT - timedelta(hours=5)))]
        state = {"now": NOW, "machines": machines}
        before = copy.deepcopy(state)
        decide(state, {})
        self.assertEqual(state, before)

    def test_json_serialisable_output(self):
        stale = _iso(NOW_DT - timedelta(hours=5))
        state = {"now": NOW, "machines": [_machine(last_seen_at=stale)]}
        result = decide(state, {})
        # Round-trips cleanly.
        json.loads(json.dumps(result))


class TestTimeParsing(unittest.TestCase):
    def test_trailing_z_tolerated(self):
        stale = (NOW_DT - timedelta(hours=5)).isoformat() + "Z"
        state = {"now": NOW + "Z", "machines": [_machine(last_seen_at=stale)]}
        result = decide(state, {})
        self.assertEqual(result["output"]["summary"]["wake_now"], 1)

    def test_now_from_context_fallback(self):
        stale = _iso(NOW_DT - timedelta(hours=5))
        state = {"machines": [_machine(last_seen_at=stale)]}
        result = decide(state, {"now": NOW})
        self.assertEqual(result["output"]["summary"]["wake_now"], 1)

    def test_garbage_timestamp_is_unknown(self):
        state = {"now": NOW, "machines": [_machine(last_seen_at="not-a-date")]}
        result = decide(state, {})
        self.assertEqual(result["output"]["summary"]["unknown"], 1)


# Pinned verdicts for the shipped sample fleets. The conformance Action
# and the round-trip tests above only check the OUTPUT SHAPE
# (overall in {idle,nudge,escalate}); that lets a verdict FLIP on a
# sample slip through CI green. These expectations pin each sample to its
# exact disposition so a behavioural regression in decide() — or a sample
# edited into disagreement with its own name — fails the suite.
SAMPLE_EXPECTATIONS = {
    "idle_fleet.json": {
        "overall": "idle",
        "confidence": 1.0,
        "summary": {
            "total": 3,
            "wake_now": 0,
            "escalate": 0,
            "paused": 1,
            "fresh": 2,
            "unknown": 0,
            "replies": 0,
        },
        "action_machine_ids": [],
        "reply_intents": [],
    },
    "nudge_fleet.json": {
        "overall": "nudge",
        "confidence": 1.0,
        "summary": {
            "total": 3,
            "wake_now": 3,
            "escalate": 0,
            "paused": 0,
            "fresh": 0,
            "unknown": 0,
            "unbound": 1,
            "replies": 0,
        },
        # All three are warnings; sorted by longest-quiet within severity.
        "action_machine_ids": [11, 12, 10],
        "action_severities": ["warning", "warning", "warning"],
        "reply_intents": [],
    },
    "escalate_fleet.json": {
        "overall": "escalate",
        "confidence": 0.833,
        "summary": {
            "total": 3,
            "wake_now": 2,
            "escalate": 1,
            "paused": 0,
            "fresh": 0,
            "unknown": 1,
            "unbound": 1,
            "replies": 1,
        },
        # Critical (id=20) sorts before warning (id=21).
        "action_machine_ids": [20, 21],
        "action_severities": ["critical", "warning"],
        "reply_intents": ["out_until"],
    },
}


class TestSamplesConform(unittest.TestCase):
    """Pin each shipped sample fleet to its exact verdict.

    Without this, the conformance Action's shape-only assertion
    (overall ∈ {idle,nudge,escalate}) would stay green even if a sample
    flipped from idle→escalate or a regression changed the action set —
    the exact CI-blindness gap that lets a green organ hide a verdict
    divergence.
    """

    def _decide_sample(self, filename):
        state = json.loads((SAMPLES_DIR / filename).read_text())
        return decide(state, {})

    def test_disk_matches_pins(self):
        """Every *.json sample on disk must have a pinned expectation, and
        vice-versa — so a newly-added sample can't sneak in unpinned and a
        deleted one can't leave a stale pin."""
        on_disk = {p.name for p in SAMPLES_DIR.glob("*.json")}
        pinned = set(SAMPLE_EXPECTATIONS)
        self.assertEqual(
            on_disk,
            pinned,
            f"sample files on disk {on_disk} disagree with pinned set {pinned}",
        )

    def test_sample_verdicts(self):
        for filename, exp in SAMPLE_EXPECTATIONS.items():
            with self.subTest(sample=filename):
                result = self._decide_sample(filename)
                out = result["output"]

                self.assertEqual(out["overall"], exp["overall"], filename)
                self.assertEqual(
                    result["self_metric"]["confidence"],
                    exp["confidence"],
                    filename,
                )

                # Summary counts (subset — only the pinned keys).
                for key, want in exp["summary"].items():
                    self.assertEqual(
                        out["summary"][key],
                        want,
                        f"{filename}: summary[{key}]",
                    )

                # Action ordering + identity.
                self.assertEqual(
                    [a["machine_id"] for a in out["actions"]],
                    exp["action_machine_ids"],
                    f"{filename}: action machine ids/order",
                )
                if "action_severities" in exp:
                    self.assertEqual(
                        [a["severity"] for a in out["actions"]],
                        exp["action_severities"],
                        f"{filename}: action severities",
                    )

                # Reply intents.
                self.assertEqual(
                    [r["intent"] for r in out["replies"]],
                    exp["reply_intents"],
                    f"{filename}: reply intents",
                )


if __name__ == "__main__":
    unittest.main()
