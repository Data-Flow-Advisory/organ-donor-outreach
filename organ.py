"""organ-donor-outreach — pure decision organ for stale-donor fleet outreach.

Extracted from discovery-engine ``app/services/donor_outreach.py`` (item
#11567 Phase 2). The Flask service holds the side-effecting parts — DB
queries over ``WorkerMachine`` rows, the Telegram relay send, the
``PendingWidgetAction`` insert. This organ holds ONLY the pure decision
logic those side effects wrap:

  1. **Who to wake** — given a fleet snapshot, decide which donor
     machines are stale enough to nudge, at what urgency, on which
     channel (telegram when a chat_id is bound, manual otherwise),
     excluding operator-owned and paused machines. This is the pure
     core of ``find_stale_donors`` + ``compose_wake_message`` +
     the channel split in ``send_wake_message``.
  2. **How to read a reply** — map an inbound donor message to an
     intent (``restarted`` / ``out_until`` / ``stop`` / ``freeform``)
     and the resulting ``paused_until`` instant. This is the pure core
     of ``parse_donor_reply`` + the ack-copy selection in
     ``handle_donor_reply``.

Contract (Data-Flow-Advisory orchestrator pure-organ contract):

    decide(state, context) -> {"output", "rationale", "self_metric"}

Properties: pure function, deterministic, stdlib-only, fail-safe on
empty state, idempotent. No Flask, DB, network, or wall-clock reads —
the reference time is supplied as ``now`` so the organ stays
deterministic and replayable.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

# --------------------------------------------------------------------------
# Intent grammar — mirrors app/services/donor_outreach.py regexes verbatim.
# --------------------------------------------------------------------------
_RESTARTED_RE = re.compile(
    r"^\s*(restarted|back|running|alive|awake|done|fixed|sorted|ok|✅)\b",
    re.IGNORECASE,
)
_OUT_UNTIL_RE = re.compile(
    r"^\s*out\s+(?:till|until)\s+(?P<date>\d{4}-\d{2}-\d{2})\b",
    re.IGNORECASE,
)
_STOP_RE = re.compile(
    r"^\s*(stop|unsubscribe|leave\s+me\s+alone|opt\s*out)\b",
    re.IGNORECASE,
)

# Default tunables (overridable via context).
_DEFAULT_STALE_MINUTES = 60
# Escalate (critical) when a machine has been quiet for this multiple of
# the stale threshold OR this many absolute hours, whichever is smaller.
_DEFAULT_ESCALATE_MULTIPLE = 4
_DEFAULT_ESCALATE_HOURS = 24
# paused_until offsets applied by reply intent.
_RESTARTED_PAUSE_HOURS = 4
_STOP_PAUSE_DAYS = 30


# --------------------------------------------------------------------------
# Time helpers (pure — no wall-clock reads).
# --------------------------------------------------------------------------
def _parse_dt(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 string (or accept a datetime) into a naive UTC
    datetime. Returns None on anything unparseable. Trailing 'Z' and a
    '+00:00' offset are both tolerated and normalised to naive UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1]
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        # Fall back to a date-only form.
        try:
            dt = datetime.strptime(text[:10], "%Y-%m-%d")
        except ValueError:
            return None
    return dt.replace(tzinfo=None)


def _human_duration(td: timedelta) -> str:
    """'3 days' / '5 hours' / '20 minutes' — mirrors the service helper."""
    total = int(td.total_seconds())
    if total < 60:
        return f"{total} seconds"
    if total < 3600:
        return f"{total // 60} minutes"
    if total < 86400:
        h = total // 3600
        return f"{h} hour{'s' if h != 1 else ''}"
    d = total // 86400
    return f"{d} day{'s' if d != 1 else ''}"


def _coerce_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _operator_chat_ids(context: Dict[str, Any]) -> set:
    """Set of chat_ids that count as the operator, excluded from outreach.
    Accepts a list/CSV string under context['operator_chat_ids']."""
    raw = context.get("operator_chat_ids")
    out = set()
    if raw is None:
        return out
    if isinstance(raw, str):
        parts = raw.replace(";", ",").split(",")
    elif isinstance(raw, (list, tuple, set)):
        parts = list(raw)
    else:
        parts = [raw]
    for part in parts:
        cid = _coerce_int(part.strip() if isinstance(part, str) else part)
        if cid is not None:
            out.add(cid)
    return out


# --------------------------------------------------------------------------
# Message + reply composition (pure).
# --------------------------------------------------------------------------
def compose_wake_message(name: str, ago: str) -> str:
    """The friendly wake body — mirrors compose_wake_message's copy."""
    return (
        f"Hey — quick one. The Mac thing we set up ({name}) has been quiet "
        f"for about {ago}. Probably just gone to sleep when the lid closed. "
        "When you've got a sec could you open the lid and give it a minute "
        "to wake up? Should reconnect on its own. No rush, just whenever 🙏\n\n"
        "Reply RESTARTED when it's back, OUT TILL YYYY-MM-DD if you're "
        "away, or STOP to silence these nudges."
    )


