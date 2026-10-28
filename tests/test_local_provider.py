from __future__ import annotations

import io
import json
import os
import socket
import ssl
import urllib.error
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from crem_agent.cli import _rollover_context_tokens, build_parser
from crem_agent.autonomous import (AutonomousConfig, AutonomousRunner,
                                   _available_local_result_bytes,
                                   _projected_context_tokens,
                                   _projected_local_request_tokens)
from crem_agent.config import RunConfig
from crem_agent.errors import ConfigurationError, LocalProviderError, StateError
from crem_agent.local_provider import (LocalHTTPProvider, LocalProviderConfig,
                                       validate_local_base_url)
from crem_agent.provider_usage import summarize_provider_events
from crem_agent.schema import connect
from crem_agent.service import AgentService
from crem_agent.util import utcnow


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


class _Opener:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return _Response(json.dumps(response).encode())


def _provider(*responses):
    provider = LocalHTTPProvider(LocalProviderConfig(
        base_url="http://127.0.0.1:8080/v1", model="qwen-test", preflight_samples=1,
    ))
    provider._opener = _Opener(responses)
    return provider


def _reasoning_provider(*responses, effort="high", max_output_tokens=8_192):
    provider = LocalHTTPProvider(LocalProviderConfig(
        base_url="http://127.0.0.1:8080/v1", model="gpt-oss-120b",
        backend="vllm", reasoning_effort=effort,
        max_context_tokens=32_768, max_output_tokens=max_output_tokens,
        temperature=1.0, top_p=1.0, preflight_samples=1,
    ))
    provider._opener = _Opener(responses)
    return provider


@pytest.mark.parametrize("url", [
    "https://127.0.0.1:8080/v1",
    "http://example.org:8080/v1",
    "http://user:secret@127.0.0.1:8080/v1",
    "http://127.0.0.1:8080/v1?token=x",
    "http://127.0.0.1:8080",
    "http://127.0.0.1:808x/v1",
])
def test_local_base_url_rejects_non_loopback_or_credential_bearing_values(url):
    with pytest.raises(ConfigurationError):
        validate_local_base_url(url)


def test_remote_https_requires_explicit_opt_in_and_preserves_legacy_provenance():
    url = "https://llm.ai.e-infra.cz/v1/"
    with pytest.raises(ConfigurationError):
        validate_local_base_url(url)
    assert validate_local_base_url(url, allow_remote=True) == url.rstrip("/")
    config = LocalProviderConfig(base_url=url, model="gpt-oss-120b", allow_remote=True)
    config.validate()
    assert config.provenance()["base_url"] == url.rstrip("/")
    assert config.provenance()["allow_remote"] is True
    assert "allow_remote" not in replace(config, base_url="http://127.0.0.1/v1",
                                         allow_remote=False).provenance()


@pytest.mark.parametrize("url", [
    "http://llm.ai.e-infra.cz/v1", "https://user:secret@host/v1",
    "https://host/v1?token=secret", "https://host/v1#secret", "https:///v1",
    "https://host:invalid/v1", "https://ho\nst/v1", "file:///v1",
])
def test_remote_opt_in_still_rejects_unsafe_urls(url):
    with pytest.raises(ConfigurationError):
        validate_local_base_url(url, allow_remote=True)


def test_remote_provider_verifies_tls_and_rejects_redirects():
    provider = LocalHTTPProvider(LocalProviderConfig(
        base_url="https://llm.ai.e-infra.cz/v1", model="gpt-oss-120b", allow_remote=True,
    ), api_key="test-secret")
    tls = next(h for h in provider._opener.handlers
               if isinstance(h, urllib.request.HTTPSHandler))
    assert tls._context.verify_mode == ssl.CERT_REQUIRED
    assert tls._context.check_hostname is True
    redirect = next(h for h in provider._opener.handlers
                    if isinstance(h, urllib.request.HTTPRedirectHandler))
    with pytest.raises(LocalProviderError, match="redirected"):
        redirect.redirect_request(None, None, 302, "redirect", {}, "https://other/v1")
    provider._opener = _Opener([
        urllib.error.URLError(ssl.SSLCertVerificationError("certificate failure")),
    ])
    with pytest.raises(LocalProviderError) as caught:
        provider.list_models()
    assert caught.value.details["category"] == "TLS_VERIFICATION_FAILED"
    request = provider._opener.requests[0][0]
    assert request.full_url == "https://llm.ai.e-infra.cz/v1/models"
    assert request.get_header("Authorization") == "Bearer test-secret"
    assert "test-secret" not in json.dumps(provider.config.provenance())


def test_local_provider_rejects_header_injection_in_api_key():
    with pytest.raises(ConfigurationError, match="API key is invalid"):
        LocalHTTPProvider(LocalProviderConfig(
            base_url="http://127.0.0.1:8080/v1", model="qwen-test",
        ), api_key="secret\r\nInjected: value")


@pytest.mark.parametrize("backend", ["llama.cpp", "vllm", "sglang", "other"])
def test_local_provider_uses_one_transport_for_backend_provenance(backend):
    action = json.dumps({
        "action": "yield", "command": "", "message": "ready", "timeout_seconds": 30,
    })
    provider = LocalHTTPProvider(LocalProviderConfig(
        base_url="http://127.0.0.1:8080/v1", model="qwen-test", backend=backend,
    ))
    provider._opener = _Opener([{
        "id": "request-1", "model": "qwen-test",
        "choices": [{"message": {"content": action}}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7},
    }])

    result = provider.complete([{"role": "user", "content": "go"}])

    assert result["action"]["action"] == "yield"
    request = provider._opener.requests[0][0]
    assert request.full_url == "http://127.0.0.1:8080/v1/chat/completions"
    payload = json.loads(request.data)
    assert payload["response_format"]["type"] == "json_schema"
    assert "reasoning_effort" not in payload
    assert "include_reasoning" not in payload
    assert "chat_template_kwargs" not in payload


@pytest.mark.parametrize("effort", ["low", "medium", "high"])
def test_vllm_reasoning_effort_is_validated_and_preserved(effort):
    config = LocalProviderConfig(
        base_url="http://127.0.0.1:8080/v1", model="gpt-oss-120b",
        backend="vllm", reasoning_effort=effort,
    )

    config.validate()

    assert config.provenance()["reasoning_effort"] == effort


@pytest.mark.parametrize("effort", ["minimal", "xhigh", "max", "none", "HIGH"])
def test_local_provider_rejects_unsupported_reasoning_effort(effort):
    with pytest.raises(ConfigurationError, match="reasoning effort"):
        LocalProviderConfig(
            base_url="http://127.0.0.1:8080/v1", model="gpt-oss-120b",
            backend="vllm", reasoning_effort=effort,
        ).validate()


