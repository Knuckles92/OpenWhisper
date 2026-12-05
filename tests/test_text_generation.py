"""Exercise real SDK serialization against in-memory HTTP providers."""
import json
import threading
from unittest.mock import MagicMock, patch

import httpx
import pytest
from openai import OpenAI

from services.ai.text_generation import TextGenerationError, generate
from services.ai.text_llm import (
    get_profile,
    list_profiles,
    provider_headers,
    snapshot_from_mapping,
    snapshot_from_profile,
    upsert_custom_profile,
)
from services.ai.text_model_catalog import model_spec
from services.cleanup.transcript_cleanup import TranscriptCleanup

CASES = [
    ("openai", "gpt-6-luna", "responses", "/v1/responses"),
    ("openai", "o4-mini", "responses", "/v1/responses"),
    ("openai", "gpt-5.6-luna", "responses", "/v1/responses"),
    ("openai", "gpt-4o-mini", "responses", "/v1/responses"),
    ("openai", "gpt-4.1-mini", "responses", "/v1/responses"),
    ("openai", "gpt-3.5-turbo", "chat", "/v1/chat/completions"),
    ("ollama", "llama3.2", "chat", "/v1/chat/completions"),
    ("vllm", "qwen3-8b", "chat", "/v1/chat/completions"),
    ("groq", "llama-3.3-70b-versatile", "chat", "/openai/v1/chat/completions"),
    ("opencode_go", "glm-5.2", "chat", "/zen/go/v1/chat/completions"),
    ("opencode_go", "gpt-5.6-luna", "responses", "/zen/go/v1/responses"),
    ("opencode_go", "minimax-m3", "anthropic", "/zen/go/v1/messages"),
    ("opencode_zen", "glm-5.2", "chat", "/zen/v1/chat/completions"),
    ("opencode_zen", "gpt-5.6-luna", "responses", "/zen/v1/responses"),
    ("opencode_zen", "claude-sonnet-4-6", "anthropic", "/zen/v1/messages"),
    ("opencode_zen", "gemini-3.1-pro", "google", "/zen/v1/models/gemini-3.1-pro:generateContent"),
]
NEW_PROVIDER_CASES = [case for case in CASES if case[0] in (
    "ollama", "vllm", "groq", "opencode_go", "opencode_zen",
)]
TOOL = {"type": "function", "function": {
    "name": "search_context_files", "description": "Find evidence",
    "parameters": {"type": "object", "properties": {"query": {"type": "string"}},
                   "required": ["query"]},
}}


def reply(protocol, tool=False):
    if protocol == "chat":
        message = {"role": "assistant", "content": "Clean text." if not tool else "",
                   "reasoning_content": "private reasoning"}
        if tool:
            message["tool_calls"] = [{"id": "call_1", "type": "function", "function": {
                "name": "search_context_files", "arguments": '{"query":"budget"}'}}]
        return {"choices": [{"message": message, "finish_reason": "tool_calls" if tool else "stop"}]}
    if protocol == "responses":
        output = [{"type": "reasoning", "id": "rs_1", "summary": [],
                   "encrypted_content": "signed-reasoning"}]
        output += [{"type": "function_call", "id": "fc_1", "call_id": "call_1",
                    "name": "search_context_files", "arguments": '{"query":"budget"}'}] if tool else [
            {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
             "content": [{"type": "output_text", "text": "Clean text.", "annotations": []}]}]
        return {"id": "resp_1", "status": "completed", "output": output}
    if protocol == "anthropic":
        content = [{"type": "thinking", "thinking": "private reasoning", "signature": "signed-reasoning"}]
        content += [{"type": "tool_use", "id": "call_1", "name": "search_context_files",
                     "input": {"query": "budget"}}] if tool else [{"type": "text", "text": "Clean text."}]
        return {"content": content, "stop_reason": "tool_use" if tool else "end_turn"}
    parts = [{"text": "private reasoning", "thought": True, "thoughtSignature": "signed-reasoning"}]
    parts += [{"functionCall": {"id": "call_1", "name": "search_context_files",
                               "args": {"query": "budget"}}, "thoughtSignature": "tool-signature"}] if tool else [
        {"text": "Clean text."}]
    return {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}]}


