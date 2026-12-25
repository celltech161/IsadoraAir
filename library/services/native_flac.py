"""FLAC's own checksum and sample count, checked with the samples a D4-P analysis decodes anyway (docs/FLAC_VERIFICATION.md).

STREAMINFO, the header of every FLAC, states how many samples each channel has and the MD5 of all samples: native rate and
channel order, little endian, signed, each in as many whole bytes as the file's precision needs. FFmpeg gives the samples as
32-bit numbers with the file's precision in the upper bits; shifted down again they are what FLAC digested.

**Report only.** Nothing here can refuse or change an analysis: a fault costs the finding, and at most one more decode. The two answers are
independent of each other, of the audio identity, and of readiness to air. ``current`` is the reader for later policy."""
from __future__ import annotations

import hashlib
import logging
import re

logger = logging.getLogger(__name__)

VERSION = 1
KEY = "native_flac"                              # in the waveform cache; earlier releases ignore it
#: Checksum answers.
VERIFIED, MISMATCH = "verified", "mismatch"
#: Sample count answers: what was decoded, compared with what is stated.
MATCHES, SHORTER, LONGER = "matches", "shorter", "longer"
#: Either: the file states none; this analysis could not tell (``reason``); the check itself failed.
UNAVAILABLE, NOT_VERIFIED, FAILED = "unavailable", "not_verified", "failed"
CHECKSUMS = {VERIFIED, MISMATCH, UNAVAILABLE, NOT_VERIFIED, FAILED}
SAMPLES = {MATCHES, SHORTER, LONGER, UNAVAILABLE, NOT_VERIFIED, FAILED}
#: Why something is not verified.
DECODE_PATH, STREAMINFO, PRECISION = "decode_path", "streaminfo", "precision"
_MD5 = re.compile("(?:[0-9a-f]{32})?")


class Check:
    """One analysis of one file. ``wants_output``: the native samples are not in the identity's stream, because that one
    is made stereo 3 dB lower for a mono file; ``add`` then needs an output of the decoder of its own."""

    def __init__(self, fd, stream, single):
        self.checksum, self.reason, self.facts = NOT_VERIFIED, "", {}
        self.digest, self.count, self.rest, self.wants_output = None, 0, b"", False
        try:
            self._begin(fd, stream, single)
        except Exception:
            self._fail()

    def _begin(self, fd, stream, single):
        from library.services import media_structure
        facts = media_structure.streaminfo(fd)
        if not facts or (facts["rate"], facts["channels"]) != (int(stream["sample_rate"]), stream["channels"]):
            self.reason = STREAMINFO                 # none, or not the one that describes the decoded audio
            return
        self.facts = facts
        if not int(facts["md5"], 16):
            self.checksum = UNAVAILABLE
        elif not single:
            self.reason = DECODE_PATH
        elif not 8 <= facts["bits"] <= 32:
            self.reason = PRECISION
        else:
            import numpy
            self.numpy, self.shift, self.width = numpy, 32 - facts["bits"], (facts["bits"] + 7) // 8
            self.digest = hashlib.md5(usedforsecurity=False)
            self.wants_output = facts["channels"] == 1

    def _fail(self):
        self.checksum, self.digest = FAILED, None
        logger.exception("the FLAC checksum could not be checked; the analysis continues without it")

    def give_up(self, exc):
        """The decoder's additional output for ``add`` failed, or may have: no statement about the checksum."""
        self.checksum, self.digest, self.wants_output = FAILED, None, False
        logger.warning("the additional output for the FLAC checksum failed; the analysis continues without it: %s", exc)

    def add(self, chunk):
        """The next native samples, as little-endian 32-bit numbers. Never raises."""
        if self.digest is None:
            return
        try:
            self._add(chunk)
        except Exception:
            self._fail()

    def _add(self, chunk):
        if self.rest:
            chunk = self.rest + chunk
        whole = len(chunk) // 4
        self.rest = bytes(chunk[whole * 4:])
        if not whole:
            return
        numpy, offset = self.numpy, 4 - self.width
        samples = numpy.frombuffer(chunk, "<i4", whole)
        self.count += whole
        if int(numpy.bitwise_or.reduce(samples)) & (1 << self.shift) - 1:
            # Not the file's own samples: no statement about them.
            self.checksum, self.reason, self.digest = NOT_VERIFIED, PRECISION, None
            return
        if self.shift % 8:                           # 12 or 20 bits: FLAC digests the numbers, not their upper bytes
            samples, offset = samples >> self.shift, 0
        # ``width`` bytes of every four.
        self.digest.update(numpy.ndarray(whole, f"V{self.width}", samples, offset, (4,)).tobytes())

    def table(self, identity) -> dict | None:
        """The stored form, bound to the decoded audio. ``identity`` has the frames of the same strict decode."""
        try:
            return self._table(identity)
        except Exception:
            self._fail()
            return None

    def _table(self, identity):
        decoded, stated = identity["frames"], self.facts.get("total_samples")
        found = ""
        if self.digest is not None:
            if self.rest or self.count != decoded * self.facts["channels"]:
                logger.error("the FLAC checksum saw %s samples of %s frames; not used", self.count, decoded)
                self.checksum = FAILED
            else:
                found = self.digest.hexdigest()
                self.checksum = VERIFIED if found == self.facts["md5"] else MISMATCH
        if stated is None:
            samples = FAILED if self.checksum == FAILED else NOT_VERIFIED
        elif not stated:
            samples = UNAVAILABLE
        else:
            samples = MATCHES if decoded == stated else SHORTER if decoded < stated else LONGER
        return {"version": VERSION, "audio_sha256": identity["sha256"], "checksum": self.checksum, "samples": samples,
                "reason": self.reason, "stated_md5": self.facts.get("md5", ""), "decoded_md5": found,
                "stated_samples": stated or 0, "decoded_samples": decoded, "bits": self.facts.get("bits", 0)}