def parse_reply_intent(
    text: str, now: Optional[datetime]
) -> Tuple[str, Optional[datetime]]:
    """Return (intent, paused_until) for a donor reply.

    Mirrors parse_donor_reply. ``now`` is required to compute the
    relative pauses for 'restarted' (+4h) and 'stop' (+30d); when it is
    None those intents still resolve but paused_until is left None.
    """
    body = (text or "").strip()
    if not body:
        return ("freeform", None)

    if _RESTARTED_RE.match(body):
        pu = now + timedelta(hours=_RESTARTED_PAUSE_HOURS) if now else None
        return ("restarted", pu)

    m = _OUT_UNTIL_RE.match(body)
    if m:
        try:
            d = datetime.strptime(m.group("date"), "%Y-%m-%d")
            return ("out_until", d)
        except ValueError:
            pass

    if _STOP_RE.match(body):
        pu = now + timedelta(days=_STOP_PAUSE_DAYS) if now else None
        return ("stop", pu)

    return ("freeform", None)


def _ack_for_intent(intent: str, paused_until: Optional[datetime]) -> str:
    """Ack copy per intent — mirrors handle_donor_reply's branches."""
    if intent == "restarted":
        return (
            "Cheers — that's noted. I'll leave it for at least 4h before "
            "checking back. Appreciate it 🙏"
        )
    if intent == "out_until":
        when = paused_until.strftime("%Y-%m-%d") if paused_until else "then"
        return f"Got it — silenced until {when}. Safe travels."
    if intent == "stop":
        return (
            "OK — silenced for 30 days. Reply RESTARTED any time to "
            "reopen the channel."
        )
    return (
        "Thanks — I'll pass that on. You can reply RESTARTED / OUT TILL "
        "YYYY-MM-DD / STOP for the quick paths."
    )


# --------------------------------------------------------------------------
# The organ.
# --------------------------------------------------------------------------
def _machine_name(machine: Dict[str, Any]) -> str:
    raw = (
        machine.get("display_name")
        or machine.get("mac_address")
        or "your Mac"
    )
    return str(raw).split(".")[0]


