"""Conservative restart age from the last witnessed activity of the exact leg."""

from functools import lru_cache
import os
import pwd
import re
import stat
import time

CONTINUATION_NS = 30 * 60 * 10**9
CLOCK_TOLERANCE_NS = 5 * 10**9
UTC_SYNC_MARKER = "/run/systemd/timesync/synchronized"
# After a reboot the recorder can start before time synchronization. Until this
# long after boot, an unverified clock is waited for instead of refused.
CLOCK_WAIT_NS = 5 * 60 * 10**9
# A step made by the synchronization dates capture already in the ring at the old
# offset. Wait this long after it, a few capture periods, before relying on it.
CLOCK_SETTLE_NS = 10**9
# Not a refusal: the open intent is kept, and nothing is staged, until the clock
# is verified or CLOCK_WAIT_NS has passed.
CLOCK_PENDING = "continuation_clock_pending"


@lru_cache(maxsize=1)
def trusted_sync_uids():
    try:
        return frozenset({0, pwd.getpwnam("systemd-timesync").pw_uid})
    except KeyError:
        return frozenset({0})


def sample_clock(boot_id):
    mono = time.monotonic_ns()
    utc = time.time_ns()
    boot_utc = utc - time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    synchronized = None
    try:
        marker = os.stat(UTC_SYNC_MARKER, follow_symlinks=False)
        synchronized = marker.st_mtime_ns
        verified = (stat.S_ISREG(marker.st_mode) and not marker.st_mode & 0o022
                    and marker.st_uid in trusted_sync_uids() and boot_utc <= synchronized <= utc)
    except OSError:
        verified = False
    return {"boot_id": boot_id, "mono_ns": mono, "utc_ns": utc,
            "boot_utc_ns": boot_utc, "utc_verified": verified, "sync_utc_ns": synchronized}


def valid_clock(witness):
    return (isinstance(witness, dict) and isinstance(witness.get("boot_id"), str) and bool(witness["boot_id"])
            and all(type(witness.get(key)) is int and witness[key] > 0 for key in ("mono_ns", "utc_ns")))


def verified_utc(witness):
    boot_utc = witness.get("boot_utc_ns")
    return (witness.get("utc_verified") is True and type(boot_utc) is int and 0 < boot_utc <= witness["utc_ns"])


def consistent_clock_pair(earlier, later):
    if not valid_clock(earlier) or not valid_clock(later) or earlier["boot_id"] != later["boot_id"]:
        return False
    mono = later["mono_ns"] - earlier["mono_ns"]
    utc = later["utc_ns"] - earlier["utc_ns"]
    return min(mono, utc) >= 0 and abs(mono - utc) <= CLOCK_TOLERANCE_NS


def clock_pending(witness, now):
    """Whether a reboot continuation should wait for this boot's clock, not be judged yet.

    Only when the interruption's own UTC was verified. Time since boot is
    ``utc_ns - boot_utc_ns`` of one sample, which is CLOCK_BOOTTIME and does not
    move with the wall clock. Once the wait has passed, or the witness cannot
    be trusted, ``timing_refusal`` decides exactly as before.
    """
    if (not valid_clock(witness) or not valid_clock(now) or witness["boot_id"] == now["boot_id"]
            or not verified_utc(witness) or type(now.get("boot_utc_ns")) is not int):
        return False
    if verified_utc(now):
        synchronized = now.get("sync_utc_ns")
        return type(synchronized) is int and 0 <= now["utc_ns"] - synchronized < CLOCK_SETTLE_NS
    return now.get("utc_verified") is not True and 0 <= now["utc_ns"] - now["boot_utc_ns"] < CLOCK_WAIT_NS


