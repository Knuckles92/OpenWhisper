"""Offline tests for the OpenAI Decisions API judge (POST /v1/decisions, gpt-6-luna)."""
from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from meeting import live_signals
from meeting.agent import typesafe_signals
from services.ai import openai_decisions, typesafe
from services.actions import routing
from services.actions.model import Action, ActionKind
from services.ai.openai_decisions import (
    OpenAIDecisionsJudge,
    build_request,
    parse_response,
)
from services.settings import SettingsKey, TypeSafeProvider, resolve_typesafe_provider
from services.ai.typesafe import ChoiceAnswer, FollowingJudge, TypeSafeError, TypeSafeJudge

NOUL_Q = {"q": {"type": "noul", "instructions": "Is it?"}}
CHOICE_Q = {
    "q": {
        "type": "choice",
        "instructions": "Which?",
        "criteria": {"a": "Option A", "b": "Option B"},
    }
}
SCORE_Q = {
    "q": {
        "type": "score",
        "instructions": "How severe?",
        "criteria": ["low", "mid", "high"],
    }
}


class RecordingTransport:
    def __init__(self, status=200, body=None, exc=None):
        self.status = status
        self.body = body
        self.exc = exc
        self.calls = []

    def __call__(self, payload, timeout_s):
        self.calls.append((payload, timeout_s))
        if self.exc is not None:
            raise self.exc
        return self.status, self.body if isinstance(self.body, str) else json.dumps(self.body)


class TestBuildRequest:
    def test_encodes_string_and_structured_inputs(self):
        req_str = build_request("plain text", NOUL_Q)
        assert req_str["model"] == openai_decisions.MODEL == "gpt-6-luna"
        assert req_str["input"] == "plain text"

        req_dict = build_request({"window": "hello"}, NOUL_Q)
        assert req_dict["input"] == [{
            "role": "user",
            "content": [{"type": "input_json", "data": {"window": "hello"}}],
        }]

        req_list_objs = build_request([{"a": 1}, {"b": 2}], NOUL_Q)
        assert req_list_objs["input"] == [{
            "role": "user",
            "content": [{"type": "input_json", "data": [{"a": 1}, {"b": 2}]}],
        }]

        req_other = build_request(["one", "two"], NOUL_Q)
        assert req_other["input"] == '["one", "two"]'

    def test_maps_noul_to_predicate_and_folds_criteria(self):
        req = build_request(
            {"text": "ok"},
            {
                "q": {
                    "type": "noul",
                    "instructions": "Is it urgent?",
                    "criteria": {"true": "Needs action today", "false": "Can wait"},
                }
            },
        )
        assert req["questions"] == [{
            "type": "predicate",
            "name": "q",
            "instructions": "Is it urgent?\nCriteria: true: Needs action today; false: Can wait",
        }]

    def test_maps_choice_with_string_dict_and_none_descriptions(self):
        req = build_request(
            {"dictation": "Claude, fix this"},
            {
                "route": {
                    "type": "choice",
                    "instructions": {"question": "Which action?", "action_names": ["Claude"]},
                    "criteria": {
                        "c1": {"name": "Claude", "does": "Asks Claude."},
                        "plain": None,
                        "none": "Ordinary dictation.",
                    },
                }
            },
        )
        [q] = req["questions"]
        assert q["type"] == "choice"
        assert q["name"] == "route"
        assert isinstance(q["instructions"], str)
        assert "Which action?" in q["instructions"]
        assert q["choices"] == [
            {"value": "c1", "description": json.dumps({"name": "Claude", "does": "Asks Claude."}, ensure_ascii=False)},
            {"value": "plain"},
            {"value": "none", "description": "Ordinary dictation."},
        ]

    def test_maps_score_levels_from_strings_and_dicts(self):
        req = build_request(
            "Broken export",
            {
                "sev": {
                    "type": "score",
                    "instructions": "How severe?",
                    "criteria": [
                        "Cosmetic",
                        {"label": "Workaround", "description": "Another way works."},
                        {"label": "Blocked"},
                    ],
                }
            },
        )
        assert req["questions"] == [{
            "type": "score",
            "name": "sev",
            "instructions": "How severe?",
            "levels": [
                {"label": "Cosmetic"},
                {"label": "Workaround", "description": "Another way works."},
                {"label": "Blocked"},
            ],
        }]

    @pytest.mark.parametrize("questions", [
        {},
        {"q": {"type": "bogus", "instructions": "x"}},
        {"q": {"type": "choice", "instructions": "x", "criteria": {"only_one": "desc"}}},
        {"q": {"type": "score", "instructions": "x", "criteria": ["only_one"]}},
        {"q": {"type": "score", "instructions": "x", "criteria": [f"l{i}" for i in range(11)]}},
    ])
    def test_rejects_invalid_question_shapes(self, questions):
        with pytest.raises(TypeSafeError):
            build_request("text", questions)

    def test_rejects_over_400_questions(self):
        too_many = {f"q{i}": {"type": "noul", "instructions": "x"} for i in range(401)}
        with pytest.raises(TypeSafeError):
            build_request("text", too_many)


