"""Capture-source and producer-substream resolution, and the readiness predicate.

Nothing here opens a PCM. The capture source is the station's shared capture
alias (encoders.services.encoder_manager.DEFAULT_INPUT_DEVICE). Its dsnoop
slave is resolved from libasound's own configuration tree, and the producer
is the snd-aloop playback substream paired with that slave. No card number,
device name or sample rate is hard-coded here: the rate is the station's
AudioPipeline.sample_rate and must be confirmed by the producer's actual
hw_params.

Readiness is judged from the producer's PCM substream state itself. systemd
ordering, unit state, process existence and the configured rate are never
evidence of PCM readiness.
"""
from dataclasses import dataclass, field

from aircheck.manual import alsa

PRODUCER_FORMAT = "FLOAT_LE"
CAPTURE_FORMAT = "S16_LE"
CHANNELS = 2
CAPTURE_PERIOD = 16384
CAPTURE_BUFFER = 131072
LOOPBACK_DRIVER = "Loopback"

# Verdicts. Only READY permits an open.
READY = "ready"
SOURCE_NOT_READY = "source_not_ready"          # producer substream closed / not RUNNING
RATE_MISMATCH = "rate_mismatch"
FORMAT_UNEXPECTED = "format_unexpected"
CHANNELS_MISMATCH = "channels_mismatch"
SLAVE_INCOMPATIBLE = "slave_incompatible"      # dsnoop slave already open with other params
SOURCE_UNREADABLE = "source_unreadable"        # /proc view unreadable
PRODUCER_REPLACED = "producer_replaced"
PRODUCER_ID_FIELDS = ("owner_pid", "owner_start_ticks", "trigger_time")
PRODUCER_GEOMETRY = ("format", "rate", "channels", "period_size", "buffer_size", "access", "subformat")


class SourceTopologyError(Exception):
    """The configured capture PCM is not a supported [plug ->] dsnoop -> snd-aloop hw chain."""


@dataclass(frozen=True)
class CaptureSource:
    pcm: str                  # capture alias opened by the recorder (e.g. "airtap")
    dsnoop_pcm: str
    ipc_key: object
    card_id: str              # /proc/asound directory name
    capture_device: int
    subdevice: int
    station_rate: int
    chain: tuple = field(default_factory=tuple)

    @property
    def producer_device(self):
        # snd-aloop pairs capture device 1 sub N with playback device 0 sub N
        # (and capture 0 with playback 1).
        return 0 if self.capture_device == 1 else 1

    def identity(self):
        return {"pcm": self.pcm, "dsnoop_pcm": self.dsnoop_pcm, "ipc_key": self.ipc_key,
                "card_id": self.card_id, "capture_substream": f"pcm{self.capture_device}c/sub{self.subdevice}",
                "producer_substream": f"pcm{self.producer_device}p/sub{self.subdevice}",
                "station_rate": self.station_rate, "chain": list(self.chain)}


def resolve(pcm_name, station_rate, *, resolver=alsa.resolve_dsnoop_slave, card_lookup=alsa.card_directory):
    try:
        cfg = resolver(pcm_name)
        card_id, driver = card_lookup(cfg["hw"]["card"])
    except alsa.ConfigError as e:
        raise SourceTopologyError(str(e)) from e
    if driver != LOOPBACK_DRIVER:
        raise SourceTopologyError(f"dsnoop slave card {card_id!r} is driver {driver!r}, not snd-aloop")
    if cfg["hw"]["device"] not in (0, 1):
        raise SourceTopologyError(f"snd-aloop device {cfg['hw']['device']} is not 0 or 1")
    if station_rate not in (44100, 48000):
        raise SourceTopologyError(f"station rate {station_rate} is not a qualified native Aircheck rate")
    return CaptureSource(pcm=pcm_name, dsnoop_pcm=cfg["dsnoop_pcm"], ipc_key=cfg["ipc_key"], card_id=card_id,
                         capture_device=cfg["hw"]["device"], subdevice=cfg["hw"]["subdevice"],
                         station_rate=int(station_rate), chain=tuple(c["type"] for c in cfg["chain"]))


def observe(source, *, reader=alsa.read_substream):
    """Snapshot of the producer and the dsnoop slave substreams."""
    return {"producer": reader(source.card_id, source.producer_device, source.subdevice, "p"),
            "slave": reader(source.card_id, source.capture_device, source.subdevice, "c")}


def producer_verdict(source, producer):
    if "error" in producer:
        return SOURCE_UNREADABLE
    if producer.get("state") != "RUNNING":
        return SOURCE_NOT_READY
    if producer.get("format") != PRODUCER_FORMAT:
        return FORMAT_UNEXPECTED
    if producer.get("rate") != source.station_rate:
        return RATE_MISMATCH
    if producer.get("channels") != CHANNELS:
        return CHANNELS_MISMATCH
    if (not all(producer.get(k) for k in PRODUCER_ID_FIELDS)
            or producer.get("trigger_time") == "0.000000000"
            or not all(producer.get(k) for k in ("period_size", "buffer_size", "access"))):
        return SOURCE_UNREADABLE
    return READY


def ongoing_verdict(source, producer, previous):
    verdict = producer_verdict(source, producer)
    if verdict != READY:
        return verdict
    if any(producer.get(key) != previous.get(key) for key in PRODUCER_ID_FIELDS + PRODUCER_GEOMETRY):
        return PRODUCER_REPLACED
    return READY


def slave_verdict(source, slave):
    """The dsnoop slave capture substream: closed (we would be first opener,
    which is acceptable ONLY because the producer is RUNNING and snd-aloop then
    constrains the slave to the producer's parameters -- re-verified after
    open) or open with exactly the producer-compatible parameters."""
    if "error" in slave:
        return SOURCE_UNREADABLE
    if slave.get("state") == "closed":
        return READY
    if slave.get("format") != PRODUCER_FORMAT or slave.get("rate") != source.station_rate \
            or slave.get("channels") != CHANNELS:
        return SLAVE_INCOMPATIBLE
    return READY


def pre_open_verdict(source, snapshot):
    v = producer_verdict(source, snapshot["producer"])
    if v != READY:
        return v
    return slave_verdict(source, snapshot["slave"])


def post_open_verdict(source, snapshot, producer_before):
    """After our open: the slave must now be open with producer-compatible
    parameters (if it is not, we were a first opener that pinned it to
    something else), and the producer must still be the same RUNNING stream."""
    v = ongoing_verdict(source, snapshot["producer"], producer_before)
    if v != READY:
        return v
    slave = snapshot["slave"]
    if slave.get("state") == "closed" or "error" in slave:
        return SLAVE_INCOMPATIBLE
    v = slave_verdict(source, slave)
    if v != READY:
        return v
    return READY


def producer_params(producer):
    return {k: producer.get(k) for k in ("state",) + PRODUCER_GEOMETRY + PRODUCER_ID_FIELDS}
