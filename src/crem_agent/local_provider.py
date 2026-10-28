from __future__ import annotations

import json
import math
import os
import socket
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlsplit

from .errors import ConfigurationError, LocalProviderError


LOCAL_API_KEY_ENV = "CREM_AGENT_LOCAL_API_KEY"
LOCAL_PREFLIGHT_METADATA_ENV = "CREM_AGENT_LOCAL_PREFLIGHT_METADATA"
MAX_PROVIDER_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_COMMAND_BYTES = 64 * 1024
MAX_ACTION_MESSAGE_BYTES = 4 * 1024
DEFAULT_PREFLIGHT_SAMPLES = 100

_ACTION_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["action", "command", "message", "timeout_seconds"],
    "properties": {
        "action": {"type": "string", "enum": ["command", "yield"]},
        "command": {"type": "string"},
        "message": {"type": "string"},
        "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 360},
    },
}

LOCAL_SYSTEM_PROMPT = """You are the autonomous molecular-search agent described by AGENT_CONTRACT.md.
Respond with exactly one JSON object matching the supplied schema. To inspect files, run
analysis, or call the typed crem-agent CLI, choose action=command and put one non-interactive
Bash command in command. Use the writable workspace for scripts and nontrivial JSON payloads.
After receiving command output, choose the next command or action=yield. For yield, leave
command empty and briefly state progress in message. Never place private reasoning in message.
"""


def validate_local_base_url(value: str, *, allow_remote: bool = False) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError("local_base_url is required for the local provider")
    parsed = urlsplit(value.strip())
    try:
        parsed.port
    except ValueError as exc:
        raise ConfigurationError("local_base_url contains an invalid port") from exc
    if not isinstance(allow_remote, bool):
        raise ConfigurationError("local_allow_remote must be a boolean")
    loopback = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1"}
    remote = allow_remote and parsed.scheme == "https" and bool(parsed.hostname)
    if (not (loopback or remote)
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment
            or any(ord(character) <= 32 for character in value.strip())):
        raise ConfigurationError(
            "local_base_url must be an HTTP loopback URL, or an explicitly enabled HTTPS URL, "
            "without credentials, query, fragment, or internal whitespace"
        )
    path = parsed.path.rstrip("/")
    if not path.endswith("/v1"):
        raise ConfigurationError("local_base_url must end with /v1")
    return parsed._replace(path=path, query="", fragment="").geturl()