def client_for(provider, responses, requests):
    profile = get_profile(provider, {})
    def handler(request):
        requests.append(request)
        value = responses.pop(0)
        if callable(value):
            value = value()
        return httpx.Response(200, json=value)
    client = OpenAI(api_key="test-secret", base_url=profile.base_url or "https://api.openai.com/v1",
                    max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    return profile, client


@pytest.mark.parametrize("provider,model,protocol,path", CASES)
def test_wire_protocol_and_signed_tool_roundtrip(provider, model, protocol, path):
    requests = []
    profile, client = client_for(provider, [reply(protocol, True), reply(protocol)], requests)
    messages = [{"role": "system", "content": "Use evidence."}, {"role": "user", "content": "Budget?"}]
    with client:
        first = generate(client, profile, model=model, messages=messages, tools=[TOOL], session_id="meeting-1")
        assert first.tool_calls[0].id == "call_1"
        messages += [first.assistant_message, {"role": "tool", "tool_call_id": "call_1", "content": '{"hits":[]}'}]
        final = generate(client, profile, model=model, messages=messages, tools=[TOOL], session_id="meeting-1")
    assert final.text == "Clean text."
    for request in requests:
        assert request.url.path == path
        assert request.headers["authorization"] == "Bearer test-secret"
        if provider == "opencode_go":
            assert request.headers["x-opencode-session"] == "meeting-1"
            assert request.headers["user-agent"] == "OpenWhisper"
        else:
            assert "x-opencode-session" not in request.headers
    body = json.loads(requests[1].content)
    encoded = json.dumps(body)
    assert "call_1" in encoded
    assert "hits" in encoded
    assert "_google" not in encoded and "_anthropic" not in encoded and "_responses" not in encoded
    if protocol == "chat":
        assert body["messages"][2]["reasoning_content"] == "private reasoning"
    elif protocol == "responses":
        assert body["input"][2]["encrypted_content"] == "signed-reasoning"
        assert body["input"][-1]["type"] == "function_call_output"
        assert body["tools"][0]["strict"] is False
    elif protocol == "anthropic":
        assert body["messages"][1]["content"][0]["signature"] == "signed-reasoning"
        assert body["messages"][-1]["content"][0]["tool_use_id"] == "call_1"
    else:
        assert body["contents"][1]["parts"][1]["thoughtSignature"] == "tool-signature"
        assert body["contents"][-1]["parts"][0]["functionResponse"]["name"] == "search_context_files"


@pytest.mark.parametrize("provider,model,protocol,path", CASES)
def test_cleanup_preserves_raw_on_truncation(provider, model, protocol, path):
    raw = reply(protocol)
    if protocol == "chat":
        raw["choices"][0]["finish_reason"] = "length"
    elif protocol == "responses":
        raw["status"] = "incomplete"
    elif protocol == "anthropic":
        raw["stop_reason"] = "max_tokens"
    else:
        raw["candidates"][0]["finishReason"] = "MAX_TOKENS"
    profile, client = client_for(provider, [raw], [])
    with patch("services.cleanup.transcript_cleanup.create_openai_client", return_value=client):
        cleanup = TranscriptCleanup(provider, model, api_key="test-secret")
        assert cleanup.cleanup("raw transcript") == "raw transcript"
        assert cleanup.last_error
    client.close()


@pytest.mark.parametrize("provider,model,protocol,path", CASES)
def test_canceled_response_cannot_publish_tools(provider, model, protocol, path):
    canceled = threading.Event()
    def response():
        canceled.set()
        return reply(protocol, True)
    profile, client = client_for(provider, [response], [])
    with client, pytest.raises(TextGenerationError, match="canceled"):
        generate(client, profile, model=model, messages=[{"role": "user", "content": "Budget"}],
                 tools=[TOOL], cancel_event=canceled)


def test_snapshot_retains_ollama_host_and_protocol():
    profile = get_profile("ollama", {"ollama_base_url": "http://host-a:11434/v1"})
    snapshot = snapshot_from_profile(profile, "llama3.2")
    restored = snapshot_from_mapping(snapshot.to_dict()).to_profile()
    assert restored.base_url == "http://host-a:11434/v1"
    assert model_spec(restored, "llama3.2").protocol == "chat"
    assert "api_key" not in snapshot.to_dict()


def test_unknown_opencode_route_is_not_guessed():
    for provider in ("opencode_go", "opencode_zen"):
        with pytest.raises(ValueError, match="no supported API route"):
            model_spec(get_profile(provider, {}), "future-model")


def test_same_model_has_distinct_go_and_zen_protocols():
    assert model_spec(get_profile("opencode_go", {}), "minimax-m3").protocol == "anthropic"
    assert model_spec(get_profile("opencode_zen", {}), "minimax-m3").protocol == "chat"


@pytest.mark.parametrize(("model", "protocol", "reasoning"), [
    ("o4-mini", "responses", True),
    ("gpt-5.6-luna", "responses", True),
    ("gpt-4o-mini", "responses", False),
    ("gpt-4o-2024-08-06", "responses", False),
    ("gpt-4.1-mini", "responses", False),
    ("ft:gpt-4.1-mini-2025-04-14:org:custom:123", "responses", False),
    ("gpt-4", "chat", False),
    ("gpt-3.5-turbo", "chat", False),
    ("chatgpt-4o-latest", "chat", False),
    ("gpt-4o-audio-preview", "chat", False),
    ("gpt-4o-search-preview", "chat", False),
    ("gpt-4o-mini-transcribe", "chat", False),
])
def test_openai_model_routes_are_reasoning_aware(model, protocol, reasoning):
    spec = model_spec(get_profile("openai", {}), model)
    assert (spec.protocol, spec.reasoning) == (protocol, reasoning)


@pytest.mark.parametrize(("model", "protocol", "reasoning"), [
    ("o4-mini", "responses", True),
    ("gpt-4.1-mini", "responses", False),
])
def test_openai_routes_migrate_stale_meeting_metadata(model, protocol, reasoning):
    snapshot = snapshot_from_mapping({
        "profile_id": "openai", "name": "OpenAI", "kind": "openai",
        "base_url": None, "api_key_env": "OPENAI_API_KEY",
        "model_metadata": {"model": model, "protocol": "chat", "reasoning": True},
    })
    assert snapshot is not None
    spec = model_spec(snapshot.to_profile(), model)
    assert (spec.protocol, spec.reasoning) == (protocol, reasoning)


def test_empty_new_provider_model_does_not_reuse_previous_model():
    with patch("services.cleanup.transcript_cleanup.create_openai_client"):
        cleaner = TranscriptCleanup("openai", "gpt-test", api_key="test")
        cleaner.configure("ollama", "")
        assert cleaner.model == ""
        assert not cleaner.is_available()


def test_opencode_credentials_and_headers_are_separate():
    profiles = {p.id: p for p in list_profiles({})}
    assert profiles["opencode_go"].api_key_env != profiles["opencode_zen"].api_key_env
    assert "x-opencode-session" not in (provider_headers(profiles["groq"], "meeting") or {})
    assert not profiles["ollama"].requires_api_key


@pytest.mark.parametrize("provider", ["openai", "opencode_go"])
def test_responses_reasoning_preference_is_translated(provider):
    requests = []
    profile, client = client_for(provider, [reply("responses")], requests)
    with client:
        generate(client, profile, model="gpt-5.6-luna", messages=[{"role": "user", "content": "Hi"}],
                 reasoning_level="high")
    assert json.loads(requests[0].content)["reasoning"] == {"effort": "high"}


@pytest.mark.parametrize("model", ["gpt-4o-mini", "gpt-4.1-mini"])
def test_non_reasoning_responses_preserve_cleanup_temperature_and_json(model):
    requests = []
    profile, client = client_for("openai", [reply("responses")], requests)
    with client:
        generate(client, profile, model=model, messages=[{"role": "user", "content": "JSON please"}],
                 temperature=0, reasoning_level="high", response_format={"type": "json_object"})
    body = json.loads(requests[0].content)
    assert body["temperature"] == 0
    assert body["store"] is False
    assert body["text"]["format"] == {"type": "json_object"}
    assert "response_format" not in body
    assert "reasoning" not in body
    assert "include" not in body


@pytest.mark.parametrize("model", ["o3-mini", "o4-mini", "gpt-5.6-luna"])
def test_reasoning_responses_request_encrypted_context_and_omit_temperature(model):
    requests = []
    profile, client = client_for("openai", [reply("responses")], requests)
    with client:
        generate(client, profile, model=model, messages=[{"role": "user", "content": "Hi"}],
                 temperature=0, reasoning_level="high")
    body = json.loads(requests[0].content)
    assert body["include"] == ["reasoning.encrypted_content"]
    assert body["reasoning"] == {"effort": "high"}
    assert "temperature" not in body


@pytest.mark.parametrize("model,reasoning", [("gpt-4.1-mini", False), ("o4-mini", True)])
def test_custom_responses_cleanup_and_saved_meeting_tools(model, reasoning):
    settings, requests = {}, []
    profile = upsert_custom_profile(settings, name="Gateway", base_url="https://gateway.test/v1",
                                    protocol="responses")
    responses = [reply("responses"), reply("responses", True), reply("responses")]
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=responses.pop(0))
    client = OpenAI(api_key="dummy", base_url=profile.base_url, max_retries=0,
                    http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    with client, patch("services.ai.text_llm._load_settings", return_value=settings), patch(
        "services.cleanup.transcript_cleanup.create_openai_client", return_value=client
    ):
        cleaner = TranscriptCleanup(profile.id, model)
        assert cleaner.cleanup("raw transcript") == "Clean text."
        snapshot = snapshot_from_profile(profile, model)
        # Editing a live endpoint does not change a saved meeting's protocol.
        upsert_custom_profile(settings, profile_id=profile.id, name="Gateway", base_url=profile.base_url,
                              protocol="chat")
        restored = snapshot_from_mapping(snapshot.to_dict()).to_profile()
        assert model_spec(restored, model).protocol == "responses"
        messages = [{"role": "user", "content": "Budget?"}]
        first = generate(client, restored, model=model, messages=messages, tools=[TOOL])
        messages += [first.assistant_message, {"role": "tool", "tool_call_id": "call_1", "content": "hits"}]
        assert generate(client, restored, model=model, messages=messages, tools=[TOOL]).text == "Clean text."
    assert all(request.url.path == "/v1/responses" for request in requests)
    cleanup_body = json.loads(requests[0].content)
    if reasoning:
        assert "temperature" not in cleanup_body
    else:
        assert cleanup_body["temperature"] == 0
    tool_body = json.loads(requests[-1].content)
    assert tool_body["input"][1]["encrypted_content"] == "signed-reasoning"
    assert tool_body["input"][-1]["call_id"] == "call_1"
    assert tool_body["store"] is False


@pytest.mark.parametrize("model", ["gpt-4o-mini", "gpt-4.1-mini", "o4-mini"])
def test_sidecars_receive_responses_for_native_openai_models(model):
    from meeting.agent.opencode_sidecar import OpenCodeSidecarAgent
    from meeting.agent.pi_sidecar import PiSidecarAgent
    from meeting.interfaces import AgentConfig
    for cls in (PiSidecarAgent, OpenCodeSidecarAgent):
        agent = cls(payload_dir="unused-test-payload")
        agent._cfg = AgentConfig(meeting_id="meeting-1", provider="openai", model=model, api_key=None,
                                 system_prompt="Use evidence.")
        fields = agent._endpoint_fields()
        assert fields["model_metadata"]["protocol"] == "responses"
        assert fields["model_metadata"]["reasoning"] is model.startswith("o4")


@pytest.mark.parametrize("provider,model,protocol,path", CASES)
def test_direct_agent_recall_uses_protocol_tool_result(provider, model, protocol, path):
    from meeting.agent.openrouter_direct import DirectOpenRouterAgent
    from meeting.interfaces import AgentConfig
    profile, client = client_for(provider, [reply(protocol, True), reply(protocol)], [])
    agent = DirectOpenRouterAgent()
    agent._profile = profile
    agent._cfg = AgentConfig(meeting_id="meeting-1", provider=provider, model=model, api_key="test-secret", system_prompt="Use evidence.")
    agent._model = model
    agent._tools = MagicMock()
    agent._tools.search_context_files.return_value = {"hits": [], "text": "No matching evidence."}
    with client:
        result = agent._run_tool_mode(client, "Use evidence.", "Budget?", 10.0)
    assert result.ok
    agent._tools.search_context_files.assert_called_once_with(query="budget", relative_path=None, limit=10)


@pytest.mark.parametrize("provider,model,protocol,path", NEW_PROVIDER_CASES)
def test_pi_endpoint_metadata_and_old_bundle_detection(provider, model, protocol, path):
    from meeting.agent.pi_sidecar import PiSidecarAgent
    from meeting.interfaces import AgentConfig
    profile = get_profile(provider, {})
    agent = PiSidecarAgent(payload_dir="unused-test-payload")
    agent._cfg = AgentConfig(meeting_id="meeting-1", provider=provider, model=model, api_key=None, system_prompt="Use evidence.",
                             endpoint=snapshot_from_profile(profile, model).to_dict())
    fields = agent._endpoint_fields()
    assert fields["model_metadata"]["protocol"] == protocol
    assert "test-secret" not in json.dumps(fields)
    if provider == "opencode_go":
        assert fields["headers"]["x-opencode-session"] == "meeting-1"
    with pytest.raises(RuntimeError, match="Update the Pi"):
        agent._check_sidecar_text_support()
    agent._text_protocols = ["chat", "responses", "anthropic", "google"]
    agent._check_sidecar_text_support()


def test_ollama_catalog_filters_embeddings_and_snapshots_capabilities(local_server):
    from services.ai.text_llm import list_chat_models
    profile = get_profile("ollama", {})
    def handler(request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "test-embedding"}, {"id": "test-completion"}]})
        assert request.url.path == "/api/show"
        model = json.loads(request.content)["model"]
        return httpx.Response(200, json={"capabilities": ["embedding"] if "embedding" in model else ["completion"],
                                        "parameters": "num_ctx 8192"})
    requests = local_server(handler)
    assert list_chat_models(profile) == ["test-completion"]
    saved = snapshot_from_profile(profile, "test-completion")
    assert saved.model_metadata["tools"] is False
    assert saved.model_metadata["context_window"] == 8192
    assert saved.model_metadata["reasoning_format"] == ""
    assert len(requests) == 3