class TestParseResponse:
    def test_translates_predicate_choice_and_score_out_of_order(self):
        questions = {
            "urgent": {"type": "noul", "instructions": "Urgent?"},
            "dept": {"type": "choice", "instructions": "Dept?", "criteria": {"billing": "B", "tech": "T"}},
            "sev": {"type": "score", "instructions": "Sev?", "criteria": ["low", "mid", "high"]},
        }
        body = {
            "model": "gpt-6-luna",
            "answers": [
                {
                    "type": "score",
                    "name": "sev",
                    "score": 1.25,
                    "confidence": 0.8,
                    "probabilities": [
                        {"value": 0, "label": "low", "probability": 0.1},
                        {"value": 1, "label": "mid", "probability": 0.55},
                        {"value": 2, "label": "high", "probability": 0.35},
                    ],
                },
                {
                    "type": "choice",
                    "name": "dept",
                    "choice": "billing",
                    "confidence": 0.96,
                    "probabilities": [
                        {"value": "billing", "probability": 0.98},
                        {"value": "tech", "probability": 0.02},
                    ],
                },
                {
                    "type": "predicate",
                    "name": "urgent",
                    "probability": 0.92,
                },
            ],
        }
        parsed = parse_response(body, questions)
        assert parsed == {
            "urgent": {"type": "noul", "noul": 0.92},
            "dept": {
                "type": "choice",
                "choice": "billing",
                "confidence": 0.96,
                "probabilities": {"billing": 0.98, "tech": 0.02},
            },
            "sev": {"type": "score", "score": 1.25, "confidence": 0.8},
        }

    def test_rejects_refusal(self):
        body = {"answers": [{"type": "refusal", "name": "q"}]}
        with pytest.raises(TypeSafeError, match="refused"):
            parse_response(body, NOUL_Q)

    @pytest.mark.parametrize("body, questions", [
        ({"no_answers": True}, NOUL_Q),
        ({"answers": {}}, NOUL_Q),
        ({"answers": [{"type": "predicate", "name": "other", "probability": 0.5}]}, NOUL_Q),
        ({"answers": [{"type": "choice", "name": "q", "choice": "a"}]}, NOUL_Q),
        ({"answers": [{"type": "predicate", "name": "q", "probability": True}]}, NOUL_Q),
        ({"answers": [{"type": "predicate", "name": "q", "probability": 1.5}]}, NOUL_Q),
        ({"answers": [{"type": "choice", "name": "q", "choice": "zzz", "confidence": 0.9}]}, CHOICE_Q),
        ({"answers": [{"type": "choice", "name": "q", "choice": True, "confidence": 0.9}]}, CHOICE_Q),
        ({"answers": [{"type": "choice", "name": "q", "choice": "a", "confidence": True}]}, CHOICE_Q),
        ({"answers": [{"type": "choice", "name": "q", "choice": "a", "confidence": 0.8,
                       "probabilities": [{"value": "a", "probability": True}]}]}, CHOICE_Q),
        ({"answers": [{"type": "score", "name": "q", "score": 5.0, "confidence": 0.5}]}, SCORE_Q),
        ({"answers": [{"type": "score", "name": "q", "score": True, "confidence": 0.5}]}, SCORE_Q),
    ])
    def test_rejects_malformed_responses(self, body, questions):
        with pytest.raises(TypeSafeError):
            parse_response(body, questions)