def test_local_provider_rejects_reasoning_effort_for_unimplemented_backend():
    with pytest.raises(ConfigurationError, match="requires backend=vllm"):
        LocalProviderConfig(
            base_url="http://127.0.0.1:8080/v1", model="reasoning-model",
            backend="llama.cpp", reasoning_effort="high",
        ).validate()


def test_explicit_openai_reasoning_api_is_independent_of_backend():
    response = {
        "model": "qwen-test", "choices": [{"message": {"content": json.dumps({
            "action": "yield", "command": "", "message": "ready", "timeout_seconds": 30,
        })}}], "usage": {"prompt_tokens": 10, "completion_tokens": 30},
    }
    provider = _provider(response)
    provider.config = replace(provider.config, backend="metacentrum",
                              reasoning_api="openai", reasoning_effort="low")
    provider.config.validate()
    provider.complete([{"role": "user", "content": "ready"}])
    payload = json.loads(provider._opener.requests[0][0].data)
    assert payload["reasoning_effort"] == "low"
    assert "include_reasoning" not in payload
    assert provider.config.provenance()["reasoning_api"] == "openai"


@pytest.mark.parametrize("options", [
    {"reasoning_api": "unknown"}, {"reasoning_api": "openai"},
    {"preflight_max_output_tokens": 0}, {"preflight_max_output_tokens": True},
    {"preflight_max_output_tokens": 4097}, {"preflight_multiturn": 1},
])
def test_optional_provider_settings_are_validated(options):
    with pytest.raises(ConfigurationError):
        LocalProviderConfig(base_url="http://127.0.0.1/v1", model="test", **options).validate()


def test_legacy_provider_provenance_omits_all_new_optional_settings():
    config = LocalProviderConfig(base_url="http://127.0.0.1/v1", model="test")
    assert not {"allow_remote", "reasoning_api", "preflight_max_output_tokens",
                "preflight_multiturn", "thinking"} & config.provenance().keys()


@pytest.mark.parametrize("thinking", [False, True])
def test_metacentrum_thinking_is_opt_in_and_preserved(thinking):
    provider = _provider({
        "choices": [{"message": {"content": json.dumps({
            "action": "yield", "command": "", "message": "ready", "timeout_seconds": 30,
        })}}], "usage": {"prompt_tokens": 10, "completion_tokens": 30},
    })
    provider.config = replace(provider.config, backend="metacentrum", thinking=thinking)
    provider.config.validate()
    provider.complete([{"role": "user", "content": "ready"}])
    payload = json.loads(provider._opener.requests[0][0].data)
    assert payload["chat_template_kwargs"] == {"thinking": thinking}
    assert "reasoning_effort" not in payload and "include_reasoning" not in payload
    assert provider.config.provenance()["thinking"] is thinking


@pytest.mark.parametrize("options", [
    {"backend": "vllm", "thinking": False},
    {"backend": "metacentrum", "thinking": 0},
    {"backend": "metacentrum", "thinking": "off"},
    {"backend": "metacentrum", "thinking": False, "reasoning_effort": "low", "reasoning_api": "openai"},
    {"backend": "metacentrum", "thinking": True, "reasoning_api": "openai"},
])
def test_metacentrum_thinking_rejects_ambiguous_or_unsupported_options(options):
    with pytest.raises(ConfigurationError, match="thinking"):
        LocalProviderConfig(base_url="http://127.0.0.1/v1", model="test", **options).validate()


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_hosted_agents_reject_local_thinking(agent):
    with pytest.raises(ConfigurationError, match="thinking requires --agent local"):
        AutonomousConfig(run_id="test-thinking", agent=agent, local_thinking=False).validate()


def test_explicit_multiturn_preflight_probes_nested_json_and_output_budget():
    def response(action, command=""):
        return {"model": "qwen-test", "choices": [{"message": {"content": json.dumps({
            "action": action, "command": command, "message": "ready", "timeout_seconds": 30,
        })}}], "usage": {"prompt_tokens": 10, "completion_tokens": 30}}

    command = "printf '%s\\n' '{\"probe\":\"ready\"}'"
    provider = _provider({"object": "list", "data": [{"id": "qwen-test"}]},
                         response("yield"), response("command", command), response("yield"))
    provider.config = replace(provider.config, preflight_max_output_tokens=1024,
                              preflight_multiturn=True)
    metadata = provider.preflight()
    assert metadata["structured_output_preflight"]["sampled_requests"] == 3
    requests = [json.loads(r.data) for r, _ in provider._opener.requests[1:]]
    assert all(r["max_tokens"] == 1024 for r in requests)
    assert "membership_row_id" in requests[1]["messages"][-1]["content"]
    assert json.loads(requests[2]["messages"][2]["content"])["command"] == command
    result_text = requests[2]["messages"][-1]["content"].splitlines()[1]
    assert json.loads(json.loads(result_text)["output"])["probe"] == "ready"


