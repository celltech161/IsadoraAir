"""Bounded local transport between the authorized Django API and recorder."""

import json
from pathlib import Path
import socket
import time
import uuid

from django.conf import settings
from django.core.signing import TimestampSigner

SOCKET_NAME = "manual-aircheck.sock"
RUNTIME_DIR = "/run/isadoraair-manual"
MAX_REQUEST = 1024
MAX_REPLY = 1024 * 1024


def signer():
    return TimestampSigner(salt="isadoraair.manual-aircheck.command.v1")


def actor_for(user):
    return f"user:{user.pk}"


def signed_command(action, command_id, target, actor):
    return {"command": signer().sign_object({"action": action, "command_id": str(command_id),
                                             "recording_id": target, "actor": actor})}


def authenticate(envelope):
    if not isinstance(envelope, dict) or set(envelope) != {"command"} or not isinstance(envelope["command"], str):
        raise ValueError("Manual recording commands require an authenticated application request.")
    payload = signer().unsign_object(envelope["command"], max_age=30)
    if (not isinstance(payload, dict) or set(payload) != {"action", "command_id", "recording_id", "actor"}
            or not isinstance(payload["actor"], str) or not payload["actor"].startswith("user:")
            or not isinstance(payload["command_id"], str)
            or not (payload["recording_id"] is None or isinstance(payload["recording_id"], str))):
        raise ValueError("Invalid authenticated recording request.")
    uuid.UUID(payload["command_id"])
    return payload


def request(payload, timeout):
    address = getattr(settings, "MANUAL_AIRCHECK_SOCKET", str(Path(RUNTIME_DIR) / SOCKET_NAME))
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(address)
        client.sendall(json.dumps(payload, separators=(",", ":")).encode() + b"\n")
        reply = bytearray()
        while not reply.endswith(b"\n"):
            client.settimeout(max(.001, deadline - time.monotonic()))
            if time.monotonic() >= deadline:
                raise TimeoutError("Manual recorder did not reply in time.")
            data = client.recv(16384)
            if not data or len(reply) + len(data) > MAX_REPLY:
                raise OSError("Incomplete manual recorder response.")
            reply.extend(data)
    result = json.loads(reply)
    if not isinstance(result, dict):
        raise ValueError("Invalid manual recorder response.")
    return result