def usable(table, identity) -> bool:
    """Findings of this version about exactly this decoded audio, whose values have their types and agree with each other.
    ``table`` may be anything that JSON can hold."""
    if not isinstance(table, dict) or not isinstance(identity, dict):
        return False
    texts = [table.get(name) for name in ("audio_sha256", "checksum", "samples", "reason", "stated_md5", "decoded_md5")]
    numbers = [table.get(name) for name in ("version", "stated_samples", "decoded_samples", "bits")]
    if any(type(value) is not str for value in texts) or any(type(value) is not int for value in numbers):
        return False                                 # not isinstance: True is no number here
    audio, checksum, samples, reason, stated_md5, decoded_md5 = texts
    version, stated, decoded, bits = numbers
    if (version != VERSION or not audio or audio != identity.get("sha256") or decoded != identity.get("frames")
            or checksum not in CHECKSUMS or samples not in SAMPLES or reason not in ("", *_NOT_VERIFIED)
            or not 0 <= stated < 1 << 36 or not 0 <= bits <= 32 or not all(_MD5.fullmatch(md5) for md5 in (stated_md5, decoded_md5))):
        return False
    if checksum in (VERIFIED, MISMATCH):
        if not stated_md5 or not decoded_md5 or (stated_md5 == decoded_md5) != (checksum == VERIFIED):
            return False
    elif decoded_md5:
        return False
    if samples in (NOT_VERIFIED, FAILED, UNAVAILABLE):
        return not stated
    return stated > 0 and samples == (MATCHES if decoded == stated else SHORTER if decoded < stated else LONGER)


# ------------------------------------------------------------------ reading

def is_flac(track) -> bool:
    return str(track.filepath or "").lower().endswith(".flac")


def current(track, verdict=None) -> dict | None:
    """The findings about the Track's file as it is now, or None: never checked, or the file changed since. Reads the
    waveform cache, unless the caller has its ``verdict``; decodes nothing."""
    from library.services import waveform_cache
    verdict = verdict or waveform_cache.validate(track)
    if not verdict.measurable:
        return None
    table = verdict.payload.get(KEY)
    return table if usable(table, verdict.payload["audio_identity"]) else None


_NOT_VERIFIED = {
    DECODE_PATH: "this kind of FLAC (its channels or sample rate) is decoded in another way.",
    STREAMINFO: "the file's own description of its audio could not be read.",
    PRECISION: "its precision is not supported.",
}


def describe(table) -> list:
    """The two findings in plain words, for Track Detail. Tone is ok, warn or empty."""
    if table is None:
        text = ("Not verified. The file has no findings from an analysis of it as it is now.", "")
        return [{"label": label, "text": text[0], "tone": text[1]} for label in ("Checksum", "Sample count")]
    unknown = ("Not verified: " + _NOT_VERIFIED.get(table.get("reason"), "it was not checked."), "")
    failed = ("Not verified: the check itself failed, which says nothing about the file.", "")
    stated, decoded = (f"{table.get(name) or 0:,}" for name in ("stated_samples", "decoded_samples"))
    checksum = {
        VERIFIED: ("Verified: the decoded audio agrees with the checksum stored in the FLAC.", "ok"),
        MISMATCH: ("Mismatch: the decoded audio does not agree with the checksum stored in the FLAC.", "warn"),
        UNAVAILABLE: ("Unavailable: the FLAC has no stored checksum, which is allowed.", ""),
    }
    samples = {
        MATCHES: (f"Matches: {decoded} samples in each channel, as stated.", "ok"),
        SHORTER: (f"Mismatch: shorter than stated ({decoded} of {stated} samples in each channel).", "warn"),
        LONGER: (f"Mismatch: longer than stated ({decoded} samples in each channel, {stated} stated).", "warn"),
        UNAVAILABLE: ("Unavailable: the FLAC does not state its length, which is allowed.", ""),
    }
    return [{"label": label, "text": text, "tone": tone} for label, (text, tone) in (
        ("Checksum", {**checksum, FAILED: failed}.get(table["checksum"], unknown)),
        ("Sample count", {**samples, FAILED: failed}.get(table["samples"], unknown)))]
