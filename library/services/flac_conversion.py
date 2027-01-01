"""A FLAC in place of a WAV or AIFF (docs/FLAC_CONVERSION.md): of any such Track when it is analyzed (``convert_in_place``),
and as a new Track for ``fix_unknown_artists`` (``convert``).

``media_publication`` does the work of a delivery: a private staged copy, the strict decode and analysis of it, the journal, the
locks, recovery after an interruption. This module adds what is particular here. The staged copy is converted, and must hold
exactly the source's audio, sample for sample, at its own rate, channels and precision. Track, cue points and waveform are
published with it in one transaction. Until that is certain the original is only read.

In place, the Track stays the same one with another file, and the original is removed afterwards. For
``fix_unknown_artists`` the original and its Track stay, no longer ready for air: removing them is an operator's decision,
once the new Track has been listened to.

Both are the analyzer's work and need its lock."""
from __future__ import annotations

import errno
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from django.db import router
from django.utils import timezone
from mutagen.flac import FLAC

from library.models import Artist, MediaReview, Track
from library.services import (analysis_jobs, analyzer_admission, audio_identity, cue_markers, flac_split,
                              library_duplicate_resolution, media_publication, media_remediation, media_review, new_music,
                              source_paths)

TIMEOUT_SECONDS = 1800
#: ffmpeg's name of the source's samples -> what the FLAC encoder needs to keep them. FLAC holds nothing else exactly here.
PRECISION = {"pcm_u8": ("s16", 16), "pcm_s8": ("s16", 16), "pcm_s16le": ("s16", 16), "pcm_s16be": ("s16", 16),
             "pcm_s24le": ("s32", 24), "pcm_s24be": ("s32", 24),
             # Compressed inside a WAV; they decode to 16 bits and hold no more.
             "pcm_mulaw": ("s16", 16), "pcm_alaw": ("s16", 16), "adpcm_ms": ("s16", 16), "adpcm_ima_wav": ("s16", 16)}
#: Beside the operator's own cue points; those the analysis calculates are carried only if an operator locked them.
CARRIED = ("intro_until_seconds", "sweep_start_seconds", "outro_starts_seconds", "hook_in_seconds", "hook_out_seconds",
           "cue_out_seconds")
CALCULATED = ("cue_in_seconds", "next_start_seconds")


class Refused(Exception):
    """Nothing was changed; the text is for the operator. ``code``: as of a failed analysis (``analysis_jobs.CLASSES``)."""

    def __init__(self, message, code="not_convertible"):
        super().__init__(message)
        self.code = code


def _stream(path) -> dict:
    import json
    try:
        said = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                               "stream=codec_name,sample_rate,channels", "-of", "json", str(path)],
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=audio_identity.PROBE_TIMEOUT_SECONDS)
        stream = json.loads(said.stdout or b"{}")["streams"][0]
        return {"codec": stream["codec_name"], "rate": int(stream["sample_rate"]), "channels": int(stream["channels"])}
    except (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError) as exc:
        raise Refused(f"the original cannot be read ({type(exc).__name__})", "unreadable") from exc


