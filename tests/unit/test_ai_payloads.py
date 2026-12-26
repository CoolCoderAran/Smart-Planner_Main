"""Syllabix AI request/response shaping without a network (backend/ai.py): exactly one system
message and a ~1,024-token history budget, strict Structured Outputs schemas (every field
required, no extra properties), 1-5 task proposals, and the legacy payload sanitizer."""
import pytest
from openai.lib._parsing._completions import type_to_response_format_param
from pydantic import ValidationError

import ai
import openai_client


def task(title, **kw):
    base = dict(title=title, subject=None, due_date=None, due_time=None, estimated_minutes=None, priority=None)
    base.update(kw)
    return base


def roles(messages):
    return [m["role"] for m in messages]


def history_tokens(messages):
    return sum(ai.estimate_tokens(m["content"]) + ai.MESSAGE_TOKEN_OVERHEAD for m in messages)


# --------------------------------------------------------------------------- one system message + history budget
@pytest.fixture(scope="module")
def built():
    long_turns = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"turn-{i:02d} " + "x" * 1200}
                  for i in range(30)]                       # ~300 tokens each: far over budget
    dirty = ([{"role": "system", "content": "OLD SYSTEM PROMPT"}] + long_turns[:10]
             + [{"role": "system", "content": "DUPLICATED SYSTEM PROMPT"}] + long_turns[10:]
             + [{"role": "tool", "content": "junk"}, {"role": "user", "content": "   "}])
    return ai.build_terra_messages("What next?", [{"id": 1, "title": "Essay"}], history=dirty)


def test_exactly_one_system_message_and_it_leads(built):
    assert roles(built).count("system") == 1 and built[0]["role"] == "system"
    assert not any("SYSTEM PROMPT" in m["content"] for m in built[1:])


def test_history_holds_only_user_and_assistant_turns_within_budget(built):
    history = built[1:-1]
    assert set(roles(history)) <= {"user", "assistant"}
    assert 0 < history_tokens(history) <= ai.HISTORY_TOKEN_BUDGET


def test_oldest_turns_are_dropped_and_the_newest_kept_in_order(built):
    history = built[1:-1]
    assert history[-1]["content"].startswith("turn-29")
    assert not any(m["content"].startswith("turn-00") for m in history)
    assert [m["content"][:7] for m in history] == sorted(m["content"][:7] for m in history)


def test_the_question_is_last_and_task_context_lives_in_the_system_message(built):
    assert built[-1] == {"role": "user", "content": "What next?"}
    assert "USER_TASKS_CONTEXT" in built[0]["content"] and '"Essay"' in built[0]["content"]


def test_short_history_passes_through_untouched():
    short = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    assert ai.build_terra_messages("q", [], history=short)[1:-1] == short
    assert roles(ai.build_terra_messages("q", [], history=None)) == ["system", "user"]


def test_a_single_over_budget_newest_turn_is_cut_to_fit_never_dropped():
    kept = ai.trim_history([{"role": "user", "content": "old"}, {"role": "assistant", "content": "y" * 20000}])
    assert len(kept) == 1 and kept[0]["role"] == "assistant" and history_tokens(kept) <= ai.HISTORY_TOKEN_BUDGET


def test_of_a_long_older_turn_the_opening_stays_if_there_is_room_for_more_than_a_few_words():
    pasted, answer = {"role": "user", "content": "Read chapter 4. " * 250}, {"role": "assistant", "content": "z" * 800}
    kept = ai.trim_history([{"role": "user", "content": "old"}, pasted, answer])
    assert roles(kept) == ["user", "assistant"] and kept[1] == answer and pasted["content"].startswith(kept[0]["content"])
    assert ai.HISTORY_TOKEN_BUDGET - 4 <= history_tokens(kept) <= ai.HISTORY_TOKEN_BUDGET
    assert ai.trim_history([pasted, {"role": "assistant", "content": "z" * 3700}]) == [{"role": "assistant", "content": "z" * 3700}]


def test_the_budget_is_about_1024_tokens():
    assert ai.HISTORY_TOKEN_BUDGET == 1024 and ai.estimate_tokens("abcd" * 256) == 256


# --------------------------------------------------------------------------- strict schemas
def test_terra_reply_schema_is_strict_with_every_field_required():
    schema = type_to_response_format_param(ai.TerraReply)["json_schema"]
    assert schema["strict"] is True and schema["schema"]["additionalProperties"] is False
    assert set(schema["schema"]["required"]) == set(schema["schema"]["properties"])


