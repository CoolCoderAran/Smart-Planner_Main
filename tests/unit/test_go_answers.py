"""The Python rule engine is the reference for the one in Go, and a part of its answers is on file for Go's own tests
(engine-go/internal/lisp/testdata/python_answers.json). Is it still what Python says?"""
import json

from support import rule_answers


def test_the_answers_on_file_are_still_the_ones_python_gives():
    with open(rule_answers.FILE, encoding="utf-8") as file:
        filed = json.load(file)
    now = json.loads(json.dumps(rule_answers.answers()))
    for part in ("programs", "rules"):
        changed = [(old, new) for old, new in zip(filed[part], now[part]) if old != new]
        assert changed == [], "If the rule language is meant to change: python tests/support/rule_answers.py, then make Go agree"
    assert filed == now
    assert len(filed["programs"]) > 350 and len(filed["rules"]) > 100
    said = {program["error"]["code"] for program in filed["programs"] if "error" in program}
    assert {"SYNTAX_ERROR", "COMPILE_ERROR", "FORBIDDEN_SYMBOL", "RUNTIME_ERROR", "DEPTH_LIMIT", "STEP_LIMIT", "MEMORY_LIMIT"} <= said
