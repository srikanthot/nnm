"""WORM logging governance test — append-only + tamper-evident (spec §2.7 / D6).

Proves the LLM-call log (a) appends one chained record per call, (b) re-verifies intact, and
(c) detects any later edit to a record (the hash chain breaks). No model is called.
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.output import worm


def test_worm_appends_and_chain_verifies(tmp_path):
    out = str(tmp_path)
    h1 = worm.log_call(out, "C1", touchpoint="adverse_media_judge",
                       prompt="screen name X", inputs={"name": "X"}, output={"decision": "no_true_match"})
    h2 = worm.log_call(out, "C1", touchpoint="member_chain.reasoner",
                       prompt="assess dossier", inputs={"pseudonymized": True}, output="draft text")
    assert h1 and h2 and h1 != h2
    path = os.path.join(out, "worm", "llm-C1.jsonl")
    assert os.path.exists(path)
    with open(path, encoding="utf-8") as f:
        lines = [l for l in f if l.strip()]
    assert len(lines) == 2
    # second record chains onto the first
    assert json.loads(lines[1])["prev_hash"] == h1
    intact, n = worm.verify_chain(path)
    assert intact and n == 2


def test_worm_detects_tampering(tmp_path):
    out = str(tmp_path)
    worm.log_call(out, "C2", touchpoint="adverse_media_judge", prompt="p1", output="o1")
    worm.log_call(out, "C2", touchpoint="adverse_media_judge", prompt="p2", output="o2")
    path = os.path.join(out, "worm", "llm-C2.jsonl")
    assert worm.verify_chain(path)[0] is True
    # edit the first record's prompt in place — the chain must now fail to verify
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    rec0 = json.loads(lines[0])
    rec0["prompt"] = "TAMPERED"
    lines[0] = json.dumps(rec0)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    intact, _n = worm.verify_chain(path)
    assert intact is False


def test_worm_never_raises_on_bad_output_dir():
    # observer must never crash the pipeline: a write failure returns '' instead of raising
    h = worm.log_call("", "C3", touchpoint="x", prompt="p", output=object())  # unserializable-ish
    assert isinstance(h, str)
