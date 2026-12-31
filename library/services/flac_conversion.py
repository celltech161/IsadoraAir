"""A FLAC Track in place of a WAV or AIFF Track, for ``fix_unknown_artists`` (docs/FLAC_CONVERSION.md).

``media_publication`` does the work of a delivery: a private staged copy, the strict decode and analysis of it, the journal, the
locks, recovery after an interruption. This module adds what is particular here. The staged copy is converted, and must hold
exactly the source's audio, sample for sample, at its own rate, channels and precision. The new Track is made with its analysis
and waveform in one transaction, with the operator's cue points and the readiness of the Track it replaces.

The original is only read. Its Track stays, no longer ready for air, and so does its file: removing them is an operator's
decision, once the new Track has been listened to."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from mutagen.flac import FLAC

from library.models import Artist, Track
from library.services import audio_identity, cue_markers, flac_split, media_publication, media_remediation, media_review

TIMEOUT_SECONDS = 1800
#: ffmpeg's name of the source's samples -> what the FLAC encoder needs to keep them. FLAC holds nothing else exactly here.
PRECISION = {"pcm_u8": ("s16", 16), "pcm_s8": ("s16", 16), "pcm_s16le": ("s16", 16), "pcm_s16be": ("s16", 16),
             "pcm_s24le": ("s32", 24), "pcm_s24be": ("s32", 24)}
#: Beside the operator's own cue points; those the analysis calculates are carried only if an operator locked them.
CARRIED = ("intro_until_seconds", "sweep_start_seconds", "outro_starts_seconds", "hook_in_seconds", "hook_out_seconds",
           "cue_out_seconds")
CALCULATED = ("cue_in_seconds", "next_start_seconds")


class Refused(Exception):
    """Nothing was changed; the text is for the operator."""


def _stream(path) -> dict:
    import json
    try:
        said = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                               "stream=codec_name,sample_rate,channels", "-of", "json", str(path)],
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=audio_identity.PROBE_TIMEOUT_SECONDS)
        stream = json.loads(said.stdout or b"{}")["streams"][0]
        return {"codec": stream["codec_name"], "rate": int(stream["sample_rate"]), "channels": int(stream["channels"])}
    except (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError) as exc:
        raise Refused(f"the original cannot be read ({type(exc).__name__})") from exc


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
        raise Refused(f"the conversion took longer than {timeout} seconds")
    if process.returncode or said:
        raise Refused(f"the conversion failed: {said.splitlines()[0][:200] if said else process.returncode}")
    try:
        found = flac_split.streaminfo(target)
        measured = identity.finish()
    except (flac_split.Unusable, audio_identity.IdentityUnavailable) as exc:
        raise Refused(f"the conversion gave no audio: {exc}") from exc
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


class _Conversion:
    """What ``media_publication`` asks of the owner of a destination (``swap_audio``)."""
    operation = original = None

    def __init__(self, track, artist, title):
        self.track, self.artist, self.title = track, artist, title
        self.source = audio_identity.stat_source(track.filepath)
        self.identity = self.stream = self.new = None

    def edit(self, staged) -> None:
        """``staged`` is a copy of the original under the FLAC's name."""
        original = staged.with_name("original" + Path(self.track.filepath).suffix.lower())
        staged.rename(original)
        self.identity, self.stream = encode(original, staged)
        original.unlink()
        _tags(staged, self.track, self.artist, self.title)

    def authorize(self, prepared) -> None:
        def refuse(why):
            raise media_publication.PublicationFailed("changed", why, path=prepared.dest)
        if prepared.prior is not None or prepared.prior_track_id is not None:
            refuse("a file or Track with the FLAC's name exists already")
        now = Track.objects.select_for_update(of=("self",)).filter(pk=self.track.pk).first()
        if now is None or now.filepath != self.track.filepath:
            refuse("the original's Track was moved or deleted")
        if any(getattr(now, name) != getattr(self.track, name) for name in (
                "title", "artist_id", "category_id", "ready2air", "cue_marker_revision")):
            refuse("the original's Track was edited meanwhile")
        if not audio_identity.same_witness(self.source, audio_identity.stat_source(now.filepath)):
            refuse("the original file changed meanwhile")
        if why := _why_not(now):
            refuse(why)
        if not audio_identity.same_audio(self.identity, prepared.identity):
            refuse("the FLAC does not hold exactly the original's audio")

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
    source = Path(track.filepath)
    target = source.with_suffix(".flac")
    if why := _why_not(track):
        raise Refused(why)
    owner = _Conversion(track, artist, title)
    if owner.source is None:
        raise Refused("the original file is missing")
    try:
        # The staged copy and the FLAC exist together for a moment, and the FLAC stays.
        if shutil.disk_usage(source.parent).free < 2 * owner.source["size"] + (64 << 20):
            raise Refused("there is not enough free space to convert it")
        media_publication.publish([(source, target)], "FLAC conversion", swap=owner)
    except media_publication.PublicationFailed as exc:
        raise Refused(str(exc)) from exc
    except OSError as exc:
        raise Refused(f"storage: {exc.strerror or exc}") from exc
    return owner.new