def test_proposals_advertise_one_to_five_tasks():
    schema = type_to_response_format_param(ai.TerraReply)["json_schema"]["schema"]
    array = next(s for s in schema["properties"]["proposed_tasks"]["anyOf"] if s.get("type") == "array")
    assert array["minItems"] == 1 and array["maxItems"] == 5


@pytest.mark.parametrize("n", [1, 3, 5])
def test_one_to_five_tasks_are_accepted(n):
    r = ai.TerraReply(message="m", suggested_actions=[], proposed_schedule=[],
                      proposed_tasks=[task(f"T{i}") for i in range(n)])
    assert len(r.proposed_tasks) == n


def test_more_than_five_tasks_from_the_model_are_capped_to_the_first_five():
    r = ai.TerraReply.model_validate(dict(message="m", suggested_actions=[], proposed_schedule=[],
                                          proposed_tasks=[task(f"T{i}") for i in range(8)]))
    assert [t.title for t in r.proposed_tasks] == [f"T{i}" for i in range(5)]


def test_an_empty_list_means_no_proposal():
    r = ai.TerraReply.model_validate(dict(message="m", suggested_actions=[], proposed_schedule=[], proposed_tasks=[]))
    assert r.proposed_tasks is None


@pytest.mark.parametrize("payload", [
    dict(message="m", suggested_actions=[], proposed_schedule=[], proposed_tasks=[{"title": "x", "bogus": 1}]),
    dict(suggested_actions=[], proposed_schedule=[], proposed_tasks=None),                     # missing message
    dict(message="m", suggested_actions="not a list", proposed_schedule=[], proposed_tasks=None),
    dict(message="m", suggested_actions=[], proposed_schedule=[{"title": "x"}], proposed_tasks=None),
])
def test_malformed_model_output_is_rejected_by_the_schema(payload):
    with pytest.raises(ValidationError):
        ai.TerraReply.model_validate(payload)


def test_the_payload_sanitizer_caps_dict_input_and_drops_nulls_and_junk():
    p = ai._validate_ai_payload({"message": "m", "proposed_tasks": [task(f"T{i}", priority=1) for i in range(7)] + ["junk"]})
    assert len(p["proposed_tasks"]) == 5 and p["proposed_tasks"][0] == {"title": "T0", "priority": 1}


def test_the_legacy_single_proposed_task_is_still_understood():
    assert ai._validate_ai_payload({"message": "m", "proposed_task": task("Old")})["proposed_tasks"] == [{"title": "Old"}]


# --------------------------------------------------------------------------- anything but the expected JSON object
@pytest.mark.parametrize("payload", ["Study at 5", ["message"], 42, None])
def test_a_reply_that_is_not_a_json_object_is_refused(payload):
    with pytest.raises(ValueError, match="must be a JSON object"):
        ai._validate_ai_payload(payload)


def test_one_junk_field_never_costs_the_student_the_rest_of_the_reply():
    out = ai._validate_ai_payload({"message": "Start with the essay.", "suggested_actions": "not a list",
                                   "proposed_schedule": [{"title": "no times"}], "proposed_tasks": ["junk", None, {"title": "Read"}]})
    assert out == {"message": "Start with the essay.", "suggested_actions": [], "proposed_schedule": [],
                   "proposed_tasks": [{"title": "Read"}]}


# --------------------------------------------------------------------------- client configuration
@pytest.mark.parametrize("raw, seconds", [(None, 25.0), ("40", 40.0), ("0.01", 3.0), ("soon", 25.0)])
def test_a_bad_timeout_setting_never_disables_the_timeout(monkeypatch, raw, seconds):
    monkeypatch.delenv("AI_REQUEST_TIMEOUT_SECONDS", raising=False)
    if raw is not None:
        monkeypatch.setenv("AI_REQUEST_TIMEOUT_SECONDS", raw)
    made = {}
    monkeypatch.setenv("OPENAI_API_KEY", " sk-test-key ")
    monkeypatch.setattr("openai.OpenAI", made.update)
    openai_client.get_client()
    assert made == {"api_key": "sk-test-key", "max_retries": 1, "timeout": seconds}


@pytest.mark.parametrize("key", [None, "", "   ", "sk-proj-your_key_here"])
def test_a_missing_or_placeholder_key_is_not_configured(monkeypatch, key):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    if key is not None:
        monkeypatch.setenv("OPENAI_API_KEY", key)
    with pytest.raises(openai_client.AIError) as error:
        openai_client.get_client()
    assert error.value.code == "AI_NOT_CONFIGURED" and error.value.status == 503