class TestOpenAIDecisionsJudge:
    def test_requires_key(self):
        with pytest.raises(ValueError, match="OpenAI API key"):
            OpenAIDecisionsJudge("")

    def test_ask_and_usage_tracking(self):
        transport = RecordingTransport(body={
            "model": "gpt-6-luna",
            "answers": [{"type": "predicate", "name": "q", "probability": 0.88}],
            "usage": {
                "input_tokens": 210,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                "output_tokens": 0,
                "total_tokens": 210,
            },
        })
        judge = OpenAIDecisionsJudge("sk-test", transport=transport, timeout_s=2.5)
        assert judge.noul({"text": "hi"}, "Is it?") == 0.88
        payload, timeout = transport.calls[0]
        assert payload["model"] == "gpt-6-luna"
        assert payload["input"] == [{
            "role": "user",
            "content": [{"type": "input_json", "data": {"text": "hi"}}],
        }]
        assert payload["questions"] == [{"type": "predicate", "name": "q", "instructions": "Is it?"}]
        assert timeout == 2.5
        assert judge.usage.requests == 1 and judge.usage.failures == 0
        assert judge.usage.input_tokens == 210

    def test_choice_convenience(self):
        transport = RecordingTransport(body={
            "answers": [{
                "type": "choice",
                "name": "q",
                "choice": "b",
                "confidence": 0.8,
                "probabilities": [
                    {"value": "a", "probability": 0.1},
                    {"value": "b", "probability": 0.9},
                ],
            }]
        })
        judge = OpenAIDecisionsJudge("sk-test", transport=transport)
        answer = judge.choice("state", "Which?", {"a": "A", "b": "B"})
        assert answer == ChoiceAnswer("b", 0.8, {"a": 0.1, "b": 0.9})

    def test_posts_to_openai_endpoint_through_shared_http_post(self, monkeypatch):
        post = Mock(return_value=(200, json.dumps({
            "model": "gpt-6-luna",
            "answers": [{"type": "predicate", "name": "q", "probability": 0.95}],
            "usage": {"input_tokens": 55, "output_tokens": 0, "total_tokens": 55},
        })))
        monkeypatch.setattr(typesafe, "_http_post", post)
        judge = OpenAIDecisionsJudge("sk-live")
        assert judge.noul("Broken screen", "Damaged?") == 0.95
        payload, _timeout = post.call_args.args
        assert payload["model"] == "gpt-6-luna"
        assert post.call_args.kwargs == {
            "api_key": "sk-live",
            "endpoint": "https://api.openai.com/v1/decisions",
            "extra_headers": {},
        }

    @pytest.mark.parametrize("transport", [
        RecordingTransport(status=429, body=""),
        RecordingTransport(status=200, body="not json"),
        RecordingTransport(status=200, body={"answers": [{"type": "refusal", "name": "q"}]}),
        RecordingTransport(exc=TimeoutError("slow")),
    ])
    def test_failures_return_none_and_count(self, transport):
        judge = OpenAIDecisionsJudge("sk-test", transport=transport)
        assert judge.noul("x", "Is it?") is None
        assert judge.usage.failures == 1

    def test_oversized_state_and_empty_questions_skip_transport(self):
        transport = RecordingTransport(body={"answers": []})
        judge = OpenAIDecisionsJudge("sk-test", transport=transport)
        assert judge.ask("x", {}) is None
        assert judge.noul("x" * (typesafe.MAX_STATE_CHARS + 1), "Is it?") is None
        assert transport.calls == []

    def test_warning_rate_limited(self, caplog):
        clock = [0.0]
        transport = RecordingTransport(status=500, body="")
        judge = OpenAIDecisionsJudge("sk-test", transport=transport, monotonic=lambda: clock[0])
        with caplog.at_level("WARNING", logger="services.ai.typesafe"):
            judge.noul("x", "a")
            clock[0] = 1.0
            judge.noul("x", "a")
        assert sum(1 for r in caplog.records if r.levelname == "WARNING") == 1

    def test_same_connection_and_following_judge(self):
        a = OpenAIDecisionsJudge("sk-1")
        assert a.same_connection(OpenAIDecisionsJudge("sk-1"))
        assert not a.same_connection(OpenAIDecisionsJudge("sk-2"))
        assert not a.same_connection(TypeSafeJudge("sk-1"))

        jev = TypeSafeJudge("ts-k", transport=RecordingTransport(
            body={"answers": {"q": {"type": "noul", "noul": 0.4}}}))
        luna = OpenAIDecisionsJudge("oa-k", transport=RecordingTransport(
            body={"answers": [{"type": "predicate", "name": "q", "probability": 0.9}]}))
        active = [jev]
        following = FollowingJudge(lambda: active[0])
        assert following.noul("x", "Is it?") == 0.4
        active[0] = luna
        assert following.model == "gpt-6-luna"
        assert following.noul("x", "Is it?") == 0.9


