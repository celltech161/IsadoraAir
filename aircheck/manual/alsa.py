"""Minimal ctypes binding to alsa-lib (libasound.so.2) for the independent
Aircheck recorder.

Why ctypes and not arecord / FFmpeg: the recorder needs the capture status
htstamp and avail after every read (sample-position authority, AD-18), exact
granted-geometry verification, and immediate release of the handle. arecord and
FFmpeg's ALSA input expose none of these. libasound2 is already a base
dependency of the station's ALSA stack, so no new dependency is introduced.

Ownership rules:
  * A PCM object is owned by exactly one thread (the capture thread). It is
    not thread-safe and is never shared.
  * Every allocation (hw/sw params, status) is freed; close() is idempotent
    and is called on every exit path.
  * Every libasound return code is checked; a negative code raises AlsaError
    carrying the negated errno so callers can classify it (EPIPE, ENODEV ...).

Nothing in this module opens a PCM implicitly. resolve_config() reads the
ALSA configuration tree only; it never opens a device.
"""
import ctypes
import ctypes.util
import errno
import os
import re
import time

_lib = None


def lib():
    """Load libasound lazily so importing this module never touches ALSA."""
    global _lib
    if _lib is None:
        _lib = ctypes.CDLL("libasound.so.2", use_errno=True)
        _declare(_lib)
    return _lib


STREAM_PLAYBACK, STREAM_CAPTURE = 0, 1
MODE_NONBLOCK = 0x1
MODE_NO_AUTO_RESAMPLE = 0x00010000
MODE_NO_AUTO_CHANNELS = 0x00020000
ACCESS_RW_INTERLEAVED = 3
FORMATS = {"S16_LE": 2, "S32_LE": 10, "FLOAT_LE": 14}
FORMAT_NAMES = {v: k for k, v in FORMATS.items()}
SAMPLE_BYTES = {"S16_LE": 2, "S32_LE": 4, "FLOAT_LE": 4}
TSTAMP_ENABLE = 1
TSTAMP_TYPE_MONOTONIC = 1
STATES = ["OPEN", "SETUP", "PREPARED", "RUNNING", "XRUN", "DRAINING", "PAUSED", "SUSPENDED", "DISCONNECTED"]
CONFIG_TYPE_INTEGER, CONFIG_TYPE_INTEGER64, CONFIG_TYPE_REAL, CONFIG_TYPE_STRING, CONFIG_TYPE_POINTER = 0, 1, 2, 3, 4
CONFIG_TYPE_COMPOUND = 1024

_vp = ctypes.c_void_p
_ul = ctypes.c_ulong
_sl = ctypes.c_long


class _Timespec(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]


