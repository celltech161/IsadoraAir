"""Roadmap 1.26-A: keep Liquidsoap from being an incompatible first opener
of the shared airtap capture.

``airtap`` is a dsnoop capture over one snd-aloop substream. Whoever opens it
first negotiates the loopback's parameters. A reader that opens while the
producer is not running can pin parameters that the producer is then refused.

This module judges that from kernel evidence and never opens a PCM:

* the capture definition must resolve to a dsnoop over snd-aloop, whether `airtap` names its dsnoop or
  defines it inline. A definition that cannot be resolved defers; only a definition that resolves to a
  terminal type other than dsnoop (direct hardware, null, a file, a sound server) is exempt;
* before a launch, the producer must be RUNNING with the expected native
  geometry, and a slave that is already open must match it;
* after a launch, that exact child must be shown to hold and map the slave
  device while the slave carries the producer's geometry and the producer is
  unchanged. Until then, a changed or incompatible source means the child is
  released.

The verdict is tri-state. ``ready`` permits a launch. ``defer`` forbids one for
now. ``not_applicable`` means the capture is not this shared topology, so launch
behaviour is unchanged. Custom input devices are never judged here.
"""

from dataclasses import dataclass
import os
import time

from aircheck.manual import alsa, source

READY = "ready"
DEFER = "defer"
NOT_APPLICABLE = "not_applicable"

ATTACHED = "attached"
PENDING = "pending"
RELEASE = "release"

# How long a launched child may take to show verified attachment.
ATTACH_DEADLINE_SECONDS = 45
# Poll interval while any child is unverified. Nothing else polls this fast.
ATTACH_POLL_SECONDS = 0.1
# Attachment evidence must hold this long before it is believed.
ATTACH_CONFIRM_SECONDS = 1.0
# Re-check interval while the source is simply not ready. No child is launched.
SOURCE_RETRY_SECONDS = 5
# Spacing after a launched child had to be released, so a flapping source
# cannot cause rapid relaunches.
RELEASE_BACKOFF_SECONDS = (5, 10, 30, 60, 120)
# Cooldown after a child never showed attachment although the source stayed ready.
ATTACH_TIMEOUT_COOLDOWN_SECONDS = 120


@dataclass(frozen=True)
class Admission:
    state: str
    reason: str = ""
    source: object = None
    producer: dict | None = None
    node: str = ""


def describe(snapshot, substream):
    values = snapshot[substream]
    if "error" in values:
        return values["error"]
    shape = " ".join(str(values[key]) for key in ("format", "rate", "channels") if key in values)
    return " ".join(filter(None, (values.get("state", "unknown"), shape)))