def encode(source, target, timeout=TIMEOUT_SECONDS) -> tuple[dict, dict]:
    """Write ``target`` from ``source`` in one strict decode: ``(identity of the audio that was read, its stream)``."""
    stream = _stream(source)
    if stream["codec"] not in PRECISION:
        raise Refused(f"its samples ({stream['codec']}) cannot be kept exactly in a FLAC here; only 16-bit and 24-bit can")
    if stream["channels"] not in (1, 2):
        raise Refused(f"it has {stream['channels']} channels; only mono and stereo are converted")
    layout, bits = PRECISION[stream["codec"]]
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-y", "-i", f"file:{source}",
               "-map", "0:a:0", "-c:a", "flac", "-compression_level", "5", "-sample_fmt", layout,
               "-bits_per_raw_sample", str(bits), f"file:{target}",
               "-map", "0:a:0", "-ac", str(audio_identity.CHANNELS), "-c:a", "pcm_s32le", "-f", audio_identity.SAMPLE_FORMAT,
               "pipe:1"]
    identity, expired = audio_identity.PCMIdentity(stream["rate"]), threading.Event()
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log)
        watchdog = threading.Timer(timeout, lambda: (expired.set(), process.kill()))
        watchdog.start()
        try:
            for chunk in iter(lambda: process.stdout.read(audio_identity.CHUNK_BYTES), b""):
                identity.add(chunk)
            process.wait()
        finally:
            watchdog.cancel()
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
        log.seek(0)
        said = log.read(2000).decode("utf-8", "replace").strip()
    if expired.is_set():
        raise Refused(f"the conversion took longer than {timeout} seconds", "time_limit")
    if process.returncode or said:
        # The target disk is the station's affair, everything else the file's.
        raise Refused(f"the conversion failed: {said.splitlines()[0][:200] if said else process.returncode}",
                      "operational" if process.returncode is not None and process.returncode < 0
                      or os.strerror(errno.ENOSPC) in said else "unreadable")
    try:
        found = flac_split.streaminfo(target)
        measured = identity.finish()
    except (flac_split.Unusable, audio_identity.IdentityUnavailable) as exc:
        raise Refused(f"the conversion gave no audio: {exc}", "no_audio") from exc
    if (found["sample_rate"], found["channels"], found["bits"]) != (stream["rate"], stream["channels"], bits):
        raise Refused("the FLAC does not have the original's sample rate, channels and precision")
    return measured, found


def _tags(path, track, artist, title) -> None:
    """What the station knows about the Track, over what the original's own tags said."""
    audio = FLAC(str(path))
    for name, value in (("artist", artist), ("title", title), ("album", track.album and track.album.title),
                        ("genre", track.genre and track.genre.name), ("date", track.year),
                        ("tracknumber", track.track_number), ("discnumber", track.disc_number), ("composer", track.composer),
                        ("isrc", track.isrc)):
        if value:
            audio[name] = str(value)
    audio.save()


class _Converted:
    """What ``media_publication`` asks of the owner of a destination (``swap_audio``)."""
    operation = original = None
    EDITS = ("title", "artist_id", "category_id", "cue_marker_revision")
    code = "operational"                 # why ``authorize`` refused

    def __init__(self, track, artist, title):
        self.track, self.artist, self.title = track, artist, title
        self.source = audio_identity.stat_source(track.filepath)
        self.identity = self.stream = self.new = None

    @staticmethod
    def busy(track) -> str:
        """Why the Track's file may be in use on the air, where that matters."""
        return ""

    def edit(self, staged) -> None:
        """``staged`` is a copy of the original under the FLAC's name."""
        original = staged.with_name("original" + Path(self.track.filepath).suffix.lower())
        staged.rename(original)
        self.identity, self.stream = encode(original, staged)
        original.unlink()
        _tags(staged, self.track, self.artist, self.title)

    def authorize(self, prepared) -> None:
        def refuse(why, code="source_changed"):
            self.code = code
            raise media_publication.PublicationFailed("changed", why, path=prepared.dest)
        if prepared.prior is not None or prepared.prior_track_id is not None:
            refuse("a file or Track with the FLAC's name exists already", "conversion_blocked")
        source_paths.acquire(self.track.filepath, router.db_for_write(Track), timeout_ms=source_paths.REGISTRATION_LOCK_TIMEOUT_MS)
        now = Track.objects.select_for_update(of=("self",)).filter(pk=self.track.pk).first()
        if now is None or now.filepath != self.track.filepath:
            refuse("the original's Track was moved or deleted")
        if any(getattr(now, name) != getattr(self.track, name) for name in self.EDITS):
            refuse("the original's Track was edited meanwhile")
        if not audio_identity.same_witness(self.source, audio_identity.stat_source(now.filepath)):
            refuse("the original file changed meanwhile")
        if why := self.why_not(now):
            refuse(why, "publication_pending")
        if why := self.busy(now):
            refuse(why, "on_air")
        if not audio_identity.same_audio(self.identity, prepared.identity):
            refuse("the FLAC does not hold exactly the original's audio", "operational")

    def publish(self, program="") -> None:
        analyzer_admission.require()
        source = Path(self.track.filepath)
        if self.source is None:
            raise Refused("the original file is missing", "missing_file")
        try:
            # The staged copy and the FLAC exist together for a moment, and the FLAC stays.
            if shutil.disk_usage(source.parent).free < 2 * self.source["size"] + (64 << 20):
                raise Refused("there is not enough free space to convert it", "operational")
            media_publication.publish([(source, source.with_suffix(".flac"))], program, swap=self)
        except media_publication.PublicationFailed as exc:
            raise Refused(str(exc), {"changed": self.code, "configuration": "not_convertible", "recovery": "publication_pending",
                                     "validation": "unreadable"}.get(exc.code, "operational")) from exc
        except OSError as exc:
            raise Refused(f"storage: {exc.strerror or exc}", "operational") from exc