_SIGNATURES = {
    "snd_strerror": (ctypes.c_char_p, [ctypes.c_int]),
    "snd_pcm_open": (ctypes.c_int, [ctypes.POINTER(_vp), ctypes.c_char_p, ctypes.c_int, ctypes.c_int]),
    "snd_pcm_close": (ctypes.c_int, [_vp]),
    "snd_pcm_hw_params_malloc": (ctypes.c_int, [ctypes.POINTER(_vp)]),
    "snd_pcm_hw_params_free": (None, [_vp]),
    "snd_pcm_hw_params_any": (ctypes.c_int, [_vp, _vp]),
    "snd_pcm_hw_params_set_access": (ctypes.c_int, [_vp, _vp, ctypes.c_int]),
    "snd_pcm_hw_params_set_format": (ctypes.c_int, [_vp, _vp, ctypes.c_int]),
    "snd_pcm_hw_params_set_channels": (ctypes.c_int, [_vp, _vp, ctypes.c_uint]),
    "snd_pcm_hw_params_set_rate_resample": (ctypes.c_int, [_vp, _vp, ctypes.c_uint]),
    "snd_pcm_hw_params_set_rate": (ctypes.c_int, [_vp, _vp, ctypes.c_uint, ctypes.c_int]),
    "snd_pcm_hw_params_set_period_size_near": (ctypes.c_int, [_vp, _vp, ctypes.POINTER(_ul),
                                                              ctypes.POINTER(ctypes.c_int)]),
    "snd_pcm_hw_params_set_buffer_size_near": (ctypes.c_int, [_vp, _vp, ctypes.POINTER(_ul)]),
    "snd_pcm_hw_params": (ctypes.c_int, [_vp, _vp]),
    "snd_pcm_hw_params_get_rate": (ctypes.c_int, [_vp, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_int)]),
    "snd_pcm_hw_params_get_channels": (ctypes.c_int, [_vp, ctypes.POINTER(ctypes.c_uint)]),
    "snd_pcm_hw_params_get_period_size": (ctypes.c_int, [_vp, ctypes.POINTER(_ul), ctypes.POINTER(ctypes.c_int)]),
    "snd_pcm_hw_params_get_buffer_size": (ctypes.c_int, [_vp, ctypes.POINTER(_ul)]),
    "snd_pcm_hw_params_get_format": (ctypes.c_int, [_vp, ctypes.POINTER(ctypes.c_int)]),
    "snd_pcm_sw_params_malloc": (ctypes.c_int, [ctypes.POINTER(_vp)]),
    "snd_pcm_sw_params_free": (None, [_vp]),
    "snd_pcm_sw_params_current": (ctypes.c_int, [_vp, _vp]),
    "snd_pcm_sw_params_set_tstamp_mode": (ctypes.c_int, [_vp, _vp, ctypes.c_int]),
    "snd_pcm_sw_params_set_tstamp_type": (ctypes.c_int, [_vp, _vp, ctypes.c_int]),
    "snd_pcm_sw_params_set_avail_min": (ctypes.c_int, [_vp, _vp, _ul]),
    "snd_pcm_sw_params": (ctypes.c_int, [_vp, _vp]),
    "snd_pcm_readi": (_sl, [_vp, _vp, _ul]),
    "snd_pcm_writei": (_sl, [_vp, _vp, _ul]),
    "snd_pcm_wait": (ctypes.c_int, [_vp, ctypes.c_int]),
    "snd_pcm_prepare": (ctypes.c_int, [_vp]),
    "snd_pcm_start": (ctypes.c_int, [_vp]),
    "snd_pcm_status_malloc": (ctypes.c_int, [ctypes.POINTER(_vp)]),
    "snd_pcm_status_free": (None, [_vp]),
    "snd_pcm_status": (ctypes.c_int, [_vp, _vp]),
    "snd_pcm_status_get_state": (ctypes.c_int, [_vp]),
    "snd_pcm_status_get_htstamp": (None, [_vp, ctypes.POINTER(_Timespec)]),
    "snd_pcm_status_get_trigger_htstamp": (None, [_vp, ctypes.POINTER(_Timespec)]),
    "snd_pcm_status_get_avail": (_ul, [_vp]),
    "snd_pcm_status_get_delay": (_sl, [_vp]),
    "snd_config_update_ref": (ctypes.c_int, [ctypes.POINTER(_vp)]),
    "snd_config_unref": (None, [_vp]),
    "snd_config_search": (ctypes.c_int, [_vp, ctypes.c_char_p, ctypes.POINTER(_vp)]),
    "snd_config_get_type": (ctypes.c_int, [_vp]),
    "snd_config_get_string": (ctypes.c_int, [_vp, ctypes.POINTER(ctypes.c_char_p)]),
    "snd_config_get_integer": (ctypes.c_int, [_vp, ctypes.POINTER(_sl)]),
}


def _declare(handle):
    for name, (res, args) in _SIGNATURES.items():
        f = getattr(handle, name)
        f.restype = res
        f.argtypes = args


class AlsaError(Exception):
    """A negative libasound return code. `.errno` is the positive errno."""

    def __init__(self, where, rc):
        self.where, self.rc, self.errno = where, rc, -rc
        try:
            text = lib().snd_strerror(rc).decode(errors="replace")
        except Exception:  # pragma: no cover - strerror itself failing
            text = os.strerror(-rc) if rc < 0 else str(rc)
        super().__init__(f"{where}: {text} ({rc})")


def _ck(where, rc):
    if rc < 0:
        raise AlsaError(where, rc)
    return rc