def _evaluate_machine(
    machine: Dict[str, Any],
    now: datetime,
    stale_minutes: int,
    escalate_multiple: int,
    escalate_hours: int,
    operator_chat_ids: set,
) -> Dict[str, Any]:
    """Classify a single machine into one of:
    wake / paused / operator_excluded / fresh / unknown.

    Returns a dict carrying the disposition and, for 'wake', the full
    action payload.
    """
    mid = machine.get("id")
    chat_id = _coerce_int(machine.get("operator_telegram_chat_id"))
    last_seen = _parse_dt(machine.get("last_seen_at"))
    paused_until = _parse_dt(machine.get("donor_outreach_paused_until"))

    # Operator-owned machines are never donors.
    if chat_id is not None and chat_id in operator_chat_ids:
        return {"disposition": "operator_excluded", "machine_id": mid}

    # No liveness signal at all — can't judge staleness.
    if last_seen is None:
        return {"disposition": "unknown", "machine_id": mid}

    cutoff = now - timedelta(minutes=stale_minutes)
    if last_seen >= cutoff:
        return {"disposition": "fresh", "machine_id": mid}

    # Stale. Respect an active pause window.
    if paused_until is not None and paused_until > now:
        return {"disposition": "paused", "machine_id": mid}

    quiet = now - last_seen
    quiet_minutes = quiet.total_seconds() / 60.0
    escalate_at_minutes = min(
        stale_minutes * escalate_multiple, escalate_hours * 60
    )
    if quiet_minutes >= escalate_at_minutes:
        severity, urgency = "critical", "immediate"
    else:
        severity, urgency = "warning", "soon"

    channel = "telegram" if chat_id is not None else "manual"
    name = _machine_name(machine)
    ago = _human_duration(quiet)

    return {
        "disposition": "wake",
        "machine_id": mid,
        "display_name": machine.get("display_name"),
        "channel": channel,
        "severity": severity,
        "urgency": urgency,
        "reason": "stale_donor",
        "stale_minutes": round(quiet_minutes),
        "message": compose_wake_message(name, ago),
    }