class _InPlace(_Converted):
    """The Track itself gets the FLAC. Its id, readiness, holds, approved cue points and everything that refers to it stay."""
    beside = True

    def __init__(self, track, analyze, parameters):
        super().__init__(track, track.artist.name if track.artist_id else "", track.title)
        self.analyze, self.parameters = analyze, parameters
        self.converts = {"track_id": track.pk, "path": track.filepath, "witness": self.source}
        self.outcome = self.accepted = None

    @staticmethod
    def why_not(track) -> str:
        return "a repair, replacement or split of this Track is not finished" if media_remediation._open(track.pk) else ""

    @staticmethod
    def busy(track) -> str:
        """The original is deleted, and a deck that has it opens it again after a seek. If the engine's state is unknown, a
        Track that was never analyzed or approved cannot be on the air."""
        why = media_remediation.loaded(track)
        if why and track.next_start_seconds is None and not track.ready2air \
                and library_duplicate_resolution._engine_state()[0] is None:
            return ""
        return why

    def authorize(self, prepared) -> None:
        super().authorize(prepared)
        review = media_review.current(self.track.pk)
        if review is not None and review.decision == MediaReview.Decision.ACCEPTED \
                and media_review.still_applies(review, self.track, self.source):
            self.accepted = review

    def register(self, prepared):
        track = self.track
        asked = Track.objects.values_list("analysis_requested_at", flat=True).get(pk=track.pk)
        Track.objects.filter(pk=track.pk).update(
            filepath=str(prepared.dest), filename=prepared.dest.name, format="flac", bit_depth=self.stream["bits"])
        self.outcome = self.analyze((track.pk, str(prepared.dest), prepared.dest.name, track.duration_seconds, track.title,
                                     self.artist, track.related_artists), prepared)
        if not self.outcome:
            self.code = self.outcome.code or "operational"
            raise media_publication.PublicationFailed(
                "changed", f"its analysis could not be saved: {self.outcome.waveform_error or self.outcome.reason}", path=prepared.dest)
        if asked != track.analysis_requested_at:         # meanwhile, so this analysis may not be the answer
            Track.objects.filter(pk=track.pk).update(analysis_requested_at=asked)
        if self.accepted is not None:                    # it was about this audio, which is still the same
            MediaReview.objects.filter(pk=self.accepted.pk, current=True).update(verified_source=self.outcome.source)
        return Track.objects.get(pk=track.pk), False


