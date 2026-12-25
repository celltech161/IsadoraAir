"""After an operator changed the tags inside a Track's file (Track Detail's Save): let the waveform, its cue points, an
approval and an acceptance go on, if the audio is proven to be the same (docs/CUE_MARKERS.md).

Every waveform names the exact file it was measured on, and writing tags makes another file of it. The audio is therefore
decoded once more, from the file as it is now, and compared with the audio the waveform was measured on. Only if they are
equal is the same waveform bound to the new file: nothing is measured, no cue point is calculated and no marker revision
changes. In every other case the ordinary background analysis decides, as after any change of a file."""
from __future__ import annotations

import logging
import os

from library.services import audio_identity, media_integrity, waveform_cache

logger = logging.getLogger(__name__)

#: The operator waits for the answer. A song takes some tenths of a second; what takes longer goes to the analyzer.
TIMEOUT_SECONDS = 6.0
MAX_AUDIO_SECONDS = 3600
UNCHANGED, VERIFIED, REANALYZING, UNVERIFIED = "unchanged", "verified", "reanalyzing", "unverified"


class Edit:
    """Around the writing of tags::

        edit = Edit(track)                        # before; reads the waveform file
        with <the file's editing fence>:
            edit.begin()
            ... write ...
            edit.end()                            # also after an error: some of it may have been written
        outcome = edit.settle(user)               # outside the fence, since it decodes; never raises"""

    def __init__(self, track):
        self.track, self.before, self.after = track, None, None
        try:
            verdict = waveform_cache.validate(track)
            self.payload = verdict.payload if verdict.measurable else None
        except Exception:
            logger.exception("the waveform of track %s could not be read before a tag edit", track.pk)
            self.payload = None

    def begin(self):
        self.before = audio_identity.stat_source(self.track.filepath)

    def end(self):
        self.after = audio_identity.stat_source(self.track.filepath)

    def settle(self, user) -> str:
        if self.after is None or audio_identity.same_witness(self.before, self.after):
            return UNCHANGED
        if self.payload is None or not audio_identity.same_witness(self.payload["source"], self.before):
            return UNVERIFIED                                # as it was before the edit: nothing to carry over
        try:
            why = self._carry_over()
        except Exception as exc:
            why = f"{type(exc).__name__}: {exc}"
        if not why:
            return VERIFIED
        logger.warning("the waveform of track %s was not carried over a tag edit; analysis requested: %s", self.track.pk, why)
        try:
            self._request(user)
        except Exception:                                    # the tags are written whatever happens here
            logger.exception("no analysis could be requested for track %s after a tag edit", self.track.pk)
            return UNVERIFIED
        return REANALYZING

    def _carry_over(self) -> str:
        """Empty if the waveform is verified for the edited file, else why not."""
        from django.conf import settings
        known, wave_dir = self.payload["audio_identity"], getattr(settings, "WAVEFORMS_DIR", "/srv/isadoraair/waveforms")
        if waveform_cache.canonical_path(wave_dir, self.track.pk) != waveform_cache.Path(self.track.waveform_path):
            return "its waveform is not in the usual place"
        if known["frames"] / known["sample_rate"] > MAX_AUDIO_SECONDS:
            return "it is too long to compare at once"
        payload = {**self.payload, "source": self.after}
        fd = os.open(self.after["path"], os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            if not self._is_the_edited(fd):
                return "the file changed again"
            if known["algorithm"] == audio_identity.RANGE_ALGORITHM:
                why = self._range(payload, known)
            else:
                same = audio_identity.same_audio(known, audio_identity.compute_fd(fd, timeout=TIMEOUT_SECONDS))
                why = "" if same else "the audio is not the same"
            if not why and not self._is_the_edited(fd):
                why = "the file changed again"
            if not why:
                self._flac_table(payload, fd)
        finally:
            os.close(fd)
        if not why:
            waveform_cache.promote(self.track.pk, payload, wave_dir, expected_source=self.after)
        return why

    def _is_the_edited(self, fd) -> bool:
        return audio_identity.same_witness(self.after, audio_identity.stat_source_fd(fd, self.after["path"]))

    def _range(self, payload, known) -> str:
        """Audio that was only verified inside its file: the whole inspection again, since tags are what it is about."""
        report = media_integrity.inspect(self.after["path"], timeout=TIMEOUT_SECONDS, witness=self.after)
        found = report.identity or {}
        if report.status != media_integrity.INSPECTED or report.method != media_integrity.STRICT_RANGE:
            return "the audio range could not be verified again"
        if any(found.get(name) != known[name] for name in ("sha256", "sample_rate", "frames")):
            return "the audio is not the same"
        payload["verification"] = {
            "method": report.method, "completeness": report.completeness, "inspector": media_integrity.INSPECTOR,
            "findings": sorted(report.codes), "range": dict(report.audio_range)}
        return waveform_cache.range_problem(payload)

    @staticmethod
    def _flac_table(payload, fd):
        """What was found about a FLAC's own checksum and length stays true only while the FLAC states the same."""
        from library.services import media_structure, native_flac
        table = payload.get(native_flac.KEY)
        if table is None:
            return
        stated = media_structure.streaminfo(fd) or {}
        if not isinstance(table, dict) or (stated.get("md5", ""), stated.get("total_samples", 0)) != (
                table.get("stated_md5"), table.get("stated_samples")):
            payload.pop(native_flac.KEY)

    def _request(self, user):
        from library.models import TrackAnalysisJob
        from library.services import analysis_jobs
        waiting = TrackAnalysisJob.objects.filter(track_id=self.track.pk, state__in=(
            TrackAnalysisJob.State.PENDING, TrackAnalysisJob.State.RETRY)).exists()
        if not waiting:                                      # one that runs may have opened the file before the edit
            analysis_jobs.request_by_operator(self.track, user)


#: Track field -> the easy tag name it is written to.
TAG_FIELDS = {
    "title": "title",
    "artist": "artist",
    "album": "album",
    "genre": "genre",
    "composer": "composer",
    "publisher": "organization",
    "comments": "comment",
}


def write_tags(filepath, values):
    """Write the fields that have a value; returns ``(written, skipped)``. Other tags and artwork stay."""
    import mutagen

    audio = mutagen.File(str(filepath), easy=True)
    if audio is None:
        raise ValueError("Unrecognized or unreadable audio file")

    # The file is rewritten only when a tag actually differs.  Saving identical tags still rewrites the container
    # (padding, block order), changing the file's bytes -- and its hash -- for nothing, which Track Detail's Save
    # did on every cue-point edit; a file that is not touched cannot disagree with anything recorded about it.
    written, skipped, changed = [], [], False

    def put(field, key, value):
        nonlocal changed
        try:
            if _tag_values(audio, key) != [value]:
                audio[key] = value
                changed = True
            written.append(field)
        except Exception:
            skipped.append(field)

    for field, key in TAG_FIELDS.items():
        value = values.get(field)
        if value:
            put(field, key, str(value))
    year = values.get("year")
    if year:
        put("year", "date", str(year))

    if changed:
        audio.save()
    return written, skipped


def _tag_values(audio, key):
    """The stored values of an easy tag as a list, [] when it has none (or the format has no tags)."""
    try:
        return [str(v) for v in (audio.get(key) or [])]
    except Exception:
        return []