def _ts_ns(t):
    return t.tv_sec * 1_000_000_000 + t.tv_nsec


class CapturePCM:
    """An opened, configured and verified interleaved capture PCM.

    Construction opens the device and negotiates exactly the requested
    parameters with resampling disabled. It does NOT judge whether the granted
    parameters are acceptable; the caller compares `granted` with `requested`
    and must close() on any mismatch (the readiness gate does this at once).
    """

    def __init__(self, device, fmt, rate, channels, period, buffer, nonblock=True):
        if fmt not in FORMATS:
            raise ValueError(f"unsupported sample format {fmt}")
        L = lib()
        self.device, self.fmt, self.rate, self.channels = device, fmt, rate, channels
        self.frame_bytes = SAMPLE_BYTES[fmt] * channels
        self.requested = {"format": fmt, "rate": rate, "channels": channels, "period": period, "buffer": buffer}
        self._h = _vp()
        self._st = _vp()
        self._closed = False
        mode = MODE_NO_AUTO_RESAMPLE | MODE_NO_AUTO_CHANNELS | (MODE_NONBLOCK if nonblock else 0)
        self.open_started_ns = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        _ck("snd_pcm_open", L.snd_pcm_open(ctypes.byref(self._h), device.encode(), STREAM_CAPTURE, mode))
        self.opened_ns = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        hw, sw = _vp(), _vp()
        try:
            _ck("hw_params_malloc", L.snd_pcm_hw_params_malloc(ctypes.byref(hw)))
            _ck("hw_params_any", L.snd_pcm_hw_params_any(self._h, hw))
            _ck("set_access", L.snd_pcm_hw_params_set_access(self._h, hw, ACCESS_RW_INTERLEAVED))
            _ck("set_format", L.snd_pcm_hw_params_set_format(self._h, hw, FORMATS[fmt]))
            _ck("set_channels", L.snd_pcm_hw_params_set_channels(self._h, hw, channels))
            _ck("set_rate_resample", L.snd_pcm_hw_params_set_rate_resample(self._h, hw, 0))
            _ck("set_rate", L.snd_pcm_hw_params_set_rate(self._h, hw, rate, 0))
            p, d = _ul(period), ctypes.c_int(0)
            _ck("set_period_size_near",
                L.snd_pcm_hw_params_set_period_size_near(self._h, hw, ctypes.byref(p), ctypes.byref(d)))
            b = _ul(buffer)
            _ck("set_buffer_size_near", L.snd_pcm_hw_params_set_buffer_size_near(self._h, hw, ctypes.byref(b)))
            _ck("hw_params", L.snd_pcm_hw_params(self._h, hw))
            gr, gc, gp, gb, gf, dd = ctypes.c_uint(), ctypes.c_uint(), _ul(), _ul(), ctypes.c_int(), ctypes.c_int()
            _ck("get_rate", L.snd_pcm_hw_params_get_rate(hw, ctypes.byref(gr), ctypes.byref(dd)))
            _ck("get_channels", L.snd_pcm_hw_params_get_channels(hw, ctypes.byref(gc)))
            _ck("get_period_size", L.snd_pcm_hw_params_get_period_size(hw, ctypes.byref(gp), ctypes.byref(dd)))
            _ck("get_buffer_size", L.snd_pcm_hw_params_get_buffer_size(hw, ctypes.byref(gb)))
            _ck("get_format", L.snd_pcm_hw_params_get_format(hw, ctypes.byref(gf)))
            self.granted = {"format": FORMAT_NAMES.get(gf.value, str(gf.value)), "rate": gr.value,
                            "channels": gc.value, "period": gp.value, "buffer": gb.value}
            _ck("sw_params_malloc", L.snd_pcm_sw_params_malloc(ctypes.byref(sw)))
            _ck("sw_params_current", L.snd_pcm_sw_params_current(self._h, sw))
            _ck("set_tstamp_mode", L.snd_pcm_sw_params_set_tstamp_mode(self._h, sw, TSTAMP_ENABLE))
            _ck("set_tstamp_type", L.snd_pcm_sw_params_set_tstamp_type(self._h, sw, TSTAMP_TYPE_MONOTONIC))
            _ck("set_avail_min", L.snd_pcm_sw_params_set_avail_min(self._h, sw, gp.value))
            _ck("sw_params", L.snd_pcm_sw_params(self._h, sw))
            _ck("status_malloc", L.snd_pcm_status_malloc(ctypes.byref(self._st)))
        except BaseException:
            self.close()
            raise
        finally:
            if hw:
                L.snd_pcm_hw_params_free(hw)
            if sw:
                L.snd_pcm_sw_params_free(sw)
        self._buf = None

    @property
    def geometry_matches(self):
        return self.granted == self.requested

    def start(self):
        _ck("snd_pcm_start", lib().snd_pcm_start(self._h))

    def wait(self, timeout_ms):
        """1 = frames available, 0 = timeout. Negative codes raise AlsaError."""
        return _ck("snd_pcm_wait", lib().snd_pcm_wait(self._h, int(timeout_ms)))

    def read_into(self, max_frames):
        """Non-blocking read of up to max_frames. Returns (bytes, frames) with
        frames >= 0 (0 when nothing was available). -EPIPE (overrun) and every
        other negative code raise AlsaError; the caller classifies them."""
        need = max_frames * self.frame_bytes
        if self._buf is None or len(self._buf) < need:
            self._buf = ctypes.create_string_buffer(need)
        n = lib().snd_pcm_readi(self._h, self._buf, max_frames)
        if n == -errno.EAGAIN:
            return b"", 0
        _ck("snd_pcm_readi", n)
        return self._buf.raw[: n * self.frame_bytes], n

    def recover_overrun(self):
        _ck("snd_pcm_prepare", lib().snd_pcm_prepare(self._h))
        self.start()

    def status(self):
        L = lib()
        _ck("snd_pcm_status", L.snd_pcm_status(self._h, self._st))
        ht, trig = _Timespec(), _Timespec()
        L.snd_pcm_status_get_htstamp(self._st, ctypes.byref(ht))
        L.snd_pcm_status_get_trigger_htstamp(self._st, ctypes.byref(trig))
        state = L.snd_pcm_status_get_state(self._st)
        return {"state": STATES[state] if 0 <= state < len(STATES) else str(state),
                "htstamp_ns": _ts_ns(ht), "trigger_ns": _ts_ns(trig),
                "avail": int(L.snd_pcm_status_get_avail(self._st)),
                "delay": int(L.snd_pcm_status_get_delay(self._st))}

    def close(self):
        """Idempotent. Returns the monotonic ns at which the handle was released."""
        if self._closed:
            if getattr(self, "close_error", None) is not None:
                raise self.close_error
            return getattr(self, "closed_ns", None)
        self._closed = True
        L = lib()
        if self._st:
            L.snd_pcm_status_free(self._st)
            self._st = _vp()
        if self._h:
            rc = L.snd_pcm_close(self._h)
            self._h = _vp()
            if rc < 0:
                self.close_error = AlsaError("snd_pcm_close", rc)
                raise self.close_error
        self.closed_ns = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        return self.closed_ns