class TestSettingsAndVerification:
    def test_route_resolution_and_factory(self, monkeypatch):
        assert resolve_typesafe_provider({SettingsKey.TYPESAFE_PROVIDER: "openai"}) == TypeSafeProvider.OPENAI
        route = typesafe.route_from_settings({"typesafe_provider": "openai"})
        assert route is typesafe.OPENAI_ROUTE
        assert route.endpoint == "https://api.openai.com/v1/decisions"
        assert route.model == "gpt-6-luna"
        assert route.credential_env == "OPENAI_API_KEY"
        assert route.host == "api.openai.com"
        assert route.key_label == "OpenAI API key"
        assert route.key_phrase == "an OpenAI API key"
        assert route.is_local is False
        assert typesafe.route_is_local({"typesafe_provider": "openai"}) is False

        monkeypatch.setattr(typesafe, "resolve_credential", {"OPENAI_API_KEY": "sk-test"}.get)
        assert typesafe.key_present({"typesafe_provider": "openai"}) is True
        assert typesafe.key_present({"typesafe_provider": "typesafe"}) is False
        assert typesafe.is_configured({"typesafe_enabled": True, "typesafe_provider": "openai"}) is True

        judge = typesafe.judge_from_settings(
            {"typesafe_enabled": True, "typesafe_provider": "openai"}, timeout_s=2.0,
        )
        assert isinstance(judge, OpenAIDecisionsJudge)
        assert judge.route is typesafe.OPENAI_ROUTE
        assert judge.timeout_s == 2.0

    def test_verify_key_over_openai_decisions(self):
        transport = RecordingTransport(body={
            "model": "gpt-6-luna",
            "answers": [{"type": "predicate", "name": "q", "probability": 1.0}],
        })
        ok, detail = typesafe.verify_key("sk-test", route=typesafe.OPENAI_ROUTE, transport=transport)
        assert ok is True
        assert "api.openai.com" in detail and "gpt-6-luna" in detail
        payload = transport.calls[0][0]
        assert payload["model"] == "gpt-6-luna"
        assert payload["input"] == [{
            "role": "user",
            "content": [{"type": "input_json", "data": {"text": "ok"}}],
        }]
        assert payload["questions"] == [{
            "type": "predicate",
            "name": "q",
            "instructions": "Is `text` non-empty?",
        }]

    @pytest.mark.parametrize("status, ok_expected, fragment", [
        (401, False, "rejected the key"),
        (403, False, "denied access"),
        (404, False, "Decisions API"),
        (429, True, "rate limiting"),
        (500, False, "HTTP 500"),
    ])
    def test_verify_key_status_classes(self, status, ok_expected, fragment):
        ok, detail = typesafe.verify_key(
            "sk-test", route=typesafe.OPENAI_ROUTE,
            transport=RecordingTransport(status=status, body={}),
        )
        assert ok is ok_expected
        assert fragment in detail

    def test_verify_key_reports_refusal_and_network_error(self):
        ok, detail = typesafe.verify_key(
            "sk-secret", route=typesafe.OPENAI_ROUTE,
            transport=RecordingTransport(body={"answers": [{"type": "refusal", "name": "q"}]}),
        )
        assert ok is False and "refused" in detail and "sk-secret" not in detail

        ok, detail = typesafe.verify_key(
            "sk-secret", route=typesafe.OPENAI_ROUTE,
            transport=RecordingTransport(exc=OSError("unreachable")),
        )
        assert ok is False and "api.openai.com" in detail and "sk-secret" not in detail