def test_multiturn_command_failure_is_counted_without_retry():
    provider = _provider()
    provider.config = replace(provider.config, preflight_multiturn=True)
    provider.list_models = lambda: {"object": "list"}
    action = {"model": "qwen-test", "action": {"action": "yield"}}
    calls = []
    def complete(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            return action
        raise LocalProviderError("bad command response", category="MALFORMED_RESPONSE")
    provider.complete = complete
    with pytest.raises(LocalProviderError) as caught:
        provider.preflight()
    assert len(calls) == 2
    assert caught.value.details["sampled_requests"] == 2
    assert caught.value.details["failed_requests"] == 1


@pytest.mark.parametrize("options,changed_request,expected_requests", [
    ({"preflight_samples": 2}, 2, 2),
    ({"preflight_multiturn": True}, 2, 2),
    ({"preflight_multiturn": True}, 3, 3),
    ({"backend": "vllm", "reasoning_effort": "low"}, 2, 2),
])
def test_preflight_rejects_model_changes_in_samples_and_follow_ups(
        options, changed_request, expected_requests):
    responses = []
    for index in range(1, expected_requests + 1):
        command = options.get("preflight_multiturn") and index == 2
        responses.append({
            "model": "changed-model" if index == changed_request else "resolved-model",
            "choices": [{"message": {"content": json.dumps({
                "action": "command" if command else "yield",
                "command": "false" if command else "",
                "message": "ready", "timeout_seconds": 30,
            })}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 30},
        })
    provider = _provider({"object": "list", "data": [{"id": "qwen-test"}]}, *responses)
    provider.config = replace(provider.config, **options)
    with pytest.raises(LocalProviderError) as caught:
        provider.preflight()
    assert caught.value.details["category"] == "STRUCTURED_OUTPUT_FAILURE_RATE"
    assert caught.value.details["failure_categories"] == {"MODEL_CHANGED": 1}
    assert caught.value.details["sampled_requests"] == expected_requests
    assert caught.value.details["failed_requests"] == 1
    assert caught.value.details["failure_rate"] == 1 / expected_requests
    assert len(provider._opener.requests) == 1 + expected_requests
    assert provider.server_metadata == {}


def test_multiturn_preflight_accepts_consistent_resolved_alias_without_executing_command():
    responses = []
    for action, command in (("yield", ""), ("yield", ""),
                            ("command", "false"), ("yield", "")):
        responses.append({
            "model": "resolved-model",
            "choices": [{"message": {"content": json.dumps({
                "action": action, "command": command,
                "message": "ready", "timeout_seconds": 30,
            })}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 30},
        })
    provider = _provider({"object": "list", "data": [{"id": "qwen-test"}]}, *responses)
    provider.config = replace(provider.config, preflight_samples=2, preflight_multiturn=True)
    metadata = provider.preflight()
    assert metadata["reported_model"] == "resolved-model"
    assert metadata["structured_output_preflight"]["sampled_requests"] == 4
    assert metadata["structured_output_preflight"]["failed_requests"] == 0
    # The deliberately unsuccessful command is only conversation context;
    # preflight supplies a simulated result, not evidence of command correctness.
    follow_up = json.loads(provider._opener.requests[-1][0].data)
    assert json.loads(follow_up["messages"][2]["content"])["command"] == "false"
    assert '"exit_code":0' in follow_up["messages"][-1]["content"]


def test_truncated_nonempty_json_is_reported_as_output_exhaustion():
    provider = _provider({"choices": [{"finish_reason": "length", "message": {
        "content": '{"action":"command",',
    }}]})
    with pytest.raises(LocalProviderError) as caught:
        provider.complete([{"role": "user", "content": "go"}])
    assert caught.value.details["category"] == "OUTPUT_LENGTH_EXCEEDED"


def test_vllm_reasoning_request_uses_strict_schema_without_returned_reasoning():
    action = json.dumps({
        "action": "yield", "command": "", "message": "ready", "timeout_seconds": 30,
    })
    provider = _reasoning_provider({
        "id": "req-1", "model": "gpt-oss-120b", "finish_reason": "stop",
        "choices": [{"finish_reason": "stop", "message": {
            "content": action, "reasoning": "unexpected private reasoning",
        }}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 37},
    })

    result = provider.complete([{"role": "user", "content": "go"}])

    payload = json.loads(provider._opener.requests[0][0].data)
    assert payload["reasoning_effort"] == "high"
    assert payload["include_reasoning"] is False
    assert payload["response_format"]["json_schema"]["strict"] is True
    assert result["content"] == json.dumps(json.loads(action), sort_keys=True, separators=(",", ":"))
    assert "reasoning" not in result
    assert "unexpected private reasoning" not in json.dumps(result)


def test_local_provider_preflight_and_structured_completion():
    action = json.dumps({
        "action": "yield", "command": "", "message": "ready", "timeout_seconds": 30,
    })
    provider = _provider(
        {"object": "list", "data": [{"id": "qwen-test"}]},
        {"id": "req-1", "model": "qwen-test", "choices": [{"message": {"content": action}}],
         "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}},
    )

    assert provider.preflight() == {
        "reported_model": "qwen-test", "models_object": "list",
        "structured_output_preflight": {
            "sampled_requests": 1, "failed_requests": 0, "failure_rate": 0.0,
            "failure_categories": {},
        },
    }
    request = provider._opener.requests[1][0]
    payload = json.loads(request.data)
    assert payload["response_format"]["json_schema"]["strict"] is True
    assert payload["max_tokens"] == 128
    example = json.loads(payload["messages"][-1]["content"].split("Return exactly this JSON object: ", 1)[1])
    assert example == json.loads(action)
    assert set(example) == set(payload["response_format"]["json_schema"]["schema"]["required"])
    provider._validate_action(example)
    assert provider.server_metadata["structured_output_preflight"] == {
        "sampled_requests": 1, "failed_requests": 0, "failure_rate": 0.0,
        "failure_categories": {},
    }


def test_local_provider_preflight_samples_all_requests_without_retrying_failures(monkeypatch):
    provider = _provider()
    calls = []
    action = {
        "id": "request", "model": "qwen-test",
        "action": {"action": "yield", "command": "", "message": "ready", "timeout_seconds": 30},
    }
    outcomes = [action, LocalProviderError("server error", category="SERVER_ERROR"), action,
                LocalProviderError("server error", category="SERVER_ERROR"), action]
    monkeypatch.setattr(provider, "list_models", lambda: {"object": "list"})
    def complete(*_args, **_kwargs):
        calls.append(1)
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(provider, "complete", complete)
    provider.config = LocalProviderConfig(
        base_url="http://127.0.0.1:8080/v1", model="qwen-test", preflight_samples=5,
    )

    with pytest.raises(LocalProviderError, match="2/5 requests failed") as captured:
        provider.preflight()

    assert len(calls) == 5
    assert captured.value.details == {
        "category": "STRUCTURED_OUTPUT_FAILURE_RATE", "retryable": False,
        "sampled_requests": 5, "failed_requests": 2, "failure_rate": 0.4,
        "failure_categories": {"SERVER_ERROR": 2},
    }


def test_local_provider_default_preflight_sample_count_is_one_hundred():
    assert LocalProviderConfig(
        base_url="http://127.0.0.1:8080/v1", model="qwen-test",
    ).preflight_samples == 100


def test_reasoning_provider_preflight_checks_multi_turn_structured_output():
    action = json.dumps({
        "action": "yield", "command": "", "message": "ready", "timeout_seconds": 30,
    })
    response = {
        "id": "req", "model": "gpt-oss-120b",
        "choices": [{"finish_reason": "stop", "message": {"content": action}}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 30},
    }
    provider = _reasoning_provider(
        {"object": "list", "data": [{"id": "gpt-oss-120b"}]}, response, response,
    )

    assert provider.preflight()["reported_model"] == "gpt-oss-120b"

    single = json.loads(provider._opener.requests[1][0].data)
    multi = json.loads(provider._opener.requests[2][0].data)
    assert single["max_tokens"] == multi["max_tokens"] == 8_192
    assert [message["role"] for message in multi["messages"]] == [
        "system", "user", "assistant", "user",
    ]
    assert json.loads(multi["messages"][2]["content"])["action"] == "command"
    assert "Command result:" in multi["messages"][3]["content"]


def test_reasoning_provider_preflight_fails_on_empty_multi_turn_result():
    action = json.dumps({
        "action": "yield", "command": "", "message": "ready", "timeout_seconds": 30,
    })
    provider = _reasoning_provider(
        {"object": "list", "data": [{"id": "gpt-oss-120b"}]},
        {"id": "single", "model": "gpt-oss-120b",
         "choices": [{"finish_reason": "stop", "message": {"content": action}}],
         "usage": {"prompt_tokens": 10, "completion_tokens": 20}},
        {"id": "multi", "model": "gpt-oss-120b",
         "choices": [{"finish_reason": "stop", "message": {
             "content": None, "reasoning": "private reasoning must not be exposed",
         }}],
         "usage": {"prompt_tokens": 30, "completion_tokens": 40}},
    )

    with pytest.raises(LocalProviderError, match="1/2 requests failed") as captured:
        provider.preflight()

    assert captured.value.details["category"] == "STRUCTURED_OUTPUT_FAILURE_RATE"
    assert captured.value.details["failure_categories"] == {"MALFORMED_RESPONSE": 1}
    assert "private reasoning" not in str(captured.value)


def test_local_provider_preserves_reasoning_token_usage():
    action = json.dumps({
        "action": "yield", "command": "", "message": "ready", "timeout_seconds": 30,
    })
    provider = _provider({
        "id": "req-1", "model": "qwen-test",
        "choices": [{"message": {"content": action}}],
        "usage": {
            "prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18,
            "completion_tokens_details": {"reasoning_tokens": 3},
        },
    })

    result = provider.complete([{"role": "user", "content": "go"}])

    assert result["usage"]["reasoning_output_tokens"] == 3
    assert result["usage"]["reasoning_output_tokens_source"] == "reported"


@pytest.mark.parametrize("details", [None, {}])
def test_local_provider_marks_missing_reasoning_usage_as_unreported(details):
    action = json.dumps({
        "action": "yield", "command": "", "message": "ready", "timeout_seconds": 30,
    })
    usage = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
    if details is not None:
        usage["completion_tokens_details"] = details
    provider = _provider({
        "id": "req-1", "model": "qwen-test",
        "choices": [{"message": {"content": action}}],
        "usage": usage,
    })

    result = provider.complete([{"role": "user", "content": "go"}])

    assert result["usage"]["reasoning_output_tokens"] == 0
    assert result["usage"]["reasoning_output_tokens_source"] == "unreported"


def test_local_provider_marks_reasoning_enabled_reported_zero_as_untrusted():
    action = json.dumps({
        "action": "yield", "command": "", "message": "ready", "timeout_seconds": 30,
    })
    provider = _reasoning_provider({
        "id": "req-1", "model": "gpt-oss-120b",
        "choices": [{"message": {"content": action}}],
        "usage": {
            "prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18,
            "completion_tokens_details": {"reasoning_tokens": 0},
        },
    })

    result = provider.complete([{"role": "user", "content": "go"}])

    assert result["usage"]["reasoning_output_tokens"] == 0
    assert result["usage"]["reasoning_output_tokens_source"] == "reported_zero"


def test_local_provider_rejects_invalid_reported_reasoning_usage():
    action = json.dumps({
        "action": "yield", "command": "", "message": "ready", "timeout_seconds": 30,
    })
    provider = _provider({
        "id": "req-1", "model": "qwen-test",
        "choices": [{"message": {"content": action}}],
        "usage": {
            "prompt_tokens": 11, "completion_tokens": 7,
            "completion_tokens_details": {"reasoning_tokens": "unknown"},
        },
    })

    with pytest.raises(LocalProviderError, match="invalid usage"):
        provider.complete([{"role": "user", "content": "go"}])


def test_local_provider_canonicalizes_action_content():
    provider = _provider({
        "model": "qwen-test",
        "choices": [{"message": {"content": "  {\n"
            '"timeout_seconds":30,"message":"ok","command":"","action":"yield"}\n'}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4},
    })

    result = provider.complete([{"role": "user", "content": "go"}])

    assert result["content"] == (
        '{"action":"yield","command":"","message":"ok","timeout_seconds":30}'
    )


def test_local_provider_rejects_malformed_action():
    provider = _provider({
        "choices": [{"message": {"content": '{"action":"command"}'}}],
    })
    with pytest.raises(LocalProviderError, match="invalid fields") as captured:
        provider.complete([{"role": "user", "content": "go"}])
    assert captured.value.details["category"] == "INVALID_ACTION"


def test_local_provider_rejects_missing_usage():
    action = json.dumps({
        "action": "yield", "command": "", "message": "ready", "timeout_seconds": 30,
    })
    provider = _provider({
        "model": "qwen-test", "choices": [{"message": {"content": action}}],
    })
    with pytest.raises(LocalProviderError, match="usage") as captured:
        provider.complete([{"role": "user", "content": "go"}])
    assert captured.value.details["category"] == "MALFORMED_RESPONSE"


@pytest.mark.parametrize("content", [None, "", "   "])
def test_local_provider_rejects_missing_or_empty_final_content(content):
    provider = _provider({
        "model": "qwen-test",
        "choices": [{"finish_reason": "stop", "message": {"content": content}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4},
    })

    with pytest.raises(LocalProviderError, match="no final text content") as captured:
        provider.complete([{"role": "user", "content": "go"}])

    assert captured.value.details["category"] == "MALFORMED_RESPONSE"


def test_local_provider_classifies_output_budget_exhaustion_without_reasoning_leak():
    provider = _reasoning_provider({
        "model": "gpt-oss-120b",
        "choices": [{"finish_reason": "length", "message": {
            "content": None, "reasoning": "private reasoning",
        }}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 8_192},
    })

    with pytest.raises(LocalProviderError, match="exhausted its output budget") as captured:
        provider.complete([{"role": "user", "content": "go"}])

    assert captured.value.details == {
        "category": "OUTPUT_LENGTH_EXCEEDED", "retryable": False,
        "telemetry": {
            "provider": "local", "model": "gpt-oss-120b", "configured_model": "gpt-oss-120b",
            "request_id": None, "finish_reason": "length", "input_tokens": 10,
            "output_tokens": 8_192, "reasoning_tokens": None, "total_tokens": None,
            "cache_read_input_tokens": None, "cache_creation_input_tokens": None,
            "max_output_tokens": 8_192, "final_text_length": None,
        },
    }
    assert "private reasoning" not in str(captured.value)
    assert "private reasoning" not in json.dumps(captured.value.details)


def test_local_provider_bounds_model_metadata_and_action_message():
    action = json.dumps({
        "action": "yield", "command": "", "message": "x" * 4097,
        "timeout_seconds": 30,
    })
    provider = _provider({
        "id": "r" * 257, "model": "qwen-test",
        "choices": [{"message": {"content": action}}],
    })
    with pytest.raises(LocalProviderError, match="message exceeds"):
        provider.complete([{"role": "user", "content": "go"}])


def test_local_provider_rejects_control_characters_in_reported_model():
    action = json.dumps({
        "action": "yield", "command": "", "message": "ready", "timeout_seconds": 30,
    })
    provider = _provider({
        "model": "qwen-test\nforged-log-entry",
        "choices": [{"message": {"content": action}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4},
    })

    with pytest.raises(LocalProviderError, match="model metadata"):
        provider.complete([{"role": "user", "content": "go"}])


def test_local_provider_classifies_unreachable_endpoint_without_leaking_url():
    provider = _provider(urllib.error.URLError(ConnectionRefusedError("secret host detail")))
    with pytest.raises(LocalProviderError, match="request failed") as captured:
        provider.list_models()
    assert captured.value.details == {"category": "UNAVAILABLE", "retryable": True}
    assert "secret" not in str(captured.value)


def test_local_provider_classifies_timeout():
    provider = _provider(socket.timeout("private timeout detail"))
    with pytest.raises(LocalProviderError) as captured:
        provider.list_models()
    assert captured.value.details == {"category": "TIMEOUT", "retryable": True}


def test_local_provider_classifies_context_limit_response():
    error = urllib.error.HTTPError(
        "http://127.0.0.1:8080/v1/chat/completions", 413, "too large", {},
        io.BytesIO(b'{"error":"context window token limit exceeded"}'),
    )
    provider = _provider(error)
    with pytest.raises(LocalProviderError) as captured:
        provider.complete([{"role": "user", "content": "go"}])
    assert captured.value.details == {
        "category": "CONTEXT_LENGTH_EXCEEDED", "retryable": False,
    }


def test_local_provider_classifies_authentication_failure():
    error = urllib.error.HTTPError(
        "http://127.0.0.1:8080/v1/models", 401, "unauthorized", {},
        io.BytesIO(b'{"error":"invalid key"}'),
    )
    provider = _provider(error)
    with pytest.raises(LocalProviderError) as captured:
        provider.list_models()
    assert captured.value.details == {
        "category": "AUTHENTICATION_FAILED", "retryable": False,
    }


def test_local_provider_preflight_reports_unsupported_json_schema():
    error = urllib.error.HTTPError(
        "http://127.0.0.1:8080/v1/chat/completions", 400, "unsupported", {},
        io.BytesIO(b'{"error":"response_format json_schema is unsupported"}'),
    )
    provider = _provider(
        {"object": "list", "data": [{"id": "qwen-test"}]}, error,
    )

    with pytest.raises(LocalProviderError) as captured:
        provider.preflight()

    assert captured.value.details == {
        "category": "STRUCTURED_OUTPUT_FAILURE_RATE", "retryable": False,
        "sampled_requests": 1, "failed_requests": 1, "failure_rate": 1.0,
        "failure_categories": {"STRUCTURED_OUTPUT_UNSUPPORTED": 1},
    }


@pytest.mark.parametrize("status,body", [
    (400, b'{"error":"include_reasoning is not a recognized field"}'),
    (500, b'{"error":"Unexpected reasoning effort high for this chat template"}'),
])
def test_local_provider_classifies_unsupported_vllm_reasoning_parameters(status, body):
    error = urllib.error.HTTPError(
        "http://127.0.0.1:8080/v1/chat/completions", status, "unsupported", {},
        io.BytesIO(body),
    )
    provider = _reasoning_provider(error)

    with pytest.raises(LocalProviderError) as captured:
        provider.complete([{"role": "user", "content": "go"}])

    assert captured.value.details == {
        "category": "REASONING_UNSUPPORTED", "retryable": False,
    }


def test_local_cli_selection_and_context_default():
    args = build_parser().parse_args([
        "isolated-run", "--run", "local-r0", "--workspace-root", "/tmp/work",
        "--state-root", "/tmp/state", "--crem-db", "/tmp/v2.db",
        "--agent", "local", "--model", "qwen-test",
        "--local-base-url", "http://127.0.0.1:8080/v1",
    ])
    assert args.agent == "local"
    assert _rollover_context_tokens(args) == 0


def test_local_autonomous_config_accepts_only_vllm_reasoning_effort(tmp_path):
    prefix = tmp_path / "analysis"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "bin" / "python").touch()
    config = AutonomousConfig(
        run_id="gpt-oss-r0", agent="local", model="gpt-oss-120b", effort="high",
        analysis_prefix=prefix, local_base_url="http://127.0.0.1:8080/v1",
        local_backend="vllm",
    )

    config.validate()

    with pytest.raises(ConfigurationError, match="effort for local"):
        replace(config, effort="xhigh").validate()


def test_local_programmatic_config_uses_local_context_default():
    for provider in ("local", "codex", "claude"):
        config = AutonomousConfig(run_id="r0", agent=provider)
        assert config.rollover_context_tokens == 0
        assert config.rollover_provider_requests == 0
        assert RunConfig(output_db=Path("run.sqlite"), crem_db=Path("v2.db"),
                         agent_provider=provider).session_rollover_every == 0


def test_local_rollover_threshold_reserves_output_context(tmp_path):
    args = build_parser().parse_args([
        "run", "--run", "local-r0", "--agent", "local", "--model", "qwen-test",
        "--analysis-prefix", str(tmp_path),
        "--local-base-url", "http://127.0.0.1:8080/v1",
        "--local-max-context-tokens", "32768", "--local-max-output-tokens", "8192",
        "--rollover-context-size", "30000",
    ])
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "python").touch()
    config = AutonomousConfig(
        run_id=args.run_id, agent=args.agent, model=args.model,
        analysis_prefix=args.analysis_prefix,
        rollover_context_tokens=args.rollover_context_tokens,
        local_base_url=args.local_base_url,
        local_max_context_tokens=args.local_max_context_tokens,
        local_max_output_tokens=args.local_max_output_tokens,
    )
    with pytest.raises(ConfigurationError, match="leave room"):
        config.validate()

    safe = replace(config, rollover_context_tokens=20_480)
    safe.validate()

    with pytest.raises(ConfigurationError, match="checkpoint growth"):
        replace(safe, rollover_context_tokens=24_576).validate()


def test_context_projection_uses_tokens_for_archived_run_five_case():
    projected = _projected_context_tokens(299, 108, 20_655, 2_048)

    assert projected == 11_705
    assert projected < 20_480


def test_context_projection_discards_action_when_checkpoint_has_no_result_room():
    available = _available_local_result_bytes(24_576, 24_000, 4_108)

    assert available < 256


def test_checkpoint_reserve_covers_archived_run_twelve_projection():
    available = _available_local_result_bytes(24_576, 18_877, 262)
    projected_checkpoint = _projected_context_tokens(
        18_877, 262, available, 802, 64 * 4, bytes_per_token=1,
    )

    assert available == 3_389
    assert projected_checkpoint <= 24_576


def test_context_capacity_guard_uses_strict_one_byte_per_token_bound():
    available = _available_local_result_bytes(1_000, 100, 400)

    assert available == 0


def test_hard_request_projection_charges_only_growth_after_measured_prompt():
    messages = [
        {"role": "system", "content": "s" * 20_000},
        {"role": "user", "content": "contract"},
        {"role": "assistant", "content": "a" * 100},
        {"role": "user", "content": "result"},
    ]

    projected = _projected_local_request_tokens(messages, 10_000)

    assert projected == 10_000 + 100 + len("result") + 64 * 3

    without_replayed_action = _projected_local_request_tokens([
        {"role": "system", "content": "s" * 20_000},
        {"role": "user", "content": "contract"},
        {"role": "user", "content": "checkpoint"},
    ], 10_000)
    assert without_replayed_action == 10_000 + len("checkpoint") + 64 * 2


def test_local_runner_refuses_request_beyond_hard_context_capacity(tmp_path, capsys):
    archived = []

    class Provider:
        calls = 0

        def complete(self, _messages):
            self.calls += 1
            raise AssertionError("oversized request reached provider")

    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.local_provider = Provider()
    runner.config = SimpleNamespace(
        rollover_provider_requests=20, rollover_context_tokens=20_480,
        local_max_context_tokens=32_768, local_max_output_tokens=8_192,
    )
    runner.workspace = tmp_path
    runner.state_path = tmp_path / "orchestrator.json"
    runner.event_log = tmp_path / "local-events.jsonl"
    runner.environment = {"PATH": "/usr/bin:/bin"}
    runner._archive_provider_event = lambda *_args, **_kwargs: archived.append(True)
    state = {
        "observed_context_tokens": 24_500,
        "local_messages": [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "prior"},
            {"role": "assistant", "content": "x" * 100},
        ],
    }

    with pytest.raises(StateError, match="hard input capacity"):
        runner._run_local_turn(state, "checkpoint", lambda *_args: None)

    assert runner.local_provider.calls == 0
    assert archived == []
    assert state["local_messages"][-1]["content"] == "x" * 100
    assert state["last_rollover_projection"]["reason"] == "hard-context-capacity"
    assert "reason=hard-context-capacity" in capsys.readouterr().out


def test_local_usage_deduplicates_request_ids_and_detects_conflicts():
    base = {
        "provider_session_id": "local-session",
        "event": {"type": "local.request.completed", "request_id": "req-1",
                  "usage": {"prompt_tokens": 10, "completion_tokens": 4,
                            "reasoning_output_tokens": 3}},
    }
    summary = summarize_provider_events([base, base], "local")
    assert summary["records"] == 1
    assert summary["input_tokens"] == 10
    assert summary["output_tokens"] == 4
    assert summary["reasoning_output_tokens"] == 3
    assert summary["reasoning_output_tokens_source"] == "unreported"
    conflicting = json.loads(json.dumps(base))
    conflicting["event"]["usage"]["completion_tokens"] = 5
    assert summarize_provider_events([base, conflicting], "local")["status"] == "INCONSISTENT"
    failed = {
        "provider_session_id": "local-session",
        "provider_event_key": "invocation:2:failure",
        "event": {"type": "local.request.failed"},
    }
    incomplete = summarize_provider_events([base, failed], "local")
    assert incomplete["status"] == "INCOMPLETE"
    assert incomplete["missing_terminal_turns"] == 1


def test_local_usage_preserves_and_aggregates_reasoning_source():
    def event(request_id, source):
        return {
            "provider_session_id": "local-session",
            "event": {
                "type": "local.request.completed", "request_id": request_id,
                "usage": {
                    "prompt_tokens": 10, "completion_tokens": 4,
                    "reasoning_output_tokens": 0,
                    "reasoning_output_tokens_source": source,
                },
            },
        }

    reported_zero = summarize_provider_events(
        [event("req-1", "reported_zero")], "local"
    )
    assert reported_zero["reasoning_output_tokens_source"] == "reported_zero"
    mixed = summarize_provider_events([
        event("req-1", "reported_zero"), event("req-2", "unreported"),
    ], "local")
    assert mixed["reasoning_output_tokens_source"] == "mixed"


def test_local_provider_session_and_metadata_are_authoritative(run_db):
    with connect(run_db) as connection:
        connection.execute(
            "UPDATE run_metadata SET agent_provider='local',agent_model='qwen-test'"
        )
    service = AgentService(run_db)
    result = service.register_provider_session(
        "local-session-0001", "local", "qwen-test",
        provider_metadata={"backend": "llama.cpp", "context": 32768},
    )
    assert result["provider_metadata"]["backend"] == "llama.cpp"
    with connect(run_db, readonly=True) as connection:
        stored = connection.execute(
            "SELECT provider_metadata_json FROM agent_provider_sessions"
        ).fetchone()[0]
    assert json.loads(stored)["context"] == 32768


def test_active_local_session_replay_is_runner_bounded(run_db):
    with connect(run_db) as connection:
        connection.execute(
            "UPDATE run_metadata SET agent_provider='local',agent_model='qwen-test'"
        )
    service = AgentService(run_db)
    session_id = "local-session-0001"
    service.register_provider_session(session_id, "local", "qwen-test")
    for sequence, event in enumerate((
        {"type": "local.prompt", "content": "contract"},
        {"type": "local.request.completed", "request_id": "r1", "content": "{}",
         "usage": {"prompt_tokens": 1, "completion_tokens": 1}},
        {"type": "local.command.completed", "request_id": "r1",
         "result": {"exit_code": 0, "output": "ok", "timed_out": False}},
    ), start=1):
        service.archive_provider_event(
            session_id, event, utcnow(), f"event-key-{sequence}", "invocation-1", sequence,
        )
    replay = service.get_local_session_replay(session_id)
    assert [event["type"] for event in replay["events"]] == [
        "local.prompt", "local.request.completed", "local.command.completed",
    ]
    with connect(run_db) as connection:
        connection.execute(
            "UPDATE agent_provider_sessions SET status='RETIRED',retired_at=? WHERE session_id=?",
            (utcnow(), session_id),
        )
    with pytest.raises(Exception, match="active local"):
        service.get_local_session_replay(session_id)


def test_local_runner_registers_before_request_and_executes_bounded_commands(tmp_path):
    registered = []
    archived = []

    class Provider:
        calls = 0

        def complete(self, messages):
            assert registered
            self.calls += 1
            if self.calls == 1:
                action = {"action": "command", "command": "printf ok",
                          "message": "", "timeout_seconds": 10}
            else:
                action = {"action": "yield", "command": "",
                          "message": "done", "timeout_seconds": 10}
            return {
                "id": f"request-{self.calls}", "model": "qwen-test",
                "action": action, "content": json.dumps(action),
                "usage": {"prompt_tokens": self.calls * 10, "completion_tokens": 3,
                          "total_tokens": self.calls * 10 + 3},
            }

    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.local_provider = Provider()
    runner.config = SimpleNamespace(rollover_provider_requests=20, rollover_context_tokens=24_576)
    runner.workspace = tmp_path
    runner.state_path = tmp_path / "orchestrator.json"
    runner.event_log = tmp_path / "local-events.jsonl"
    runner.environment = {"PATH": "/usr/bin:/bin"}
    runner._archive_provider_event = lambda session_id, event, *_args, **_kwargs: archived.append(
        (session_id, event)
    )
    state = {}

    status, session_id, telemetry = runner._run_local_turn(
        state, "contract", lambda value, _token: registered.append(value),
        session_token="s" * 43,
    )

    assert status == 0 and session_id == registered[0]
    assert telemetry == {"observed_context_tokens": 20, "provider_requests": 2}
    assert [event["type"] for _session, event in archived] == [
        "local.prompt", "local.request.completed", "local.command.completed",
        "local.request.completed",
    ]
    assert state["local_messages"][-1]["role"] == "assistant"


def test_local_runner_zero_request_cap_waits_for_model_yield(tmp_path):
    class Provider:
        calls = 0

        def complete(self, _messages):
            self.calls += 1
            action = (
                {"action": "command", "command": f"printf {self.calls}", "message": "",
                 "timeout_seconds": 10}
                if self.calls <= 20 else
                {"action": "yield", "command": "", "message": "done",
                 "timeout_seconds": 10}
            )
            return {
                "id": f"request-{self.calls}", "model": "qwen-test",
                "action": action, "content": json.dumps(action),
                "usage": {"prompt_tokens": self.calls, "completion_tokens": 1,
                          "total_tokens": self.calls + 1},
            }

    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.local_provider = Provider()
    runner.config = SimpleNamespace(
        rollover_provider_requests=0, rollover_context_tokens=0,
    )
    runner.workspace = tmp_path
    runner.state_path = tmp_path / "orchestrator.json"
    runner.event_log = tmp_path / "local-events.jsonl"
    runner.environment = {"PATH": "/usr/bin:/bin"}
    runner._archive_provider_event = lambda *_args, **_kwargs: None

    _status, _session_id, telemetry = runner._run_local_turn(
        {}, "contract", lambda *_args: None,
    )

    assert telemetry["provider_requests"] == 21


def test_local_runner_bounds_identical_command_result_loop(tmp_path):
    class Provider:
        calls = 0

        def complete(self, _messages):
            self.calls += 1
            action = {"action": "command", "command": "printf unchanged",
                      "message": "", "timeout_seconds": 10}
            return {
                "id": f"request-{self.calls}", "model": "qwen-test",
                "action": action, "content": json.dumps(action),
                "usage": {"prompt_tokens": self.calls * 10, "completion_tokens": 2,
                          "total_tokens": self.calls * 10 + 2},
            }

    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.local_provider = Provider()
    runner.config = SimpleNamespace(
        rollover_provider_requests=20, rollover_context_tokens=24_576,
    )
    runner.workspace = tmp_path
    runner.state_path = tmp_path / "orchestrator.json"
    runner.event_log = tmp_path / "local-events.jsonl"
    runner.environment = {"PATH": "/usr/bin:/bin"}
    runner._run_local_command = lambda *_args: {
        "exit_code": 0, "timed_out": False, "output": "unchanged",
    }
    runner._archive_provider_event = lambda *_args, **_kwargs: None

    _status, _session_id, telemetry = runner._run_local_turn(
        {}, "contract", lambda *_args: None,
    )

    assert telemetry == {"observed_context_tokens": 30, "provider_requests": 3}
    assert runner.local_provider.calls == 3
    persisted = json.loads(runner.state_path.read_text())
    assert persisted["local_messages"][-1]["content"].startswith("Safety guard:")


def test_local_runner_rolls_over_before_appended_result_can_overflow_context(tmp_path, capsys):
    archived = []

    class Provider:
        calls = 0

        def complete(self, _messages):
            self.calls += 1
            action = {
                "action": "command", "command": "produce-large-output",
                "message": "", "timeout_seconds": 10,
            }
            return {
                "id": "request-1", "model": "gpt-oss-120b",
                "action": action, "content": json.dumps(action),
                "usage": {"prompt_tokens": 20_000, "completion_tokens": 100,
                          "total_tokens": 20_100},
            }

    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.local_provider = Provider()
    runner.config = SimpleNamespace(
        rollover_provider_requests=20, rollover_context_tokens=20_480,
        local_max_context_tokens=32_768, local_max_output_tokens=8_192,
    )
    runner.workspace = tmp_path
    runner.state_path = tmp_path / "orchestrator.json"
    runner.event_log = tmp_path / "local-events.jsonl"
    runner.environment = {"PATH": "/usr/bin:/bin"}
    runner._run_local_command = lambda *_args: {
        "exit_code": 0, "timed_out": False, "output": "x" * 12_000,
    }
    runner._archive_provider_event = lambda _session, event, *_args, **_kwargs: archived.append(
        event
    )
    state = {}

    _status, _session_id, telemetry = runner._run_local_turn(
        state, "resume", lambda *_args: None,
    )

    assert runner.local_provider.calls == 1
    assert telemetry == {"observed_context_tokens": 20_000, "provider_requests": 1}
    assert state["context_rollover_required"] is True
    projection = state["last_rollover_projection"]
    assert projection["observed_context_tokens"] == 20_000
    assert projection["projected_context_tokens"] >= 20_480
    assert projection["threshold_tokens"] == 20_480
    assert projection["reason"] == "command-result-projection"
    output = capsys.readouterr().out
    assert "observed_context_tokens=20000" in output
    assert "threshold_tokens=20480" in output
    assert runner._context_rollover_due(state) is True
    command_event = next(event for event in archived
                         if event["type"] == "local.command.completed")
    assert len(command_event["result"]["output"]) == 12_000
    assert len(command_event["model_result"]["output"]) < 12_000
    assert "output truncated for model context" in command_event["model_result"]["output"]


def test_local_runner_does_not_execute_action_that_would_prevent_checkpoint(tmp_path, capsys):
    archived = []
    executed = []
    action = {
        "action": "command", "command": "x" * 4_000,
        "message": "", "timeout_seconds": 10,
    }

    class Provider:
        def complete(self, _messages):
            return {
                "id": "request-1", "model": "gpt-oss-120b",
                "action": action, "content": json.dumps(action),
                "usage": {"prompt_tokens": 24_000, "completion_tokens": 1_100,
                          "total_tokens": 25_100},
            }

    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.local_provider = Provider()
    runner.config = SimpleNamespace(
        rollover_provider_requests=20, rollover_context_tokens=20_480,
        local_max_context_tokens=32_768, local_max_output_tokens=8_192,
    )
    runner.workspace = tmp_path
    runner.state_path = tmp_path / "orchestrator.json"
    runner.event_log = tmp_path / "local-events.jsonl"
    runner.environment = {"PATH": "/usr/bin:/bin"}
    runner._run_local_command = lambda *_args: executed.append(True)
    runner._archive_provider_event = lambda _session, event, *_args, **_kwargs: archived.append(
        event
    )
    state = {}

    runner._run_local_turn(state, "resume", lambda *_args: None)

    assert executed == []
    response = next(event for event in archived
                    if event["type"] == "local.request.completed")
    assert response["replay"] is False
    assert state["context_rollover_required"] is True
    assert state["last_rollover_projection"]["reason"] == "checkpoint-input-capacity"
    assert "reason=checkpoint-input-capacity" in capsys.readouterr().out
    assert all(message.get("content") != json.dumps(action)
               for message in state["local_messages"])


def test_local_runner_archives_structured_provider_failure(tmp_path):
    archived = []

    class Provider:
        def complete(self, _messages):
            raise LocalProviderError(
                "local inference server request failed", category="TIMEOUT"
            )

    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.local_provider = Provider()
    runner.config = SimpleNamespace(
        rollover_provider_requests=20, rollover_context_tokens=24_576,
    )
    runner.workspace = tmp_path
    runner.state_path = tmp_path / "orchestrator.json"
    runner.event_log = tmp_path / "local-events.jsonl"
    runner.environment = {"PATH": "/usr/bin:/bin"}
    runner._archive_provider_event = lambda session_id, event, *_args, **_kwargs: archived.append(
        (session_id, event)
    )

    with pytest.raises(LocalProviderError):
        runner._run_local_turn({}, "contract", lambda *_args: None)

    assert archived[-1][1] == {
        "type": "local.request.failed", "error": "LocalProviderError",
        "message": "local inference server request failed",
        "details": {"category": "TIMEOUT", "retryable": True},
    }


def test_local_runner_redacts_session_capability_from_command_result(tmp_path):
    archived = []
    observed_messages = []
    secret = "active-session-capability-value"

    class Provider:
        calls = 0

        def complete(self, messages):
            observed_messages.append(json.loads(json.dumps(messages)))
            self.calls += 1
            action = (
                {"action": "command", "command": "ignored", "message": "",
                 "timeout_seconds": 10}
                if self.calls == 1 else
                {"action": "yield", "command": "", "message": "done",
                 "timeout_seconds": 10}
            )
            return {
                "id": f"request-{self.calls}", "model": "qwen-test",
                "action": action, "content": json.dumps(action),
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            }

    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.local_provider = Provider()
    runner.config = SimpleNamespace(
        rollover_provider_requests=20, rollover_context_tokens=24_576,
    )
    runner.workspace = tmp_path
    runner.state_path = tmp_path / "orchestrator.json"
    runner.event_log = tmp_path / "local-events.jsonl"
    runner.environment = {"PATH": "/usr/bin:/bin"}
    runner._run_local_command = lambda *_args: {
        "exit_code": 0, "timed_out": False,
        "output": f"CREM_AGENT_SESSION_TOKEN={secret}",
    }
    runner._archive_provider_event = lambda session_id, event, *_args, **_kwargs: archived.append(
        (session_id, event)
    )

    runner._run_local_turn({}, "contract", lambda *_args: None, session_token=secret)

    persisted = runner.state_path.read_text(encoding="utf-8")
    event_log = runner.event_log.read_text(encoding="utf-8")
    assert secret not in persisted
    assert secret not in event_log
    assert secret not in json.dumps(archived)
    assert secret not in json.dumps(observed_messages)
    assert "CREM_AGENT_SESSION_TOKEN=REDACTED" in persisted


def test_local_runner_reconstructs_active_messages_from_authoritative_replay():
    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.config = SimpleNamespace(agent="local")
    runner._tool_call = lambda *_args: {"events": [
        {"type": "local.prompt", "content": "contract"},
        {"type": "local.request.completed", "content": "{\"action\":\"command\"}",
         "usage": {"prompt_tokens": 12_345}},
        {"type": "local.command.completed",
         "result": {"exit_code": 0, "timed_out": False, "output": "full"},
         "model_result": {"exit_code": 0, "timed_out": False, "output": "bounded"}},
        {"type": "local.request.completed", "content": "discarded", "replay": False,
         "usage": {"prompt_tokens": 13_000}},
    ]}
    state = {"session_id": "local-session-0001"}

    assert runner._restore_local_messages(state) is True
    assert [message["role"] for message in state["local_messages"]] == [
        "system", "user", "assistant", "user",
    ]
    assert state["local_messages"][-1]["content"].endswith('"output":"bounded","timed_out":false}')
    assert state["provider_requests_since_rollover"] == 2
    assert state["observed_context_tokens"] == 13_000
    assert state["context_rollover_required"] is True


@pytest.mark.skipif(
    not (os.environ.get("LOCAL_LLM_BASE_URL") and os.environ.get("LOCAL_LLM_MODEL")),
    reason="set LOCAL_LLM_BASE_URL and LOCAL_LLM_MODEL for local-server integration",
)
def test_configured_local_server_integration():
    provider = LocalHTTPProvider(LocalProviderConfig(
        base_url=os.environ["LOCAL_LLM_BASE_URL"],
        model=os.environ["LOCAL_LLM_MODEL"],
        timeout_seconds=60,
    ))
    metadata = provider.preflight()
    assert metadata["reported_model"]


@pytest.mark.parametrize("override, expected", [(None, 10_800.0), (60.0, 60.0)])
def test_http_timeout_defaults_to_three_hours_and_respects_override(override, expected):
    provider = _provider({"data": [{"id": "qwen-test"}]})
    if override is not None:
        provider.config = replace(provider.config, timeout_seconds=override)
    provider.list_models()
    assert provider.config.timeout_seconds == expected
    assert provider._opener.requests[0][1] == expected
    assert AutonomousConfig(run_id="timeout-test").local_timeout_seconds == 10_800.0