class _NewTrack(_Converted):
    """For ``fix_unknown_artists``: a new Track beside the original's."""
    EDITS = (*_Converted.EDITS, "ready2air")

    @staticmethod
    def why_not(track) -> str:
        return _why_not(track)

    def register(self, prepared):
        from library.services.track_split import _analyze
        track = self.track
        artist, _ = Artist.get_or_create_ci(self.artist)
        copied = {name: getattr(track, name) for name in (
            "album_id", "genre_id", "year", "track_number", "disc_number", "isrc", "composer", "publisher", "record_label", "comments",
            "category_id", "rotation_weight", "energy", "vocal_type", "end_type", "ready2air")}
        new = Track.objects.create(
            filepath=str(prepared.dest), filename=prepared.dest.name, format="flac", title=self.title, artist=artist,
            duration_seconds=prepared.times[-1], sample_rate=self.stream["sample_rate"], channels=self.stream["channels"],
            bit_depth=self.stream["bits"], blocked_slots=list(track.blocked_slots), **copied)
        row = cue_markers.snapshot(track.pk)
        names = CARRIED + tuple(n for n in CALCULATED if cue_markers.protection_of(n, row) == cue_markers.LOCKED)
        carried = cue_markers.copy_for_equivalent_media(
            track.pk, new.pk, names, source_identity=self.identity, target_identity=prepared.identity)
        if not carried.ok:
            raise media_publication.PublicationFailed("analysis", f"cue points not carried over: {carried.error}", path=prepared.dest)
        new.additional_categories.set(track.additional_categories.all())
        new.holidays.set(track.holidays.all())
        _analyze(Track.objects.select_related("artist", "category").get(pk=new.pk), prepared, media_replaced=False)
        new_music.follow(track.pk, [new.pk])
        Track.objects.filter(pk=track.pk).update(ready2air=False)
        self.new = Track.objects.get(pk=new.pk)
        return self.new, True


def _why_not(track) -> str:
    if media_remediation._open(track.pk):
        return "a repair, replacement or split of this Track is not finished"
    if track.pk in media_review.held_among([track.pk]):
        return "the Track is on hold in Media Review"
    if managed := media_review.owner(track):
        return f"the audio is managed by another part of the system ({managed})"
    return ""


def convert(track, artist, title) -> Track:
    """The new Track. Raises Refused; the original and its Track are then as they were, and no FLAC is left."""
    if why := _why_not(track):
        raise Refused(why)
    owner = _NewTrack(track, artist, title)
    owner.publish("FLAC conversion")
    return owner.new


def convert_in_place(row, analyze, *, revision, parameters, backend=None):
    """The Track of ``row`` (as of ``analyze_one_track``) gets a FLAC of its WAV or AIFF, with its analysis. ``analyze(row, prepared)``
    applies that in the publishing transaction. Returns its outcome, or raises Refused; the Track, its file and waveform are then
    as they were. Not inside a transaction."""
    track = Track.objects.select_related("artist", "album", "genre").filter(pk=row[0]).first()
    if track is None or track.filepath != str(row[1]) or track.cue_marker_revision != revision:
        raise Refused("the Track changed before its file was converted", "source_changed")
    target = Path(track.filepath).with_suffix(".flac")
    if os.path.lexists(track.filepath) and (os.path.lexists(target) or Track.objects.filter(filepath=str(target)).exists()):
        raise Refused("a FLAC file with the same name already exists beside it", "conversion_blocked")
    analyzer = analyzer_admission.mine()
    try:
        if why := _InPlace.why_not(track):
            raise Refused(why, "publication_pending")
        if why := _InPlace.busy(track):
            raise Refused(why, "on_air")
        try:
            with analyzer_admission.ensured():
                owner = _InPlace(track, analyze, parameters)
                owner.publish("FLAC conversion")
        except analyzer_admission.NotAdmitted as exc:
            raise Refused(f"{exc} The analyzer converts it later.", "not_admitted") from exc
    except Refused as exc:
        if not analyzer and analysis_jobs.CLASSES.get(exc.code) == "waiting":        # ``sync_track_file``: the analyzer does it later
            Track.objects.filter(pk=track.pk).update(analysis_requested_at=timezone.now())
            analysis_jobs.wake()
        raise
    return owner.outcome