# ---------------------------------------------------------------- config tree

class ConfigError(Exception):
    pass


class NotSharedCapture(ConfigError):
    """The definition resolved completely and ends in a terminal PCM type that is not a dsnoop capture
    (direct hardware, null, a file, a sound server). Anything this resolver cannot follow stays a plain
    ConfigError, because an unresolved definition proves nothing about what it opens."""


UNRELATED_TERMINAL_TYPES = frozenset({"hw", "null", "file", "pulse", "jack"})


_HW_ARG = re.compile(r"^hw:(.*)$")


def _cfg_child(L, node, key):
    out = _vp()
    if L.snd_config_search(node, key.encode(), ctypes.byref(out)) < 0:
        return None
    return out


def _cfg_scalar(L, node):
    t = L.snd_config_get_type(node)
    if t == CONFIG_TYPE_STRING:
        s = ctypes.c_char_p()
        _ck("snd_config_get_string", L.snd_config_get_string(node, ctypes.byref(s)))
        return s.value.decode()
    if t in (CONFIG_TYPE_INTEGER, CONFIG_TYPE_INTEGER64):
        v = _sl()
        _ck("snd_config_get_integer", L.snd_config_get_integer(node, ctypes.byref(v)))
        return int(v.value)
    if t == CONFIG_TYPE_COMPOUND:
        return node
    raise ConfigError(f"unsupported ALSA config node type {t}")