class AirtapAdmission:
    def __init__(self, pcm, station_rate, *, resolver=alsa.resolve_dsnoop_slave, cards=alsa.card_ids,
                 reader=alsa.read_substream, proc_root="/proc"):
        """``station_rate`` is a callable returning the configured native rate."""
        self.pcm = pcm
        self.station_rate = station_rate
        self.resolver, self.cards, self.reader, self.proc_root = resolver, cards, reader, proc_root

    # -- before a launch ----------------------------------------------------

    def resolve(self):
        """Return ``(None, capture_source, device_node)`` or ``(admission, None, "")``."""
        try:
            config = self.resolver(self.pcm)
        except alsa.NotSharedCapture as exc:
            return Admission(NOT_APPLICABLE, f"{self.pcm} is not a shared dsnoop capture: {exc}"), None, ""
        except alsa.ConfigError as exc:
            # An unresolved definition proves nothing about what it opens, so it never exempts a launch.
            return Admission(DEFER, f"{self.pcm} could not be resolved to a shared capture: {exc}"), None, ""
        hardware = config["hw"]
        wanted = str(hardware["card"])
        found = next(((index, name, driver) for index, (name, driver) in self.cards().items()
                      if wanted in (name, str(index))), None)
        if found is None:
            return Admission(DEFER, f"capture card {wanted!r} is not present"), None, ""
        index, card_id, driver = found
        if driver != source.LOOPBACK_DRIVER or hardware["device"] not in (0, 1):
            return Admission(NOT_APPLICABLE, f"{self.pcm} does not capture from an snd-aloop pair"), None, ""
        capture = source.CaptureSource(
            pcm=self.pcm, dsnoop_pcm=config["dsnoop_pcm"], ipc_key=config["ipc_key"], card_id=card_id,
            capture_device=hardware["device"], subdevice=hardware["subdevice"],
            station_rate=self.station_rate(), chain=tuple(item["type"] for item in config["chain"]))
        return None, capture, f"/dev/snd/pcmC{index}D{hardware['device']}c"

    def check(self):
        """May a reader be launched now?"""
        try:
            admission, capture, node = self.resolve()
            if admission is not None:
                return admission
            snapshot = source.observe(capture, reader=self.reader)
            verdict = source.pre_open_verdict(capture, snapshot)
        except Exception as exc:
            # Missing evidence is never permission to open the shared capture.
            return Admission(DEFER, f"source evidence unavailable: {type(exc).__name__}: {exc}")
        if verdict != source.READY:
            return Admission(DEFER, self.explain(verdict, capture, snapshot))
        return Admission(READY, source=capture, producer=snapshot["producer"], node=node)

    def producer_ready(self):
        """``(True, "")`` unless the producer side forbids a new reader. Used
        while a current child still holds the capture open."""
        try:
            admission, capture, _ = self.resolve()
            if admission is not None:
                return admission.state == NOT_APPLICABLE, admission.reason
            snapshot = source.observe(capture, reader=self.reader)
            verdict = source.producer_verdict(capture, snapshot["producer"])
        except Exception as exc:
            return False, f"source evidence unavailable: {type(exc).__name__}: {exc}"
        if verdict == source.READY:
            return True, ""
        return False, self.explain(verdict, capture, snapshot)

    @staticmethod
    def explain(verdict, capture, snapshot):
        return (f"{verdict}: producer {describe(snapshot, 'producer')}; shared capture "
                f"{describe(snapshot, 'slave')}; station rate {capture.station_rate}")

    # -- after a launch -----------------------------------------------------

    def changed(self, admission):
        """Why the source no longer matches the one a child was launched
        against, or "" if it still does. A closed slave is not a change."""
        try:
            snapshot = source.observe(admission.source, reader=self.reader)
            verdict = source.ongoing_verdict(admission.source, snapshot["producer"], admission.producer)
        except Exception as exc:
            return f"source evidence unavailable: {type(exc).__name__}: {exc}"
        if verdict == source.READY and self.negotiated_incompatibly(admission, snapshot["slave"]):
            verdict = source.SLAVE_INCOMPATIBLE
        return "" if verdict == source.READY else self.explain(verdict, admission.source, snapshot)

    @staticmethod
    def negotiated_incompatibly(admission, slave):
        """Only a configured slave is judged: one still being opened has no
        parameters yet."""
        if "error" in slave or slave.get("state") == "closed" or "format" not in slave or "rate" not in slave:
            return False
        return source.slave_verdict(admission.source, slave) != source.READY

    def holds(self, pid, node):
        """Does this exact process hold the slave device open and mapped?"""
        base = f"{self.proc_root}/{pid}"
        try:
            for name in os.listdir(f"{base}/fd"):
                try:
                    if os.readlink(f"{base}/fd/{name}") == node:
                        break
                except FileNotFoundError:
                    continue
            else:
                return False
            with open(f"{base}/maps", encoding="utf-8", errors="replace") as mappings:
                return any(line.split()[-1:] == [node] for line in mappings)
        except OSError:
            return False

    def first_opener(self, pid, slave):
        """Evidence only: did a thread of ``pid`` negotiate the open slave?"""
        owner = slave.get("owner_pid")
        return bool(owner) and os.path.isdir(f"{self.proc_root}/{pid}/task/{owner}")

    def observe_attachment(self, admission, pid):
        """``(ATTACHED | PENDING | RELEASE, detail)`` for one launched child."""
        snapshot = source.observe(admission.source, reader=self.reader)
        verdict = source.ongoing_verdict(admission.source, snapshot["producer"], admission.producer)
        if verdict != source.READY:
            return RELEASE, self.explain(verdict, admission.source, snapshot)
        slave = snapshot["slave"]
        if self.negotiated_incompatibly(admission, slave):
            opener = "this child" if self.first_opener(pid, slave) else "another process"
            return RELEASE, (self.explain(source.SLAVE_INCOMPATIBLE, admission.source, snapshot)
                             + f"; first opened by {opener}")
        if not self.holds(pid, admission.node):
            return PENDING, "the child does not yet hold the shared capture"
        if slave.get("state") != "RUNNING" or source.slave_verdict(admission.source, slave) != source.READY:
            return PENDING, f"shared capture is {describe(snapshot, 'slave')}"
        opener = "first opener" if self.first_opener(pid, slave) else "joined reader"
        return ATTACHED, f"{opener}; {describe(snapshot, 'slave')}; {admission.node}"


class AttachmentWatch:
    """Pending verification of one child of one launch generation."""

    def __init__(self, guard, admission, pid, generation, *, clock=time.monotonic):
        self.guard, self.admission, self.pid, self.generation = guard, admission, pid, generation
        self.clock = clock
        self.started = clock()
        self.since = time.time()
        self.evidence_since = None
        self.detail = "no observation yet"

    def step(self):
        try:
            verdict, detail = self.guard.observe_attachment(self.admission, self.pid)
        except Exception as exc:
            verdict, detail = PENDING, f"source evidence unavailable: {type(exc).__name__}: {exc}"
        self.detail = detail
        now = self.clock()
        if verdict == ATTACHED:
            if self.evidence_since is None:
                self.evidence_since = now
            if now - self.evidence_since >= ATTACH_CONFIRM_SECONDS:
                return ATTACHED, detail
            verdict = PENDING
        else:
            self.evidence_since = None
        return verdict, detail

    def expired(self):
        return self.clock() - self.started >= ATTACH_DEADLINE_SECONDS


def main(argv=None, guard_class=AirtapAdmission):
    """Station pre-check that needs neither Django nor the application's
    environment file, so it can run from a release checkout before the release
    is installed: ``python3 -m encoders.services.source_admission --rate 44100``."""
    import argparse

    parser = argparse.ArgumentParser(description="Read-only shared airtap capture check.")
    parser.add_argument("--rate", type=int, required=True, help="the station's Audio Pipeline sample rate")
    parser.add_argument("--pcm", default="airtap")
    options = parser.parse_args(argv)
    admission = guard_class(options.pcm, lambda: options.rate).check()
    print(f"input: {options.pcm}\nstation rate: {options.rate}\nverdict: {admission.state}")
    if admission.reason:
        print(f"reason: {admission.reason}")
    if admission.state == READY:
        print(f"capture device: {admission.node}")
    return 1 if admission.state == DEFER else 0


if __name__ == "__main__":
    raise SystemExit(main())
