from __future__ import annotations

import json
import socket
import warnings
from pathlib import Path

from .errors import (AgentToolError, DockingBackendError,
                     ImmutableProtocolDriftError, QueryTooBroadError)
from .sqlite_state import database_response_error


DEFAULT_SOCKET = Path("/run/crem-agent/agent.sock")
MAX_MESSAGE_BYTES = 24 * 1024 * 1024


class RPCError(AgentToolError):
    pass


def _reject_constant(value: str):
    raise ValueError(f"non-finite JSON number: {value}")


def encode_message(value: dict) -> bytes:
    try:
        payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"
    except (TypeError, ValueError) as exc:
        raise RPCError(f"request is not valid JSON: {exc}") from exc
    if len(payload) > MAX_MESSAGE_BYTES:
        raise RPCError("RPC message exceeds the 24 MiB limit")
    return payload


def recv_message(stream: socket.socket) -> dict:
    chunks = bytearray()
    while len(chunks) <= MAX_MESSAGE_BYTES:
        chunk = stream.recv(min(65536, MAX_MESSAGE_BYTES + 1 - len(chunks)))
        if not chunk:
            break
        chunks.extend(chunk)
        if b"\n" in chunk:
            break
    if len(chunks) > MAX_MESSAGE_BYTES:
        raise RPCError("RPC message exceeds the 24 MiB limit")
    line, separator, trailing = bytes(chunks).partition(b"\n")
    if not separator or trailing.strip():
        raise RPCError("RPC protocol requires exactly one newline-terminated JSON object")
    try:
        value = json.loads(line, parse_constant=_reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise RPCError("malformed RPC JSON") from exc
    if not isinstance(value, dict):
        raise RPCError("RPC request must be a JSON object")
    return value


def call(socket_path: Path | str, run_id: str, tool: str, params: dict, *,
         management_token: str | None = None,
         session_token: str | None = None) -> dict:
    request_value = {"run_id": run_id, "tool": tool, "params": params}
    if management_token is not None:
        request_value["management_token"] = management_token
    if session_token is not None:
        request_value["session_token"] = session_token
    request = encode_message(request_value)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(str(socket_path))
            client.sendall(request)
            client.shutdown(socket.SHUT_WR)
            response = recv_message(client)
    except OSError as exc:
        raise RPCError(f"cannot communicate with isolated service at {socket_path}: {exc}") from exc
    if response.get("ok") is not True:
        database_error = database_response_error(response)
        if database_error is not None:
            raise database_error
        if response.get("error") == "QUERY_TOO_BROAD":
            raise QueryTooBroadError(
                response.get("message", "compatible-fragment query exceeded its limits"),
                details=response.get("details", {}),
            )
        if response.get("error") == "IMMUTABLE_PROTOCOL_DRIFT":
            details = response.get("details")
            if not isinstance(details, dict):
                details = {}
            raise ImmutableProtocolDriftError(
                response.get("message", "a frozen run input changed under the live run"),
                component=str(details.get("component", "unknown")),
                incident_id=str(details.get("incident_id", "unknown")),
            )
        if response.get("error") == "DockingBackendError":
            details = response.get("details")
            if not isinstance(details, dict):
                details = {}
            raise DockingBackendError(
                response.get("message", "docking backend failed"),
                stage=str(details.get("stage", "unknown")),
                incident_id=str(details.get("incident_id", "unknown")),
            )
        raise RPCError(f"{response.get('error', 'RPCError')}: {response.get('message', 'service call failed')}")
    for warning in response.get("warnings", []):
        if isinstance(warning, dict):
            code = warning.get("code", "RPC_WARNING")
            message = warning.get("message", "service returned a warning")
            warnings.warn(f"{code}: {message}", RuntimeWarning, stacklevel=2)
    return response.get("result")