class TestFeatureIntegration:
    def test_live_signals_batched_highlights_preserve_complete_distribution(self):
        rows = [
            {"id": "s1", "start_s": 5.0, "text": "We agreed to launch on May 12."},
            {"id": "s2", "start_s": 25.0, "text": "Sounds good, everyone is aligned."},
        ]
        state, questions = live_signals.window_request(rows, {"questions": []}, highlights=True, radar=False)

        def answer_all(payload, timeout_s):
            answers = []
            for q in payload["questions"]:
                if q["type"] == "predicate":
                    p = 0.92 if q["name"] == "decision" else 0.05
                    answers.append({"type": "predicate", "name": q["name"], "probability": p})
                else:
                    vals = [c["value"] for c in q["choices"]]
                    chosen = "s1" if q["name"] == "decision_anchor" else "none"
                    answers.append({
                        "type": "choice",
                        "name": q["name"],
                        "choice": chosen,
                        "confidence": 0.9,
                        "probabilities": [
                            {"value": v, "probability": 0.9 if v == chosen else 0.05}
                            for v in vals
                        ],
                    })
            return 200, json.dumps({"model": "gpt-6-luna", "answers": answers})

        judge = OpenAIDecisionsJudge("sk-test", transport=answer_all)
        answers = judge.ask(state, questions)
        ops = live_signals.window_ops(0, state, answers, {"questions": []})
        assert len(ops) == 1 and ops[0]["op"] == "publish_highlights"
        [pulse] = ops[0]["pulses"]
        assert pulse["kind"] == "decision" and pulse["segment_id"] == "s1"
        assert pulse["assessment"]["source_probability"] == 0.9
        assert pulse["assessment"]["source_rank"] == 1

    def test_topic_shift_and_voice_commands(self):
        transport = RecordingTransport(body={
            "answers": [{"type": "predicate", "name": "q", "probability": 0.82}]
        })
        judge = OpenAIDecisionsJudge("sk-test", transport=transport)
        assert typesafe_signals.topic_shift_probability(judge, "Budget talk", "Deployment plan") == 0.82

        cmd_transport = RecordingTransport(body={
            "answers": [{
                "type": "choice",
                "name": "q",
                "choice": "mark_decision",
                "confidence": 0.91,
                "probabilities": [
                    {"value": k, "probability": 0.91 if k == "mark_decision" else 0.01}
                    for k in typesafe_signals.VOICE_COMMAND_CRITERIA
                ],
            }]
        })
        cmd_judge = OpenAIDecisionsJudge("sk-test", transport=cmd_transport)
        ans = typesafe_signals.voice_command_choice(
            cmd_judge, "Note taker, mark that as a decision.", ["We ship Friday."], ["note taker"],
        )
        assert ans is not None and ans.choice == "mark_decision" and ans.confidence == 0.91

    def test_voice_routing_plan_translates_and_reads_cleanly(self):
        actions = [
            Action(id="c1", name="Ask Claude", kind=ActionKind.CLIPBOARD, spoken_names=("Claude",)),
            Action(id="t1", name="Todo", kind=ActionKind.CLIPBOARD),
        ]
        plan = routing.plan("Claude, summarize the release notes", routing.ROUTE_AUTO, actions)
        assert plan is not None
        req = build_request(plan.state, plan.questions)
        by_name = {q["name"]: q for q in req["questions"]}
        assert set(by_name) == {"route", "payload"}
        assert all("value" in c for c in by_name["payload"]["choices"])

        first_span = by_name["payload"]["choices"][0]["value"]
        body = {
            "answers": [
                {
                    "type": "choice",
                    "name": "route",
                    "choice": "c1",
                    "confidence": 0.94,
                    "probabilities": [
                        {"value": c["value"], "probability": 0.94 if c["value"] == "c1" else 0.06}
                        for c in by_name["route"]["choices"]
                    ],
                },
                {
                    "type": "choice",
                    "name": "payload",
                    "choice": first_span,
                    "confidence": 0.9,
                    "probabilities": [
                        {"value": c["value"], "probability": 0.9 if c["value"] == first_span else 0.02}
                        for c in by_name["payload"]["choices"]
                    ],
                },
            ]
        }
        judge = OpenAIDecisionsJudge("sk-test", transport=RecordingTransport(body=body))
        answers = judge.ask(plan.state, plan.questions)
        judgment = plan.read(answers)
        assert judgment is not None
        assert judgment.action_id == "c1"
        assert judgment.payload == "Summarize the release notes"

    def test_remote_host_builds_openai_decisions_judge(self, monkeypatch):
        from services.remote_asr.ai_host import HostAIServices

        monkeypatch.setattr(typesafe, "resolve_credential", {"OPENAI_API_KEY": "sk-host"}.get)
        service = HostAIServices(
            settings_loader=lambda: {
                SettingsKey.TYPESAFE_ENABLED: True,
                SettingsKey.TYPESAFE_PROVIDER: TypeSafeProvider.OPENAI,
                SettingsKey.REMOTE_HOST_FAST_JUDGMENTS: True,
            },
            host_name="Desk",
        )
        judge, route_id = service._build_host_judge(service._settings())
        assert route_id == TypeSafeProvider.OPENAI
        assert isinstance(judge, OpenAIDecisionsJudge)
        assert judge.model == "gpt-6-luna"

        post = Mock(return_value=(200, json.dumps({
            "model": "gpt-6-luna",
            "answers": [{"type": "predicate", "name": "q", "probability": 0.91}],
        })))
        monkeypatch.setattr(typesafe, "_http_post", post)
        reply = service._handle_fast_judge(
            {"state": {"text": "ok"}, "questions": NOUL_Q}, b"",
        )
        assert reply["provider"] == TypeSafeProvider.OPENAI
        assert reply["model"] == "gpt-6-luna"
        assert reply["answers"] == {"q": {"type": "noul", "noul": 0.91}}
        assert post.call_args.kwargs["endpoint"] == "https://api.openai.com/v1/decisions"
