#!/usr/bin/env python3
"""Connection-standard port check for organ-donor-outreach.

Implements the conformance gate CONNECTORS.md adds on top of the pure-organ
contract:

  1. ``ports.json`` parses and has the {inputs, outputs} shape, every port
     carrying a ``name`` and a ``type``.
  2. Every declared ``type`` exists in the shared vocabulary (``types.json``,
     vendored from the orchestrator so this runs hermetically in CI).
  3. ``decide`` actually **reads each declared input name** under ``state``
     and **writes each declared output name** under ``output`` — sampled
     against the organ's own samples.

Pure-stdlib, no network, exits non-zero on any violation so the conformance
Action goes red. Mirrors the inline-python style of the existing workflow
steps; also exercised by ``TestPortsManifest`` in test_organ.py.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _fail(msg: str) -> "None":
    print(f"✗ {msg}")
    sys.exit(1)


def _load_json(name: str) -> dict:
    path = ROOT / name
    if not path.exists():
        _fail(f"{name} not found beside organ.py")
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as exc:  # pragma: no cover - exercised in CI
        _fail(f"{name} does not parse as JSON: {exc}")


def _ports(manifest: dict, key: str) -> list:
    raw = manifest.get(key)
    if not isinstance(raw, list):
        _fail(f"ports.json['{key}'] must be a list, got {type(raw).__name__}")
    out = []
    for i, p in enumerate(raw):
        if not isinstance(p, dict):
            _fail(f"ports.json['{key}'][{i}] must be an object")
        name = p.get("name")
        ptype = p.get("type")
        if not isinstance(name, str) or not name:
            _fail(f"ports.json['{key}'][{i}] missing a string 'name'")
        if not isinstance(ptype, str) or not ptype:
            _fail(f"ports.json['{key}'][{i}] ('{name}') missing a string 'type'")
        out.append({"name": name, "type": ptype, "required": p.get("required", True)})
    return out


def check() -> None:
    ports = _load_json("ports.json")
    vocab = _load_json("types.json")
    known_types = set((vocab.get("types") or {}).keys())
    if not known_types:
        _fail("types.json carries no 'types' vocabulary")

    inputs = _ports(ports, "inputs")
    outputs = _ports(ports, "outputs")
    if not inputs:
        _fail("ports.json declares no inputs")
    if not outputs:
        _fail("ports.json declares no outputs")

    # (2) every declared type exists in the vocabulary.
    for p in inputs + outputs:
        if p["type"] not in known_types:
            _fail(
                f"port '{p['name']}' declares type '{p['type']}' which is not "
                f"in types.json (known: {sorted(known_types)})"
            )
    print(f"✓ ports.json parses; {len(inputs)} input(s) + {len(outputs)} "
          f"output(s), all types in the vocabulary")

    # (3a) decide reads each declared input name under `state`.
    source = (ROOT / "organ.py").read_text()
    for p in inputs:
        n = re.escape(p["name"])
        pattern = rf"state(?:\.get\(\s*['\"]{n}['\"]|\[\s*['\"]{n}['\"]\s*\])"
        if not re.search(pattern, source):
            _fail(
                f"declared input '{p['name']}' is never read from `state` in "
                f"organ.py (expected state.get('{p['name']}') or "
                f"state['{p['name']}'])"
            )
    print(f"✓ decide() reads every declared input name from `state`: "
          f"{[p['name'] for p in inputs]}")

    # (3b) decide writes each declared output name under `output`, sampled
    # against the organ's own samples (plus the empty-state fail-safe).
    sys.path.insert(0, str(ROOT))
    from organ import decide  # noqa: E402  (import after path insert)

    sample_states = [{}]  # empty-state fail-safe must still shape `output`
    samples_dir = ROOT / "samples"
    for sf in sorted(samples_dir.glob("*.json")):
        try:
            sample_states.append(json.loads(sf.read_text()))
        except json.JSONDecodeError:
            continue

    declared_out = [p["name"] for p in outputs]
    for st in sample_states:
        result = decide(st, {})
        out = result.get("output")
        if not isinstance(out, dict):
            _fail("decide() did not return an 'output' object")
        for name in declared_out:
            if name not in out:
                _fail(
                    f"declared output '{name}' is absent from decide()'s "
                    f"output on a sample (got keys: {sorted(out.keys())})"
                )
    print(f"✓ decide() writes every declared output name under `output` "
          f"across {len(sample_states)} sample(s): {declared_out}")

    print("✓ connection-standard port check passed")


if __name__ == "__main__":
    check()