def parse_hw_reference(text):
    """'hw:Loopback_1,1,0' or 'hw:CARD=Loopback_1,DEV=1,SUBDEV=0' -> dict, else None."""
    m = _HW_ARG.match(text.strip())
    if not m:
        return None
    parts = [p.strip() for p in m.group(1).split(",") if p.strip()]
    keys = ["card", "device", "subdevice"]
    out = {}
    for i, p in enumerate(parts):
        if "=" in p:
            k, v = p.split("=", 1)
            k = {"CARD": "card", "DEV": "device", "SUBDEV": "subdevice"}.get(k.strip().upper())
            if k is None:
                return None
            out[k] = v.strip()
        elif i < 3:
            out[keys[i]] = p
        else:
            return None
    if "card" not in out:
        return None
    out.setdefault("device", "0")
    out.setdefault("subdevice", "0")
    try:
        out["device"] = int(out["device"])
        out["subdevice"] = int(out["subdevice"])
    except ValueError:
        return None
    return out


def resolve_dsnoop_slave(pcm_name):
    """Resolve <pcm_name> -> (plug) -> dsnoop -> hw slave from libasound's own
    configuration tree. Returns a dict with the chain and the hw slave. Raises
    ConfigError for any topology other than [plug ->] dsnoop -> hw: the
    recorder refuses unsupported topologies instead of guessing.

    A plug's ``slave.pcm`` may name a PCM or define one inline, and a dsnoop
    may likewise name or define its hw slave inline; both spellings reach the
    same substream and resolve identically. NotSharedCapture (a ConfigError)
    is raised only for a terminal type that is conclusively not a dsnoop."""
    L = lib()
    top = _vp()
    _ck("snd_config_update_ref", L.snd_config_update_ref(ctypes.byref(top)))
    try:
        chain = []
        name = pcm_name
        node = None
        for _depth in range(4):
            if node is None:
                node = _cfg_child(L, top, f"pcm.{name}")
                if node is None:
                    raise ConfigError(f"pcm.{name} is not defined")
            tnode = _cfg_child(L, node, "type")
            typ = _cfg_scalar(L, tnode) if tnode is not None else None
            chain.append({"pcm": name, "type": typ})
            if typ == "plug":
                sp = _cfg_child(L, node, "slave.pcm")
                if sp is None:
                    raise ConfigError(f"pcm.{name}: plug has no slave.pcm")
                kind = L.snd_config_get_type(sp)
                if kind == CONFIG_TYPE_STRING:
                    name, node = _cfg_scalar(L, sp), None
                elif kind == CONFIG_TYPE_COMPOUND:
                    name, node = f"{name}.slave.pcm", sp
                else:
                    raise ConfigError(f"pcm.{name}: plug slave.pcm must name or define a PCM")
                continue
            if typ == "dsnoop":
                sp = _cfg_child(L, node, "slave.pcm")
                if sp is None:
                    raise ConfigError(f"pcm.{name}: dsnoop has no slave.pcm")
                if L.snd_config_get_type(sp) == CONFIG_TYPE_STRING:
                    hw = parse_hw_reference(_cfg_scalar(L, sp))
                else:
                    t = _cfg_child(L, sp, "type")
                    if t is None or _cfg_scalar(L, t) != "hw":
                        raise ConfigError(f"pcm.{name}: dsnoop slave is not a hw PCM")
                    hw = {"card": str(_cfg_scalar(L, _cfg_child(L, sp, "card"))),
                          "device": int(_cfg_scalar(L, _cfg_child(L, sp, "device")) or 0)
                          if _cfg_child(L, sp, "device") is not None else 0,
                          "subdevice": int(_cfg_scalar(L, _cfg_child(L, sp, "subdevice")) or 0)
                          if _cfg_child(L, sp, "subdevice") is not None else 0}
                if hw is None:
                    raise ConfigError(f"pcm.{name}: dsnoop slave.pcm is not a hw reference")
                ipc = _cfg_child(L, node, "ipc_key")
                slave_hints = {}
                for k in ("rate", "format", "channels", "period_size", "buffer_size"):
                    n = _cfg_child(L, node, f"slave.{k}")
                    if n is not None:
                        slave_hints[k] = _cfg_scalar(L, n)
                return {"chain": chain, "dsnoop_pcm": name, "hw": hw,
                        "ipc_key": _cfg_scalar(L, ipc) if ipc is not None else None,
                        "slave_hints": slave_hints}
            if typ in UNRELATED_TERMINAL_TYPES:
                raise NotSharedCapture(f"pcm.{name}: type {typ!r} is not a dsnoop capture")
            raise ConfigError(f"pcm.{name}: unsupported type {typ!r} (expected plug or dsnoop)")
        raise ConfigError(f"pcm.{pcm_name}: chain too deep")
    finally:
        L.snd_config_unref(top)