def decide(state: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
    """Decide stale-donor outreach actions from a fleet snapshot.

    Args:
        state: {
            "machines": [
                {
                    "id": int,
                    "display_name": str | None,
                    "mac_address": str | None,
                    "last_seen_at": ISO8601 | None,
                    "operator_telegram_chat_id": int | None,
                    "donor_outreach_paused_until": ISO8601 | None,
                    "reply_text": str | None,   # optional inbound message
                },
                ...
            ],
            "now": ISO8601,   # reference time (or supply via context["now"])
        }
        context: {
            "stale_minutes": int,            # default 60
            "operator_chat_ids": [int,...] | "csv",
            "escalate_multiple": int,        # default 4
            "escalate_hours": int,           # default 24
            "now": ISO8601,                  # fallback reference time
        }

    Returns the standard pure-organ envelope:
        {"output": {...}, "rationale": str, "self_metric": {"confidence": float}}
    """
    state = state or {}
    context = context or {}

    now = _parse_dt(state.get("now")) or _parse_dt(context.get("now"))

    stale_minutes = _coerce_int(context.get("stale_minutes")) or _DEFAULT_STALE_MINUTES
    escalate_multiple = (
        _coerce_int(context.get("escalate_multiple")) or _DEFAULT_ESCALATE_MULTIPLE
    )
    escalate_hours = (
        _coerce_int(context.get("escalate_hours")) or _DEFAULT_ESCALATE_HOURS
    )
    operator_chat_ids = _operator_chat_ids(context)

    raw_machines = state.get("machines")
    machines: List[Dict[str, Any]] = (
        [m for m in raw_machines if isinstance(m, dict)]
        if isinstance(raw_machines, list)
        else []
    )

    summary = {
        "total": len(machines),
        "wake_now": 0,
        "escalate": 0,
        "paused": 0,
        "operator_excluded": 0,
        "unbound": 0,
        "fresh": 0,
        "unknown": 0,
        "replies": 0,
    }
    actions: List[Dict[str, Any]] = []
    replies: List[Dict[str, Any]] = []

    # Fail-safe: no reference time → can't compute staleness. Still parse
    # any replies that don't need 'now' (out_until) and return idle.
    if now is None:
        for m in machines:
            reply_text = m.get("reply_text")
            if reply_text:
                intent, paused_until = parse_reply_intent(reply_text, None)
                summary["replies"] += 1
                replies.append(
                    {
                        "machine_id": m.get("id"),
                        "intent": intent,
                        "paused_until": paused_until.isoformat()
                        if paused_until
                        else None,
                        "ack": _ack_for_intent(intent, paused_until),
                    }
                )
        return {
            "output": {
                "actions": [],
                "replies": replies,
                "overall": "idle",
                "summary": summary,
            },
            "rationale": (
                "No reference time supplied (state['now'] / context['now']); "
                "cannot evaluate staleness. Returning idle. "
                f"Parsed {summary['replies']} reply(ies) where possible."
            ),
            "self_metric": {"confidence": 0.1},
        }

    for m in machines:
        verdict = _evaluate_machine(
            m,
            now,
            stale_minutes,
            escalate_multiple,
            escalate_hours,
            operator_chat_ids,
        )
        disp = verdict["disposition"]
        if disp == "wake":
            summary["wake_now"] += 1
            if verdict["channel"] == "manual":
                summary["unbound"] += 1
            if verdict["severity"] == "critical":
                summary["escalate"] += 1
            actions.append(
                {
                    "machine_id": verdict["machine_id"],
                    "display_name": verdict["display_name"],
                    "channel": verdict["channel"],
                    "severity": verdict["severity"],
                    "urgency": verdict["urgency"],
                    "reason": verdict["reason"],
                    "stale_minutes": verdict["stale_minutes"],
                    "message": verdict["message"],
                }
            )
        elif disp == "paused":
            summary["paused"] += 1
        elif disp == "operator_excluded":
            summary["operator_excluded"] += 1
        elif disp == "fresh":
            summary["fresh"] += 1
        else:  # unknown
            summary["unknown"] += 1

        reply_text = m.get("reply_text")
        if reply_text:
            intent, paused_until = parse_reply_intent(reply_text, now)
            summary["replies"] += 1
            replies.append(
                {
                    "machine_id": m.get("id"),
                    "intent": intent,
                    "paused_until": paused_until.isoformat()
                    if paused_until
                    else None,
                    "ack": _ack_for_intent(intent, paused_until),
                }
            )

    # Sort actions: most urgent first (critical before warning), then by
    # longest-quiet, then by machine id for stable ordering.
    _sev_rank = {"critical": 0, "warning": 1}
    actions.sort(
        key=lambda a: (
            _sev_rank.get(a["severity"], 9),
            -a["stale_minutes"],
            a["machine_id"] if a["machine_id"] is not None else 1 << 30,
        )
    )

    # Overall disposition.
    if summary["escalate"] > 0:
        overall = "escalate"
    elif summary["wake_now"] > 0:
        overall = "nudge"
    else:
        overall = "idle"

    confidence = _confidence(summary, machines)
    rationale = _rationale(overall, summary)

    return {
        "output": {
            "actions": actions,
            "replies": replies,
            "overall": overall,
            "summary": summary,
        },
        "rationale": rationale,
        "self_metric": {"confidence": confidence},
    }


def _confidence(summary: Dict[str, int], machines: List[Dict[str, Any]]) -> float:
    """Confidence reflects how much of the fleet had usable liveness signal.

    Empty fleet → 1.0 (confidently "nothing to do"). Otherwise the base
    is the fraction of machines that produced a definite disposition
    (i.e. NOT 'unknown' for missing last_seen_at), nudged up toward 1.0.
    """
    total = summary["total"]
    if total == 0:
        return 1.0
    known = total - summary["unknown"]
    coverage = known / total  # 0.0 - 1.0
    confidence = 0.5 + coverage * 0.5  # 0.5 - 1.0
    # A fleet that is entirely signal-less is barely better than guessing.
    if known == 0:
        confidence = 0.2
    return round(max(0.1, min(1.0, confidence)), 3)


def _rationale(overall: str, summary: Dict[str, int]) -> str:
    if overall == "escalate":
        head = (
            f"ESCALATE: {summary['escalate']} donor machine(s) critically "
            f"quiet; {summary['wake_now']} total wake action(s) queued."
        )
    elif overall == "nudge":
        head = (
            f"NUDGE: {summary['wake_now']} stale donor machine(s) to wake "
            f"({summary['unbound']} need manual contact — no chat_id bound)."
        )
    else:
        head = "IDLE: no donor machines need a wake message."
    tail = (
        f" Fleet={summary['total']}, fresh={summary['fresh']}, "
        f"paused={summary['paused']}, operator_excluded={summary['operator_excluded']}, "
        f"unknown={summary['unknown']}, replies={summary['replies']}."
    )
    return head + tail