@dataclass(frozen=True)
class LocalProviderConfig:
    base_url: str
    model: str
    timeout_seconds: float = 10_800.0
    max_context_tokens: int = 32_768
    max_output_tokens: int = 4_096
    temperature: float = 0.2
    top_p: float = 0.9
    seed: int = 0
    backend: str = "openai-compatible"
    reasoning_effort: str | None = None
    model_sha256: str | None = None
    backend_version: str | None = None
    preflight_samples: int = DEFAULT_PREFLIGHT_SAMPLES
    allow_remote: bool = False
    reasoning_api: str | None = None
    thinking: bool | None = None
    preflight_max_output_tokens: int | None = None
    preflight_multiturn: bool = False
    tool_mode: str = "structured-command"

    def validate(self) -> None:
        validate_local_base_url(self.base_url, allow_remote=self.allow_remote)
        if (not isinstance(self.model, str) or not self.model.strip() or len(self.model) > 256
                or any(ord(character) < 32 for character in self.model)):
            raise ConfigurationError("local model must contain 1 to 256 characters")
        if (isinstance(self.timeout_seconds, bool)
                or not isinstance(self.timeout_seconds, (int, float))
                or not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0):
            raise ConfigurationError("local timeout must be a positive finite number")
        for name, value in (
            ("local_max_context_tokens", self.max_context_tokens),
            ("local_max_output_tokens", self.max_output_tokens),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ConfigurationError(f"{name} must be a positive integer")
        if self.max_output_tokens >= self.max_context_tokens:
            raise ConfigurationError("local_max_output_tokens must be smaller than the context limit")
        for name, value, lower, upper in (
            ("local_temperature", self.temperature, 0.0, 2.0),
            ("local_top_p", self.top_p, 0.0, 1.0),
        ):
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or not lower <= value <= upper):
                raise ConfigurationError(f"{name} must be between {lower} and {upper}")
        if not isinstance(self.seed, int) or isinstance(self.seed, bool):
            raise ConfigurationError("local seed must be an integer")
        if (not isinstance(self.backend, str) or not self.backend.strip()
                or len(self.backend) > 128
                or any(ord(character) < 32 for character in self.backend)):
            raise ConfigurationError("local backend must contain 1 to 128 printable characters")
        if self.reasoning_effort not in (None, "low", "medium", "high"):
            raise ConfigurationError("local reasoning effort must be low, medium, high, or omitted")
        if self.thinking is not None:
            if not isinstance(self.thinking, bool) or self.backend != "metacentrum":
                raise ConfigurationError("local thinking requires a boolean and backend=metacentrum")
            if self.reasoning_effort is not None or self.reasoning_api is not None:
                raise ConfigurationError("local thinking cannot be combined with reasoning effort/API")
        if self.reasoning_api not in (None, "openai"):
            raise ConfigurationError("local reasoning API must be openai or omitted")
        if self.reasoning_api is not None and self.reasoning_effort is None:
            raise ConfigurationError("local reasoning API requires an explicit reasoning effort")
        if (self.reasoning_effort is not None and self.backend != "vllm"
                and self.reasoning_api is None):
            raise ConfigurationError("local reasoning effort currently requires backend=vllm")
        if self.model_sha256 is not None and (
                len(self.model_sha256) != 64
                or any(character not in "0123456789abcdefABCDEF" for character in self.model_sha256)
        ):
            raise ConfigurationError("local model SHA-256 must contain exactly 64 hexadecimal characters")
        if self.backend_version is not None and (
                not isinstance(self.backend_version, str) or not self.backend_version.strip()
                or len(self.backend_version) > 256
                or any(ord(character) < 32 for character in self.backend_version)
        ):
            raise ConfigurationError("local backend version must contain 1 to 256 characters")
        if (isinstance(self.preflight_samples, bool)
                or not isinstance(self.preflight_samples, int)
                or not 1 <= self.preflight_samples <= 1_000):
            raise ConfigurationError("local preflight samples must be an integer from 1 to 1000")
        if self.preflight_max_output_tokens is not None and (
                isinstance(self.preflight_max_output_tokens, bool)
                or not isinstance(self.preflight_max_output_tokens, int)
                or not 1 <= self.preflight_max_output_tokens <= self.max_output_tokens):
            raise ConfigurationError("local preflight output allowance must be within the configured output limit")
        if not isinstance(self.preflight_multiturn, bool):
            raise ConfigurationError("local preflight_multiturn must be a boolean")
        if self.tool_mode not in {"structured-command", "structured-tool"}:
            raise ConfigurationError("local tool mode must be structured-command or structured-tool")

    def provenance(self) -> dict:
        provenance = {
            "backend": self.backend,
            "base_url": validate_local_base_url(self.base_url, allow_remote=self.allow_remote),
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "model_sha256": self.model_sha256.lower() if self.model_sha256 else None,
            "backend_version": self.backend_version,
            "max_context_tokens": self.max_context_tokens,
            "max_output_tokens": self.max_output_tokens,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "seed": self.seed,
            "tool_mode": self.tool_mode,
            "preflight_samples": self.preflight_samples,
        }
        # Keep legacy provider metadata byte-for-byte compatible at default settings.
        if self.allow_remote:
            provenance["allow_remote"] = True
        if self.reasoning_api is not None:
            provenance["reasoning_api"] = self.reasoning_api
        if self.thinking is not None:
            provenance["thinking"] = self.thinking
        if self.preflight_max_output_tokens is not None:
            provenance["preflight_max_output_tokens"] = self.preflight_max_output_tokens
        if self.preflight_multiturn:
            provenance["preflight_multiturn"] = True
        return provenance


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
        raise LocalProviderError("local provider redirected the request", category="MALFORMED_RESPONSE")