# ---------------------------------------------------------------- /proc views

def card_ids():
    """{index: (id, driver)} from /proc/asound/cards, without opening anything."""
    out = {}
    with open("/proc/asound/cards") as f:
        lines = f.read().splitlines()
    for line in lines:
        m = re.match(r"^\s*(\d+)\s+\[([^\]]+?)\s*\]:\s*(\S+)", line)
        if m:
            out[int(m.group(1))] = (m.group(2).strip(), m.group(3).strip())
    return out


def card_directory(card):
    """Map a card id or index to its /proc/asound directory name and driver."""
    ids = card_ids()
    if str(card).isdigit():
        idx = int(card)
        if idx not in ids:
            raise ConfigError(f"ALSA card {card} not present")
        return ids[idx][0], ids[idx][1]
    for _idx, (cid, drv) in ids.items():
        if cid == card:
            return cid, drv
    raise ConfigError(f"ALSA card {card!r} not present")


def read_substream(card_id, device, subdevice, direction, proc_root="/proc/asound"):
    """Read /proc/asound/<card>/pcm<dev><p|c>/sub<n>/{status,hw_params} without
    opening the PCM. Never raises for a missing file: returns {'error': ...}."""
    base = f"{proc_root}/{card_id}/pcm{device}{direction}/sub{subdevice}"
    out = {"path": base}
    try:
        with open(base + "/status") as f:
            st = f.read()
        with open(base + "/hw_params") as f:
            hp = f.read()
        if direction == "p":
            with open(base + "/status") as f:
                after = f.read()
    except OSError as e:
        out["error"] = f"{type(e).__name__}: {e.strerror or e}"
        return out
    out.update(_substream_status(st))
    if direction == "p" and out != {"path": base, **_substream_status(after)}:
        out["error"] = "playback status changed while reading its parameters"
        return out
    if direction == "p" and out["state"] == "RUNNING" and out.get("owner_pid"):
        try:
            with open(f"/proc/{out['owner_pid']}/stat") as f:
                out["owner_start_ticks"] = int(f.read().rsplit(")", 1)[1].split()[19])
        except (OSError, ValueError, IndexError):
            out["error"] = "playback owner vanished or its start time is unreadable"
    if hp.strip() != "closed":
        for line in hp.splitlines():
            k, _, v = line.partition(":")
            k, v = k.strip(), v.strip()
            if k == "rate":
                out["rate"] = int(v.split()[0])
            elif k in ("period_size", "buffer_size", "channels"):
                out[k] = int(v)
            elif k in ("format", "access", "subformat"):
                out[k] = v
    return out


def _substream_status(text):
    if text.strip() == "closed":
        return {"state": "closed"}
    out = {}
    for key in ("state", "owner_pid", "trigger_time"):
        match = re.search(rf"^{key}\s*:\s*(\S+)", text, re.M)
        if match:
            out[key] = match[1]
    out.setdefault("state", "unknown")
    if out.get("owner_pid", "").isdigit():
        out["owner_pid"] = int(out["owner_pid"])
    else:
        out.pop("owner_pid", None)
    return out