def timing_refusal(witness, now):
    if not valid_clock(witness) or not valid_clock(now):
        return "continuation_clock_uncertain"
    utc_age = now["utc_ns"] - witness["utc_ns"]
    if witness["boot_id"] == now["boot_id"]:
        age = now["mono_ns"] - witness["mono_ns"]
        if not consistent_clock_pair(witness, now):
            return "continuation_clock_uncertain"
    else:
        if (not verified_utc(now) or not verified_utc(witness)
                or witness["utc_ns"] > now["boot_utc_ns"]):
            return "continuation_clock_uncertain"
        # Overestimate by the allowed UTC skew. A borderline age is withheld.
        age = utc_age + CLOCK_TOLERANCE_NS
    if age >= CONTINUATION_NS:
        return "continuation_expired"


def span_elapsed_ns(span, witness, now):
    """The logical recording's age, from a leg's span record to ``now``.

    ``span`` holds the elapsed span at the leg's first sample and that sample's
    clocks. Within one boot the monotonic clock decides. Across boots, time inside
    the leg's boot is monotonic and the remainder uses ``witness`` and ``now`` UTC,
    which ``timing_refusal`` must already have accepted.

    Accepted UTC is only known to within ``CLOCK_TOLERANCE_NS``, so a crossing
    measured with it is charged that much extra: uncertainty never returns time
    already spent. The charge becomes part of the next leg's offset; later legs
    measured monotonically from there do not pay it again, a further reboot does.
    """
    origin = span["origin"]
    if now["boot_id"] == origin["boot_id"]:
        elapsed = now["mono_ns"] - origin["mono_ns"]
    else:
        inside = (witness["mono_ns"] - origin["mono_ns"] if witness["boot_id"] == origin["boot_id"]
                  else witness["utc_ns"] - origin["utc_ns"])
        elapsed = inside + max(0, now["utc_ns"] - witness["utc_ns"]) + CLOCK_TOLERANCE_NS
    return span["offset_ns"] + max(0, elapsed)


def consumed_ns(limit_seconds, previous, witness, now):
    """How much of a limited recording is spent at ``now``; None if it has no limit.

    When the earlier leg's evidence cannot prove it, all of it counts as spent.
    """
    if limit_seconds is None:
        return None
    try:
        return span_elapsed_ns(previous, witness, now)
    except (KeyError, TypeError):
        return limit_seconds * 10**9


def progress_witness(leg, root, stage):
    manifest = leg.manifest
    if stage.read("start.json") != manifest:
        return None
    with stage.open_source() as fd:
        size = os.fstat(fd).st_size
    checkpoint = stage.read("checkpoint.json")
    if checkpoint:
        clock = checkpoint.get("restart_clock")
        extent = checkpoint.get("encoded_bytes")
        packets = checkpoint.get("packets")
        synchronized = checkpoint.get("synchronized_utc_ns")
        digest = checkpoint.get("verified_prefix_sha256")
        if (not valid_clock(clock) or clock["boot_id"] != manifest.get("boot_id")
                or checkpoint.get("boot_id") != clock["boot_id"]
                or checkpoint.get("recording_id") != str(leg.pk) or checkpoint.get("root_id") != str(root.pk)
                or checkpoint.get("capture_generation") != manifest.get("capture_generation")
                or type(packets) is not int or packets <= 0 or type(extent) is not int or not 0 < extent <= size
                or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or type(synchronized) is not int
                or not 0 <= synchronized - clock["utc_ns"] <= CLOCK_TOLERANCE_NS):
            return None
        return dict(clock, age_basis="last_synchronized_audio",
                    utc_verified=(clock.get("utc_verified") is True and
                                  consistent_clock_pair(manifest.get("restart_admission_clock"), clock)))
    if size:
        # A header or bytes beyond an unfinished first checkpoint do not date
        # the last durable audio. Keep them as independent recovery evidence.
        return None
    if leg.ordinal:
        return dict(root.interruption) if valid_clock(root.interruption) else None
    clock = manifest.get("restart_admission_clock")
    if valid_clock(clock) and clock["boot_id"] == manifest.get("boot_id"):
        return dict(clock, age_basis="accepted_empty_leg")