@pytest.mark.parametrize("status", [401, 403, 429, 404, 503])
def test_provider_http_failures_preserve_raw(status):
    profile = get_profile("groq", {})
    client = OpenAI(api_key="synthetic", base_url=profile.base_url, max_retries=0,
                    http_client=httpx.Client(transport=httpx.MockTransport(
                        lambda request: httpx.Response(status, json={"error": {"message": "Synthetic failure"}}))))
    with patch("services.cleanup.transcript_cleanup.create_openai_client", return_value=client):
        cleaner = TranscriptCleanup("groq", "llama-3.3-70b-versatile", api_key="synthetic")
        assert cleaner.cleanup("Keep this transcript") == "Keep this transcript"
        assert cleaner.last_error
    client.close()


@pytest.mark.parametrize("provider,model,protocol,path", NEW_PROVIDER_CASES)
def test_no_tool_support_uses_validated_json_and_rejects_prose(provider, model, protocol, path):
    from meeting.agent.openrouter_direct import DirectOpenRouterAgent
    requests = []
    profile, client = client_for(provider, [reply(protocol) for _ in range(4)], requests)
    agent = DirectOpenRouterAgent()
    agent._profile = profile
    agent._model = model
    agent._tools = MagicMock()
    with client:
        agent._probe_tool_support(client)
        assert agent._json_mode
        result = agent._run_json_mode(client, "Preserve evidence.", "Budget?", 10)
    assert not result.ok
    assert "invalid JSON" in result.error
    agent._tools.apply_agent_ops.assert_not_called()
    assert len(requests) == 4
    if protocol != "chat":
        assert "signed-reasoning" in requests[-1].content.decode()


