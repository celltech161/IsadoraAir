"""Bounded local transport between the authorized Django API and recorder."""

import json
from pathlib import Path
import re
import socket
import time
import uuid

from django.conf import settings
from django.core.signing import TimestampSigner

from aircheck.manual.config import MAX_HANDLE_SECONDS

SOCKET_NAME = "manual-aircheck.sock"
RUNTIME_DIR = "/run/isadoraair-manual"
MAX_REQUEST = 1024
MAX_REPLY = 1024 * 1024

# The scheduler is a separately auditable authority. Only it may carry placement.
SCHEDULER_PREFIX = "scheduler:"
PLACEMENT_FIELDS = {"start": {"at_utc_ns", "pre_roll", "post_roll", "hold_back", "name", "generation", "rollover"},
                    "stop": {"at_utc_ns", "post_roll", "generation"}}
# A file name prefix; "-<recording id>" and the finalizer's suffixes follow it.
RECORDING_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,86}")

# Release D corrections (D7): every user command carries the command contract it was written for and its
# control scope. "own" may act only on a recording that account opened (the recorder checks the stored
# initiating account and scheduled coverage inside its serialized authority); "override" is sent only after
# Django has freshly authorized aircheck.stop_any. A recorder without this contract rejects the extra fields
# (old recorder, new web); this recorder rejects a user command without them (old web, new recorder). The
# scheduler's own commands are unchanged.
COMMAND_CONTRACT = 2
USER_SCOPES = ("own", "override")
USER_ACTOR = re.compile(r"user:[1-9][0-9]{0,18}")
INCOMPATIBLE = "incompatible_command_contract"


def signer():
    return TimestampSigner(salt="isadoraair.manual-aircheck.command.v1")


def actor_for(user):
    return f"user:{user.pk}"


def scheduler_actor(occurrence_id):
    return f"{SCHEDULER_PREFIX}{uuid.UUID(str(occurrence_id))}"


def _canonical_uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _utc_ns(value):
    return type(value) is int and 0 < value < 2**63


def _rollover(value):
    return (isinstance(value, dict) and set(value) == {"cut_utc_ns", "deadline_utc_ns"}
            and all(_utc_ns(boundary) for boundary in value.values())
            and value["cut_utc_ns"] < value["deadline_utc_ns"])


def validate_scheduler(action, actor, placement):
    """The bounded scheduler command shape. Returns the placement, or None if empty."""
    if not actor.startswith(SCHEDULER_PREFIX) or not _canonical_uuid(actor[len(SCHEDULER_PREFIX):]):
        raise ValueError("Invalid scheduler recording authority.")
    if action not in PLACEMENT_FIELDS:
        raise ValueError("The scheduler may only Start or Stop a recording.")
    if placement is None:
        return None
    if not isinstance(placement, dict) or set(placement) - PLACEMENT_FIELDS[action]:
        raise ValueError("Invalid recording placement fields.")
    checks = {
        "at_utc_ns": _utc_ns,
        "rollover": _rollover,
        "pre_roll": lambda v: type(v) is int and 0 <= v <= MAX_HANDLE_SECONDS,
        "post_roll": lambda v: type(v) is int and 0 <= v <= MAX_HANDLE_SECONDS,
        "hold_back": lambda v: type(v) is bool,
        "name": lambda v: isinstance(v, str) and RECORDING_NAME.fullmatch(v) is not None,
        "generation": _canonical_uuid,
    }
    for key, value in placement.items():
        if not checks[key](value):
            raise ValueError(f"Invalid recording placement value: {key}.")
    return dict(placement) or None


def signed_command(action, command_id, target, actor, placement=None, *, scope=None):
    payload = {"action": action, "command_id": str(command_id), "recording_id": target, "actor": actor}
    if placement is not None:
        payload["placement"] = placement
    if not actor.startswith(SCHEDULER_PREFIX):
        payload.update(contract=COMMAND_CONTRACT, scope=scope or "own")
    return {"command": signer().sign_object(payload)}


def authenticate(envelope):
    if not isinstance(envelope, dict) or set(envelope) != {"command"} or not isinstance(envelope["command"], str):
        raise ValueError("Manual recording commands require an authenticated application request.")
    payload = signer().unsign_object(envelope["command"], max_age=30)
    fields = {"action", "command_id", "recording_id", "actor"}
    if (not isinstance(payload, dict) or not isinstance(payload.get("actor"), str)
            or not isinstance(payload.get("command_id"), str)
            or not (payload.get("recording_id") is None or isinstance(payload["recording_id"], str))):
        raise ValueError("Invalid authenticated recording request.")
    if payload["actor"].startswith(SCHEDULER_PREFIX):
        if set(payload) - {"placement"} != fields:
            raise ValueError("Invalid authenticated recording request.")
        validate_scheduler(payload.get("action"), payload["actor"], payload.get("placement"))
    elif not USER_ACTOR.fullmatch(payload["actor"]):
        raise ValueError("Invalid authenticated recording request.")
    elif (set(payload) != fields | {"contract", "scope"} or payload["contract"] != COMMAND_CONTRACT
          or payload["scope"] not in USER_SCOPES or (payload["action"] == "start" and payload["scope"] != "own")):
        # A command from another release's web process (or a stale signed request) is never run.
        raise ValueError(INCOMPATIBLE)
    uuid.UUID(payload["command_id"])
    return payload


def recorder_contract(status):
    """The command contract a recorder status reply advertises (0: an older recorder)."""
    value = status.get("command_contract") if isinstance(status, dict) else None
    return value if type(value) is int else 0


def request(payload, timeout, address=None):
    address = address or getattr(settings, "MANUAL_AIRCHECK_SOCKET", str(Path(RUNTIME_DIR) / SOCKET_NAME))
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
