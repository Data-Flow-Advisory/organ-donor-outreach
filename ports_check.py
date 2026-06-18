#!/usr/bin/env python3
"""Connection-standard conformance for organ-donor-outreach.

Implements the port check the orchestrator's CONNECTORS.md adds to
conformance:

  1. ``ports.json`` parses and has the {inputs:[{name,type,required}],
     outputs:[{name,type}]} shape.
  2. Every declared ``type`` exists in the shared vocabulary
     (``types.json``, vendored here from orchestrator@feat/drift-gate;
     types carrying ``"proposed": true`` are this organ's review-pending
     additions and count as present).
  3. ``decide`` actually **reads** each declared input name under
     ``state`` — proven by a mutation witness: removing the key from a
     representative sample changes the output.
  4. ``decide`` actually **writes** each declared output name under
     ``output`` — proven by running ``decide`` on a sample and asserting
     the key is present.

Pure stdlib; no network. Exits non-zero on any violation so the
conformance Action goes red.
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

from organ import decide

ROOT = Path(__file__).parent
# A sample that exercises BOTH output ports (actions AND replies) and is
# materially affected by the machines input — so it doubles as the
# read-witness and the write-witness fixture.
WITNESS_SAMPLE = "escalate_fleet.json"


def _fail(msg: str) -> None:
    print(f"✗ {msg}")
    sys.exit(1)


def main() -> None:
    # ---- 1. ports.json parses + shape ------------------------------------
    ports_path = ROOT / "ports.json"
    if not ports_path.exists():
        _fail("ports.json is missing")
    try:
        ports = json.loads(ports_path.read_text())
    except json.JSONDecodeError as e:
        _fail(f"ports.json does not parse: {e}")

    if not isinstance(ports, dict) or "inputs" not in ports or "outputs" not in ports:
        _fail("ports.json must be an object with 'inputs' and 'outputs' lists")
    inputs = ports["inputs"]
    outputs = ports["outputs"]
    if not isinstance(inputs, list) or not isinstance(outputs, list):
        _fail("ports.json 'inputs' and 'outputs' must both be lists")

    for port in inputs:
        if not {"name", "type", "required"} <= set(port):
            _fail(f"input port missing name/type/required: {port}")
        if not isinstance(port["required"], bool):
            _fail(f"input port 'required' must be a bool: {port}")
    for port in outputs:
        if not {"name", "type"} <= set(port):
            _fail(f"output port missing name/type: {port}")
    print(f"✓ ports.json parses ({len(inputs)} input(s), {len(outputs)} output(s))")

    # ---- 2. every type exists in the vocabulary --------------------------
    types_path = ROOT / "types.json"
    if not types_path.exists():
        _fail("types.json (vendored vocabulary) is missing")
    vocab = json.loads(types_path.read_text())
    known = vocab.get("types", vocab)
    if not isinstance(known, dict):
        _fail("types.json 'types' must be an object")

    for port in inputs + outputs:
        t = port["type"]
        if t not in known:
            _fail(f"type '{t}' (port '{port['name']}') not in vocabulary")
        if known[t].get("proposed"):
            print(f"  · type '{t}' is PROPOSED (review-pending, not yet upstream)")
    print(f"✓ all {len(inputs) + len(outputs)} declared type(s) exist in the vocabulary")

    # ---- load the witness sample -----------------------------------------
    sample_path = ROOT / "samples" / WITNESS_SAMPLE
    if not sample_path.exists():
        _fail(f"witness sample {WITNESS_SAMPLE} is missing")
    base_state = json.loads(sample_path.read_text())
    base_out = decide(copy.deepcopy(base_state), {})["output"]

    # ---- 3. decide READS each declared input (mutation witness) ----------
    for port in inputs:
        name = port["name"]
        if name not in base_state:
            _fail(f"input port '{name}' not present in witness sample {WITNESS_SAMPLE}")
        mutated = copy.deepcopy(base_state)
        del mutated[name]
        mutated_out = decide(mutated, {})["output"]
        if json.dumps(mutated_out, sort_keys=True) == json.dumps(base_out, sort_keys=True):
            _fail(
                f"input port '{name}' is not read by decide — removing it from "
                f"{WITNESS_SAMPLE} left the output unchanged"
            )
        print(f"✓ decide reads input '{name}' (output changes when it is removed)")

    # ---- 4. decide WRITES each declared output ---------------------------
    for port in outputs:
        name = port["name"]
        if name not in base_out:
            _fail(f"output port '{name}' not written under output by decide")
        print(f"✓ decide writes output '{name}'")

    print("\n✓ PORT CHECK PASSED — organ-donor-outreach conforms to the connection standard")


if __name__ == "__main__":
    main()