class LocalHTTPProvider:
    def __init__(self, config: LocalProviderConfig, api_key: str | None = None):
        config.validate()
        self.config = config
        self.base_url = validate_local_base_url(config.base_url, allow_remote=config.allow_remote)
        self.api_key = api_key if api_key is not None else os.environ.get(LOCAL_API_KEY_ENV)
        if self.api_key is not None and (
                not isinstance(self.api_key, str) or not self.api_key
                or len(self.api_key.encode("utf-8")) > 16 * 1024
                or "\0" in self.api_key or "\r" in self.api_key or "\n" in self.api_key):
            raise ConfigurationError("local provider API key is invalid or exceeds 16 KiB")
        handlers = [urllib.request.ProxyHandler({}), _NoRedirect()]
        if urlsplit(self.base_url).scheme == "https":
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        self._opener = urllib.request.build_opener(*handlers)
        self.server_metadata: dict = {}

    def _request(self, method: str, endpoint: str, payload: dict | None = None) -> dict:
        body = None if payload is None else json.dumps(
            payload, sort_keys=True, separators=(",", ":")
        ).encode()
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            f"{self.base_url}/{endpoint.lstrip('/')}", data=body, headers=headers, method=method,
        )
        try:
            with self._opener.open(request, timeout=self.config.timeout_seconds) as response:
                content = response.read(MAX_PROVIDER_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read(16 * 1024).decode("utf-8", errors="replace").casefold()
            except OSError:
                detail = ""
            if exc.code in {401, 403}:
                category = "AUTHENTICATION_FAILED"
            elif exc.code in {400, 413, 422} and "context" in detail and (
                    "length" in detail or "window" in detail
                    or "token" in detail or "size" in detail):
                category = "CONTEXT_LENGTH_EXCEEDED"
            elif ("reasoning_effort" in detail or "reasoning effort" in detail
                  or "include_reasoning" in detail) and (
                    exc.code in {400, 422}
                    or any(marker in detail for marker in (
                        "not supported", "unsupported", "unexpected", "not recognized",
                        "not a recognized", "unrecognized", "invalid",
                    ))):
                # Some vLLM chat-template validation paths incorrectly surface an
                # explicit unsupported effort as HTTP 500. It is still a decisive
                # compatibility failure, not a transient server error.
                category = "REASONING_UNSUPPORTED"
            elif ("response_format" in detail or "json_schema" in detail
                  or "json schema" in detail or "structured output" in detail):
                category = "STRUCTURED_OUTPUT_UNSUPPORTED"
            else:
                category = "SERVER_ERROR"
            raise LocalProviderError(
                f"local provider HTTP request failed with status {exc.code}", category=category,
            ) from exc
        except (urllib.error.URLError, ConnectionError, socket.timeout, TimeoutError) as exc:
            reason = getattr(exc, "reason", exc)
            category = (
                "TLS_VERIFICATION_FAILED"
                if isinstance(reason, ssl.SSLCertVerificationError)
                else "TIMEOUT"
                if (isinstance(reason, (socket.timeout, TimeoutError))
                    or "timed out" in str(reason).casefold())
                else "UNAVAILABLE"
            )
            raise LocalProviderError("local inference server request failed", category=category) from exc
        if len(content) > MAX_PROVIDER_RESPONSE_BYTES:
            raise LocalProviderError("local provider response exceeds 4 MiB", category="MALFORMED_RESPONSE")
        try:
            value = json.loads(content)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError) as exc:
            raise LocalProviderError("local provider returned invalid JSON", category="MALFORMED_RESPONSE") from exc
        if not isinstance(value, dict):
            raise LocalProviderError("local provider returned a non-object response", category="MALFORMED_RESPONSE")
        return value

    def list_models(self) -> dict:
        response = self._request("GET", "models")
        records = response.get("data")
        if not isinstance(records, list):
            raise LocalProviderError("local provider model list is malformed", category="MALFORMED_RESPONSE")
        identifiers = {
            row.get("id") for row in records if isinstance(row, dict) and isinstance(row.get("id"), str)
        }
        if self.config.model not in identifiers:
            raise LocalProviderError(
                "configured local model is not available from the server", category="MODEL_UNAVAILABLE"
            )
        return {"object": response.get("object"), "available_model_ids": sorted(identifiers)}

    def complete(self, messages: list[dict[str, str]], *, max_tokens: int | None = None) -> dict:
        payload = {
            "model": self.config.model,
            "messages": messages,
            "temperature": self.config.temperature,
            "top_p": self.config.top_p,
            "seed": self.config.seed,
            "max_tokens": max_tokens or self.config.max_output_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "crem_agent_action", "strict": True, "schema": self.action_schema},
            },
        }
        if self.config.thinking is not None:
            payload["chat_template_kwargs"] = {"thinking": self.config.thinking}
        if self.config.reasoning_effort is not None:
            payload["reasoning_effort"] = self.config.reasoning_effort
            if self.config.reasoning_api is None:
                payload["include_reasoning"] = False
        response = self._request("POST", "chat/completions", payload)
        choices = response.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise LocalProviderError("local chat response has no choice", category="MALFORMED_RESPONSE")
        message = choices[0].get("message")
        content = message.get("content") if isinstance(message, dict) else None

        def length_error() -> LocalProviderError:
            # Read only allowlisted metadata; never retain partial actions or reasoning text.
            usage = response.get("usage")
            usage = usage if isinstance(usage, dict) else {}
            details = usage.get("completion_tokens_details")
            details = details if isinstance(details, dict) else {}

            def counter(source: dict, name: str) -> int | None:
                value = source.get(name)
                return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None

            def identifier(value: object) -> str | None:
                return value if (isinstance(value, str) and 0 < len(value) <= 256
                                 and not any(ord(c) < 32 for c in value)) else None

            return LocalProviderError(
                "local model exhausted its output budget before returning an action",
                category="OUTPUT_LENGTH_EXCEEDED",
                details={"telemetry": {
                    "provider": "local", "model": identifier(response.get("model")),
                    "configured_model": self.config.model,
                    "request_id": identifier(response.get("id")), "finish_reason": "length",
                    "input_tokens": counter(usage, "prompt_tokens"),
                    "output_tokens": counter(usage, "completion_tokens"),
                    "reasoning_tokens": counter(details, "reasoning_tokens"),
                    "total_tokens": counter(usage, "total_tokens"),
                    "cache_read_input_tokens": counter(usage, "cache_read_input_tokens"),
                    "cache_creation_input_tokens": counter(usage, "cache_creation_input_tokens"),
                    "max_output_tokens": payload["max_tokens"],
                    "final_text_length": len(content) if isinstance(content, str) else None,
                }},
            )

        if choices[0].get("finish_reason") == "length":
            raise length_error()
        if not isinstance(content, str) or not content.strip():
            raise LocalProviderError(
                "local chat response has no final text content", category="MALFORMED_RESPONSE"
            )
        try:
            action = json.loads(content)
        except json.JSONDecodeError as exc:
            raise LocalProviderError("local model did not return a JSON action", category="MALFORMED_RESPONSE") from exc
        self._validate_action(action, allow_tools=self.config.tool_mode == "structured-tool")
        usage = response.get("usage")
        if not isinstance(usage, dict):
            raise LocalProviderError(
                "local chat response has no usage object", category="MALFORMED_RESPONSE"
            )
        prompt_tokens = _required_usage_int(usage, "prompt_tokens")
        completion_tokens = _required_usage_int(usage, "completion_tokens")
        completion_details = usage.get("completion_tokens_details")
        reasoning_tokens_reported = (
            isinstance(completion_details, dict)
            and "reasoning_tokens" in completion_details
        )
        reasoning_tokens = (
            _required_usage_int(completion_details, "reasoning_tokens")
            if reasoning_tokens_reported else 0
        )
        reasoning_tokens_source = (
            "reported_zero"
            if reasoning_tokens_reported and reasoning_tokens == 0
            and self.config.reasoning_effort is not None
            else "reported" if reasoning_tokens_reported else "unreported"
        )
        total_tokens = usage.get("total_tokens", prompt_tokens + completion_tokens)
        if (isinstance(total_tokens, bool) or not isinstance(total_tokens, int)
                or total_tokens < 0):
            raise LocalProviderError(
                "local chat response has invalid usage", category="MALFORMED_RESPONSE"
            )
        request_id = response.get("id")
        if (not isinstance(request_id, str) or not request_id or len(request_id) > 256
                or any(ord(character) < 32 for character in request_id)):
            request_id = None
        reported_model = response.get("model", self.config.model)
        if (not isinstance(reported_model, str) or not reported_model
                or len(reported_model) > 256
                or any(ord(character) < 32 for character in reported_model)):
            raise LocalProviderError(
                "local provider reported invalid model metadata", category="MALFORMED_RESPONSE"
            )
        return {
            "id": request_id,
            "model": reported_model,
            "action": action,
            "content": json.dumps(action, sort_keys=True, separators=(",", ":")),
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "reasoning_output_tokens": reasoning_tokens,
                "reasoning_output_tokens_source": reasoning_tokens_source,
                "total_tokens": total_tokens,
            },
        }

    @property
    def action_schema(self) -> dict:
        if self.config.tool_mode == "structured-tool":
            from .local_tools import action_schema
            return action_schema(_ACTION_SCHEMA)
        return _ACTION_SCHEMA

    @property
    def system_prompt(self) -> str:
        if self.config.tool_mode == "structured-tool":
            from .local_tools import TOOL_ACTION_GUIDANCE
            return TOOL_ACTION_GUIDANCE.strip()
        return LOCAL_SYSTEM_PROMPT

    @staticmethod
    def _validate_action(action: object, *, allow_tools: bool = False) -> None:
        if isinstance(action, dict) and action.get("action") == "tool_call" and allow_tools:
            from .local_tools import LOCAL_AGENT_TOOLS
            if (set(action) != {"action", "tool", "params", "message", "timeout_seconds"}
                    or not isinstance(action["tool"], str) or action["tool"] not in LOCAL_AGENT_TOOLS
                    or not isinstance(action["params"], dict)):
                raise LocalProviderError("local tool action has invalid fields or tool", category="INVALID_ACTION")
            try:
                payload = json.dumps(action["params"], allow_nan=False, ensure_ascii=False)
            except (ValueError, TypeError) as exc:
                raise LocalProviderError("local tool parameters must be finite JSON", category="INVALID_ACTION") from exc
            # Reuse the existing text, size and timeout validation without executing
            # or changing the original tool arguments.
            LocalHTTPProvider._validate_action({
                "action": "command", "command": payload,
                "message": action["message"], "timeout_seconds": action["timeout_seconds"],
            })
            return
        required = {"action", "command", "message", "timeout_seconds"}
        if not isinstance(action, dict) or set(action) != required:
            raise LocalProviderError("local model action has invalid fields", category="INVALID_ACTION")
        if action["action"] not in {"command", "yield"}:
            raise LocalProviderError("local model action is unsupported", category="INVALID_ACTION")
        if not isinstance(action["command"], str) or not isinstance(action["message"], str):
            raise LocalProviderError("local model action text is invalid", category="INVALID_ACTION")
        try:
            command_size = len(action["command"].encode("utf-8"))
            message_size = len(action["message"].encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise LocalProviderError(
                "local model action text is not valid UTF-8", category="INVALID_ACTION"
            ) from exc
        if command_size > MAX_COMMAND_BYTES:
            raise LocalProviderError("local model command exceeds 64 KiB", category="INVALID_ACTION")
        if message_size > MAX_ACTION_MESSAGE_BYTES:
            raise LocalProviderError("local model message exceeds 4 KiB", category="INVALID_ACTION")
        timeout = action["timeout_seconds"]
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 360:
            raise LocalProviderError("local model command timeout is invalid", category="INVALID_ACTION")
        if action["action"] == "command" and not action["command"].strip():
            raise LocalProviderError("local model returned an empty command", category="INVALID_ACTION")
        if action["action"] == "yield" and action["command"]:
            raise LocalProviderError("yield action must not contain a command", category="INVALID_ACTION")

    def preflight(self) -> dict:
        models = self.list_models()
        output_limit = (
            self.config.preflight_max_output_tokens
            if self.config.preflight_max_output_tokens is not None
            else self.config.max_output_tokens
            if self.config.reasoning_effort is not None
            else min(128, self.config.max_output_tokens)
        )
        prompt = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": (
                "Return action=yield, an empty command, and message=ready. "
                'Return exactly this JSON object: {"action": "yield", "command": "", '
                '"message": "ready", "timeout_seconds": 30}'
            )},
        ]
        failures: dict[str, int] = {}
        result = None
        reported_model = None

        def check_reported_model(response: dict) -> None:
            nonlocal reported_model
            if reported_model is None:
                reported_model = response["model"]
            elif response["model"] != reported_model:
                raise LocalProviderError(
                    "local provider reported inconsistent model names during preflight",
                    category="MODEL_CHANGED",
                )

        for _ in range(self.config.preflight_samples):
            try:
                candidate = self.complete(prompt, max_tokens=output_limit)
                check_reported_model(candidate)
                if candidate["action"]["action"] != "yield":
                    raise LocalProviderError(
                        "local model did not follow the structured-action preflight",
                        category="INVALID_ACTION",
                    )
                result = candidate
            except LocalProviderError as exc:
                category = exc.details["category"]
                failures[category] = failures.get(category, 0) + 1
        sampled = self.config.preflight_samples
        failed = sum(failures.values())
        sample_metadata = {
            "sampled_requests": sampled,
            "failed_requests": failed,
            "failure_rate": failed / sampled,
            "failure_categories": failures,
        }
        if failed:
            raise LocalProviderError(
                f"local structured-output preflight failed: {failed}/{sampled} requests failed "
                f"({failed / sampled:.1%})",
                category="STRUCTURED_OUTPUT_FAILURE_RATE",
                details=sample_metadata,
            )
        if result is None:
            raise LocalProviderError(
                "local structured-output preflight returned no successful result",
                category="STRUCTURED_OUTPUT_FAILURE_RATE",
                details=sample_metadata,
            )
        if (self.config.reasoning_effort is not None or self.config.preflight_multiturn
                or self.config.tool_mode == "structured-tool"):
            prior_action = json.dumps({
                "action": "command", "command": "printf ready", "message": "preflight",
                "timeout_seconds": 30,
            }, sort_keys=True, separators=(",", ":"))
            prior_prompt = "Return one command action that prints ready."
            command_output = "ready"

            def check_follow_up(messages: list[dict[str, str]], expected: str) -> dict:
                sample_metadata["sampled_requests"] += 1
                response = self.complete(messages, max_tokens=output_limit)
                check_reported_model(response)
                if response["action"]["action"] != expected:
                    raise LocalProviderError(
                        "local model did not follow the multi-turn structured-action preflight",
                        category="INVALID_ACTION",
                    )
                return response

            try:
                if self.config.tool_mode == "structured-tool":
                    tool_response = check_follow_up([
                        {"role": "system", "content": self.system_prompt},
                        {"role": "user", "content": (
                            "Propose exactly one tool_call to inspect_run_state with params={}, "
                            "message=preflight and timeout_seconds=30. This is a syntax probe; "
                            "no tool will be executed."
                        )},
                    ], "tool_call")
                    if tool_response["action"]["tool"] != "inspect_run_state" or tool_response["action"]["params"] != {}:
                        raise LocalProviderError("local typed-action preflight used unexpected tool parameters",
                                                 category="INVALID_ACTION")
                if self.config.preflight_multiturn:
                    command_output = json.dumps({
                        "probe": "ready", "selections": [{
                            "fragment_id": 1, "membership_row_id": 2,
                            "rationale": "A hypothetical polar pocket probe; not a real selection.",
                        }],
                    }, sort_keys=True)
                    prior_prompt = (
                        "Return action=command with a Bash command that prints this JSON object. "
                        "Use correct shell quoting or a Python heredoc; do not call any service: "
                        + command_output
                    )
                    command_response = check_follow_up([
                        {"role": "system", "content": self.system_prompt},
                        {"role": "user", "content": prior_prompt},
                    ], "command")
                    prior_action = command_response["content"]
                check_follow_up([
                    {"role": "system", "content": self.system_prompt},
                    {"role": "user", "content": prior_prompt},
                    {"role": "assistant", "content": prior_action},
                    {"role": "user", "content": (
                        "Command result:\n"
                        + json.dumps({"exit_code": 0, "output": command_output, "timed_out": False},
                                     separators=(",", ":"))
                        + "\nNow return action=yield with an empty command."
                    )},
                ], "yield")
            except LocalProviderError as exc:
                category = exc.details["category"]
                sample_metadata["failed_requests"] += 1
                sample_metadata["failure_rate"] = (
                    sample_metadata["failed_requests"] / sample_metadata["sampled_requests"]
                )
                sample_metadata["failure_categories"][category] = (
                    sample_metadata["failure_categories"].get(category, 0) + 1
                )
                raise LocalProviderError(
                    "local structured-output preflight failed: "
                    f"{sample_metadata['failed_requests']}/{sample_metadata['sampled_requests']} "
                    f"requests failed ({sample_metadata['failure_rate']:.1%})",
                    category="STRUCTURED_OUTPUT_FAILURE_RATE",
                    details=sample_metadata,
                )
        self.server_metadata = {
            "reported_model": reported_model,
            "models_object": models.get("object"),
            "structured_output_preflight": sample_metadata,
        }
        if (not isinstance(self.server_metadata["reported_model"], str)
                or len(self.server_metadata["reported_model"]) > 256
                or any(ord(character) < 32
                       for character in self.server_metadata["reported_model"])):
            raise LocalProviderError(
                "local provider reported invalid model metadata", category="MALFORMED_RESPONSE"
            )
        if (self.server_metadata["models_object"] is not None
                and (not isinstance(self.server_metadata["models_object"], str)
                     or len(self.server_metadata["models_object"]) > 64
                     or any(ord(character) < 32
                            for character in self.server_metadata["models_object"]))):
            raise LocalProviderError(
                "local provider reported invalid model-list metadata", category="MALFORMED_RESPONSE"
            )
        return dict(self.server_metadata)


def _required_usage_int(usage: dict, field: str) -> int:
    value = usage.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise LocalProviderError(
            "local chat response has invalid usage", category="MALFORMED_RESPONSE"
        )
    return value
