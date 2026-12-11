"""Command validation for the CSRF-protected Start Next transport endpoint."""
import hashlib
import json

from django.utils.crypto import constant_time_compare, salted_hmac

from library.services import remote_dj_gate_identity as remote
from library.services import start_next_identity as transport
from library.services.fade_to_stop_policy import SilenceRecovery


STOP = "fade_to_stop"
AUTO = "fade_to_stop_auto"
MANUAL = "fade_to_stop_manual"
START_NEXT = "fade_to_stop_start_next"
ACTIONS = (STOP, AUTO, MANUAL, START_NEXT)
CAPABILITIES = ("playout.start_next", "playout.manual_mode")
_SALT = "isadoraair.fade-to-stop.v1"


def capabilities(attempt_id):
    return (*CAPABILITIES, "remote_dj.connect" if attempt_id is not None else "studio.mic_ptt")


def _valid_request_id(value):
    return isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value)


def parse_request(body):
    action = body["action"]
    required = {"action", "client_request_id", "engine_instance", "expected"}
    if action != STOP:
        required.add("interruption_id")
    remote_fields = {"attempt_id", "control_key"}
    if set(body) != required and set(body) != required | remote_fields:
        raise ValueError("invalid Fade to Stop request fields")
    if not transport.valid_client_request_id(body["client_request_id"]):
        raise ValueError("invalid client_request_id")
    if not transport.valid_engine_instance(body["engine_instance"]):
        raise ValueError("invalid engine_instance")
    if action != STOP and not _valid_request_id(body["interruption_id"]):
        raise ValueError("invalid interruption_id")
    if "attempt_id" in body and not remote.valid_attempt_id(body["attempt_id"]):
        raise ValueError("invalid attempt_id")
    transport.parse_expected_live_decks(body["expected"])
    return body


def _request_id(action, user_id, client_id):
    return hashlib.sha256(f"{action}:{user_id}:{client_id}".encode()).hexdigest()[:32]


def _proof(command):
    message = json.dumps({k: v for k, v in command.items() if k != "proof"}, sort_keys=True, separators=(",", ":"))
    return salted_hmac(_SALT, message, algorithm="sha256").hexdigest()


def build_command(body, *, user_id, issued_at_ms, fade_ms, release_manual, silence_recovery=SilenceRecovery()):
    action = body["action"]
    command = {
        "command": action,
        "request_id": _request_id(action, user_id, body["client_request_id"]),
        "client_request_id": body["client_request_id"],
        "user_id": user_id,
        "engine_instance": body["engine_instance"],
        "issued_at_ms": issued_at_ms,
        "expected": transport.live_decks_payload(transport.parse_expected_live_decks(body["expected"])),
        "attempt_id": body.get("attempt_id"),
        "interruption_id": body.get("interruption_id"),
        "fade_ms": fade_ms,
        "release_manual": release_manual,
        "silence_recovery": silence_recovery.payload() if action == STOP else None,
    }
    return {**command, "proof": _proof(command)}


def valid_command(data, *, min_fade_ms, max_fade_ms):
    if set(data) != {
        "command", "request_id", "client_request_id", "user_id", "engine_instance", "issued_at_ms",
        "expected", "attempt_id", "interruption_id", "fade_ms", "release_manual", "silence_recovery", "proof",
    }:
        return False
    action, user, client = data["command"], data["user_id"], data["client_request_id"]
    if not (
        action in ACTIONS
        and type(user) is int and user > 0
        and transport.valid_client_request_id(client)
        and transport.valid_engine_instance(data["engine_instance"])
        and data["request_id"] == _request_id(action, user, client)
        and type(data["issued_at_ms"]) is int and data["issued_at_ms"] > 0
        and type(data["fade_ms"]) is int and min_fade_ms <= data["fade_ms"] <= max_fade_ms
        and isinstance(data["release_manual"], bool)
        and isinstance(data["proof"], str) and len(data["proof"]) == 64 and data["proof"].isascii()
        and (data["attempt_id"] is None or remote.valid_attempt_id(data["attempt_id"]))
    ):
        return False
    interruption_id = data["interruption_id"]
    if not (interruption_id is None if action == STOP else _valid_request_id(interruption_id)):
        return False
    try:
        transport.parse_expected_live_decks(data["expected"])
        if action == STOP:
            SilenceRecovery.parse(data["silence_recovery"])
        elif data["silence_recovery"] is not None:
            return False
    except ValueError:
        return False
    return constant_time_compare(data["proof"], _proof(data))