LOCAL_BOX = upsert_custom_profile({}, name="Box", base_url="http://localhost:5000/v1")


def _prose_client(profile, requests):
    """A chat endpoint that answers every request in prose, never calling a tool."""
    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=reply("chat"))
    return OpenAI(api_key="test-secret", base_url=profile.base_url, max_retries=0,
                  http_client=httpx.Client(transport=httpx.MockTransport(handler)))


@pytest.mark.parametrize("profile,must_call", [
    (LOCAL_BOX, True),
    (upsert_custom_profile({}, name="Gateway", base_url="https://gateway.test/v1"), True),
    (get_profile("openrouter", {}), False),
])
def test_direct_agent_probe_needs_a_tool_call_unless_the_api_rejects_tools(profile, must_call):
    from meeting.agent.openrouter_direct import DirectOpenRouterAgent
    requests = []
    agent = DirectOpenRouterAgent()
    agent._profile = profile
    agent._model = "qwen3"
    with _prose_client(profile, requests) as client:
        agent._probe_tool_support(client)
    assert agent._json_mode is must_call
    assert requests[0]["tools"][0]["function"]["name"] == "noop"
    assert requests[0]["max_tokens"] == (512 if must_call else 16)


def test_pi_has_a_custom_localhost_model_call_the_test_tool():
    from meeting.agent.pi_sidecar import PiSidecarAgent
    from meeting.interfaces import AgentConfig

    def config(profile):
        return AgentConfig(meeting_id="meeting-1", provider=profile.id, model="qwen3", api_key=None,
                           system_prompt="Use evidence.",
                           endpoint=snapshot_from_profile(profile, "qwen3").to_dict())

    agent = PiSidecarAgent(payload_dir="unused-test-payload")
    agent._cfg = config(LOCAL_BOX)
    requests = []
    with patch("services.ai.text_llm.create_openai_client", return_value=_prose_client(LOCAL_BOX, requests)):
        with pytest.raises(RuntimeError, match="did not call the test tool"):
            agent._require_tool_calls("dummy")
    assert len(requests) == 1
    agent._cfg = config(get_profile("openrouter", {}))
    with patch("services.ai.text_llm.create_openai_client", side_effect=AssertionError("probed")):
        agent._require_tool_calls("key")


@pytest.mark.parametrize("level", ["light", "medium", "high", "custom"])
@pytest.mark.parametrize("reasoning,effort", [("off", "none"), ("low", "low"), ("medium", "medium"), ("high", "high")])
def test_luna_cleanup_serializes_presets_custom_prompts_and_reasoning(level, reasoning, effort):
    from config import config

    prompt = ("Format as a checklist." if level == "custom"
              else config.TRANSCRIPT_CLEANUP_LEVEL_PROMPTS[level])
    requests = []
    _, client = client_for("openai", [reply("responses")], requests)
    with client, patch("services.cleanup.transcript_cleanup.create_openai_client", return_value=client):
        cleanup = TranscriptCleanup("openai", api_key="test-secret", reasoning=reasoning)
        assert cleanup.cleanup("raw transcript", system_prompt=prompt) == "Clean text."
        assert cleanup.last_error is None
    body = json.loads(requests[0].content)
    assert requests[0].url.path == "/v1/responses"
    assert body["model"] == "gpt-6-luna"
    assert body["reasoning"] == {"effort": effort}
    assert body["input"] == [{"role": "system", "content": prompt},
                             {"role": "user", "content": "raw transcript"}]
    assert body["store"] is False
    assert body["max_output_tokens"] == 16384
    assert not {"temperature", "max_tokens", "reasoning_effort"} & body.keys()


@pytest.mark.parametrize("failure", ["empty", "refusal", "incomplete", "http", "timeout"])
def test_luna_cleanup_failure_keeps_raw_transcript(failure):
    requests = []
    def handler(request):
        requests.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if failure == "http":
            return httpx.Response(503, json={"error": {"message": "Unavailable"}})
        raw = reply("responses")
        if failure == "empty":
            raw["output"] = []
        elif failure == "refusal":
            raw["output"][-1]["content"] = [{"type": "refusal", "refusal": "Cannot comply"}]
        else:
            raw["status"] = "incomplete"
        return httpx.Response(200, json=raw)
    client = OpenAI(api_key="test-secret", max_retries=0,
                    http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    with client, patch("services.cleanup.transcript_cleanup.create_openai_client", return_value=client):
        cleanup = TranscriptCleanup("openai", api_key="test-secret")
        assert cleanup.cleanup("raw transcript") == "raw transcript"
        assert cleanup.last_error
    assert len(requests) == 1


def test_luna_off_mapping_does_not_change_other_models_or_custom_endpoints():
    for provider, model in [("openai", "o4-mini"), ("openai", "gpt-5.6-luna"),
                            ("openai", "gpt-4o-mini"), ("openrouter", "openai/gpt-6-luna")]:
        assert (model_spec(get_profile(provider, {}), model).thinking_levels or {}).get("off") is None


def test_custom_responses_luna_off_keeps_existing_endpoint_behavior():
    from services.ai.text_llm import TextLLMProfile

    profile = TextLLMProfile("custom_test", "Local endpoint", "custom",
                             "http://localhost:1234/v1", "", protocol="responses")
    assert model_spec(profile, "gpt-6-luna").thinking_levels is None
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=reply("responses"))
    with OpenAI(api_key="test", base_url=profile.base_url,
                http_client=httpx.Client(transport=httpx.MockTransport(handler))) as client:
        generate(client, profile, model="gpt-6-luna", reasoning_level="off",
                 messages=[{"role": "user", "content": "raw"}])
    assert "reasoning" not in json.loads(requests[0].content)


def test_every_capability_entry_is_reachable_through_a_route():
    """A model without a route is rejected before its capabilities are read."""
    from services.ai import text_model_catalog as catalog

    for kind, capabilities in catalog._CAPABILITIES.items():
        routed = set().union(*catalog._ROUTES[kind].values())
        assert not set(capabilities) - routed, kind


def test_every_capability_reasoning_format_survives_a_saved_snapshot():
    from services.ai import text_model_catalog as catalog

    formats = {
        entry["reasoning_format"]
        for capabilities in catalog._CAPABILITIES.values()
        for entry in capabilities.values()
        if entry.get("reasoning_format")
    }
    assert formats <= set(catalog._SAVED_REASONING_FORMATS)
