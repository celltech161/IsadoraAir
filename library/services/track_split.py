"""Split one Track's FLAC recording into two Tracks, only when an operator says so (docs/TRACK_SPLITTING.md).

    request: two boundaries, both parts' details, which part keeps the Track
    -> the background worker cuts and checks both parts -> the operator listens -> apply
    -> both files are published together, and the recording is kept

The record is a ``MediaRemediation`` of kind "split", so a split uses the private folders, the one-operation-per-Track rule, the
journal, fence, recovery and kept originals of a repair or replacement (``media_remediation``, ``media_publication``). Each part
is analyzed as a new file is. Nothing of the recording's waveform, cue points or findings is carried over."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import shutil
import uuid
from dataclasses import asdict
from functools import partial
from pathlib import Path

from django.core import signing
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from library.models import (Album, AnalysisConfig, Artist, Category, FXCart, Genre, LogItem, MediaRemediation, MediaReview,
                            PlayEvent, PlaylistItem, RotationSlot, Track, UploadItem, UploadSession, VoiceTrack)
from library.services import (audio_identity, cue_markers, cue_out, flac_split, hidden_track_detection, media_publication
                              as publication, media_remediation, media_review, waveform_cache)

log = logging.getLogger(__name__)
S, K = MediaRemediation.State, MediaRemediation.Kind
Refused = media_remediation.Refused

PARTS = ("a", "b")
#: Which part keeps the Track's number: the first, the second, or neither (two new Tracks).
KEEP = ("a", "b", "new")
MIN_PART_SECONDS = 1.0
TEXT_FIELDS = ("title", "artist", "album", "album_artist", "genre", "composer", "publisher", "record_label", "comments")
NUMBER_FIELDS = ("track_number", "disc_number", "year")
#: The details of a part and the Vorbis comment each is written to.
TAGS = {"title": "title", "artist": "artist", "album": "album", "album_artist": "albumartist", "track_number": "tracknumber",
        "disc_number": "discnumber", "genre": "genre", "year": "date", "composer": "composer", "publisher": "organization",
        "record_label": "label", "comments": "comment"}
#: Tags of the recording that are as true of a part of it. Everything else (ISRC, ReplayGain, identifiers, lyrics, cue
#: sheets) belongs to the recording as a whole and is left with it.
COPIED_TAGS = ("copyright", "catalognumber", "barcode", "tracktotal", "totaltracks", "disctotal", "totaldiscs", "compilation")
CALCULATED = ("cue_in_seconds", "next_start_seconds", cue_markers.CUE_OUT)


# ------------------------------------------------------------------ what is possible

def why_not(track) -> str:
    """Why this Track cannot be split now, or an empty string."""
    reason = media_remediation.why_not(track)
    if reason:
        return reason
    if track.format != "flac" or Path(track.filepath).suffix.lower() != ".flac":
        return "Only FLAC Tracks can be split."
    if MediaRemediation.objects.filter(track_id=track.pk, state__in=MediaRemediation.OPEN).exists():
        return "A repair, replacement or split of this Track is already in progress."
    from library.services import analysis_backend
    if analysis_backend.for_track(track.pk) != "d4p":
        return "Splitting needs the D4-P analysis for this Track's category."
    if audio_identity.stat_source(track.filepath) is None:
        return "The audio file is missing."
    verdict = waveform_cache.validate(track)
    if not verdict.trusted:
        return "The file has no verified waveform of its whole audio. Reanalyze the Track, or repair or replace the file first."
    try:
        info = flac_split.streaminfo(track.filepath)
    except flac_split.Unusable as exc:
        return str(exc)
    return flac_split.supported(info)


def fingerprint(track) -> str:
    """Names the Track's details as an operator saw them: a change of any of them needs a new look."""
    seen = [track.filepath, track.title, track.artist_id, track.album_id, track.genre_id, track.year, track.track_number,
            track.disc_number, track.composer, track.publisher, track.record_label, track.comments, track.category_id,
            track.ready2air, track.cue_marker_revision]
    return hashlib.sha256(json.dumps(seen, default=str).encode()).hexdigest()[:32]


def held(track_id) -> bool:
    return track_id in media_review.held_among([track_id])


def dependencies(track) -> dict:
    """Everything that names this Track. None of it is rewritten by a split; it stays with whichever part keeps the Track.
    ``references`` names each use, so that a new one can be told from plays and counts."""
    from library.services import library_duplicate_resolution as schedule
    from webrequests.models import SongRequest
    engine, _problem = schedule._engine_state()
    now = timezone.now()
    named = schedule._references(track.pk)
    # What has not played and still can, overdue or not: the same logs that keep a Track from being deleted.
    waiting = list(LogItem.objects.filter(schedule._schedule_window(now, engine) | Q(scheduled_time__gte=now),
                                          track_id=track.pk, played_at__isnull=True)
                   .order_by("scheduled_time").values_list("pk", "scheduled_time"))
    queued = any(entry.get("track_id") == track.pk for entry in (engine or {}).get("queue") or [])
    voicetracks = list(VoiceTrack.objects.filter(track_id=track.pk).values_list("pk", "position"))
    requests = list(SongRequest.objects.filter(track_id=track.pk, status__in=SongRequest.ACTIVE_STATUSES)
                    .values_list("pk", flat=True))
    carts = list(FXCart.objects.filter(filepath=track.filepath).values_list("pk", flat=True))
    on_hold = held(track.pk)

    def ids(model):
        return list(model.objects.filter(track_id=track.pk).values_list("pk", flat=True))
    return {"playlists": named["playlists"], "rotations": named["rotations"],
            "upcoming": len(waiting), "upcoming_first": waiting[0][1].isoformat() if waiting else None,
            # A log of this hour, a later one or on air names it, played or not: a Track is not retired from under it.
            "scheduled_hours": len(schedule._upcoming_logs(track.pk, now, engine)), "queued": queued,
            "intro_voicetrack": any(position == "intro" for _pk, position in voicetracks),
            "outro_voicetrack": any(position == "outro" for _pk, position in voicetracks),
            "requests": len(requests), "plays": PlayEvent.objects.filter(track_id=track.pk).count(),
            "cart": bool(carts), "held": on_hold,
            "references": {"playlists": ids(PlaylistItem), "rotations": ids(RotationSlot), "log": [pk for pk, _ in waiting],
                           # A queued Track with a log entry is that entry on its way to a deck, not another use.
                           "queue": [track.pk] if queued and not waiting else [], "requests": requests,
                           "voicetracks": [pk for pk, _position in voicetracks], "cart": carts,
                           "held": [track.pk] if on_hold else []}}


#: The uses of a Track, as an operator is told of them.
USES = {"playlists": "playlist entry", "rotations": "fixed rotation slot", "log": "log entry", "queue": "place in the engine's queue",
        "requests": "listener request", "voicetracks": "VoiceTrack", "cart": "sound effects cart", "held": "operator hold"}
#: These leave by being played: only a new one is news. The others are news when they go, too.
PLAYED_AWAY = ("log", "queue", "requests")
SEEN_SALT, SEEN_SECONDS = "library.track-split.uses", 24 * 3600


def new_uses(before, now) -> list:
    """What changed in the uses of a Track since ``before``, in words; empty if nothing that matters did."""
    said = []
    for name, label in USES.items():
        was, is_now = set(before.get(name, ())), set(now.get(name, ()))
        if count := len(is_now - was):
            said.append(f"{count} new: {label}")
        if name not in PLAYED_AWAY and (count := len(was - is_now)):
            said.append(f"{count} removed: {label}")
    return said


def seen_token(references) -> str:
    """What a page showed an operator, signed so that it can come back with the decision."""
    return signing.dumps(references, salt=SEEN_SALT, compress=True)


def _seen(token) -> dict | None:
    try:
        return signing.loads(str(token), salt=SEEN_SALT, max_age=SEEN_SECONDS)
    except signing.BadSignature:
        return None


def _agreed(plan) -> dict:
    """The uses the operator last agreed to: at the approval, else when the parts were asked for."""
    return plan.get("confirmed") or plan["references"]


def dependency_blockers(keep, found) -> list:
    """Why what uses the Track cannot stay attached to the chosen part."""
    reasons = []
    if found["cart"]:
        reasons.append("A sound effects cart plays this file.")
    if found["intro_voicetrack"] and keep != "a":
        reasons.append("It has an intro VoiceTrack, which belongs to the beginning of the recording: keep the Track with "
                       "the first part.")
    if found["outro_voicetrack"] and keep != "b":
        reasons.append("It has an outro VoiceTrack, which belongs to the end of the recording: keep the Track with the "
                       "second part.")
    if found["requests"] and keep != "a":
        reasons.append("A listener request for it has not aired yet. Keep the Track with the first part, or wait.")
    if keep == "new":
        for used, text in ((found["playlists"], "It is in a playlist"),
                           (found["rotations"], "It is in a fixed rotation slot"),
                           (found["upcoming"] or found["scheduled_hours"],
                            "It is scheduled in a log of this hour, a later one or the one on air"),
                           (found["queued"], "It is in the engine's upcoming queue")):
            if used:
                reasons.append(f"{text}. Retiring the Track would leave that empty: keep the Track with one of the parts.")
    return reasons


def markers_to_confirm(track) -> dict:
    """The cue points an operator set or approved, or that history left, and every one that analysis does not calculate. A
    split moves the audio they refer to, so the Track that is kept loses them; the operator confirms that."""
    row = {name: getattr(track, name) for name in (*cue_markers.MARKERS, "cue_marker_state", "waveform_path")}
    return {name: row[name] for name in cue_markers.MARKERS
            if row[name] is not None and (name not in CALCULATED or cue_markers.protection_of(name, row) in cue_markers.PROTECTED)}


def suggestion(track) -> dict:
    """Where the hidden-track detector, with its ordinary settings, would cut the audio the Track has now. A finding recorded
    for other audio is never used; the page says that there was one."""
    out = {"spans": [], "note": ""}
    envelope = hidden_track_detection.envelope_of(track)
    loaded = envelope.loaded
    source = loaded.payload.get("source") if loaded is not None else None
    witness = audio_identity.stat_source(track.filepath)
    earlier = UploadItem.objects.filter(track_id=track.pk, hidden_state=UploadItem.Hidden.FOUND).order_by("-pk").first()
    if not envelope.verified or not source or not audio_identity.same_witness(source, witness):
        out["note"] = "The waveform is not verified for the audio as it is now, so no boundary is suggested. Set both by ear."
        return out
    candidates, _corrected = hidden_track_detection.scan_envelope(loaded, envelope.verdict,
                                                                   hidden_track_detection.DetectionSettings())
    out["spans"] = [{"end_a": round(c.silence_start, 3), "start_b": round(c.resumed_start, 3),
                     "strength": c.strength} for c in candidates[:3]]
    if earlier is not None and not audio_identity.same_witness(earlier.hidden.get("source"), witness):
        out["note"] = ("The hidden-track finding in Media Upload History belongs to an earlier version of this file and is "
                       "not used.")
    if not out["spans"]:
        out["note"] = (out["note"] + " No hidden track is detected in this audio. Set both boundaries by ear.").strip()
    return out


def portion_of(track) -> dict:
    """The details of the Track as they are, in the form of a part."""
    return {"title": track.title, "artist": track.artist.name if track.artist_id else "",
            "album": track.album.title if track.album_id else "",
            "album_artist": track.album.album_artist if track.album_id else "",
            "genre": track.genre.name if track.genre_id else "", "year": track.year, "track_number": track.track_number,
            "disc_number": track.disc_number, "composer": track.composer, "publisher": track.publisher,
            "record_label": track.record_label, "comments": track.comments, "category_id": track.category_id,
            "ready2air": track.ready2air}


def _limit(name) -> int:
    model, field = {"artist": (Artist, "name"), "album": (Album, "title"), "album_artist": (Album, "album_artist"),
                    "genre": (Genre, "name")}.get(name, (Track, name))
    return model._meta.get_field(field).max_length or 4000


def _portion(data, label) -> dict:
    if not isinstance(data, dict):
        raise Refused(f"The details of the {label} part are missing.", 400)
    out = {}
    for name in TEXT_FIELDS:
        value = data.get(name, "")
        if not isinstance(value, str) or len(value.strip()) > _limit(name) or "\0" in value:
            raise Refused(f"The {name.replace('_', ' ')} of the {label} part is too long or not text.", 400)
        out[name] = value.strip()
    if not out["title"] or not out["artist"]:
        raise Refused(f"The {label} part needs a title and an artist.", 400)
    for name in NUMBER_FIELDS:
        value = data.get(name)
        if value in ("", None):
            out[name] = None
        elif type(value) is int and 0 < value < (10000 if name == "year" else 1000):
            out[name] = value
        else:
            raise Refused(f"The {name.replace('_', ' ')} of the {label} part is not a valid number.", 400)
    out["category_id"] = data.get("category_id")
    out["ready2air"] = data.get("ready2air")
    if type(out["category_id"]) is not int or type(out["ready2air"]) is not bool:
        raise Refused(f"Choose a category and Ready to Air for the {label} part.", 400)
    return out


def _boundaries(data, info) -> tuple[int, int]:
    rate, total = info["sample_rate"], info["total_samples"]
    values = []
    for name, label in (("end_a", "End of the first part"), ("start_b", "Start of the second part")):
        value = data.get(name)
        # The range first: math.isfinite itself fails on an integer too large for a float.
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0 or value > 1e7 \
                or not math.isfinite(value):
            raise Refused(f"{label} is not a valid time.", 400)
        values.append(flac_split.sample_of(value, rate))
    end_a, start_b = values
    least = flac_split.sample_of(MIN_PART_SECONDS, rate)
    if end_a > start_b:
        raise Refused("The first part must end at or before the start of the second.", 400)
    if end_a < least or total - start_b < least:
        raise Refused(f"Each part needs at least {MIN_PART_SECONDS:g} second of audio inside the recording.", 400)
    return end_a, start_b


def check_plan(track, data) -> dict:
    """The operator's choices, validated against the Track as it is. Refuses; writes nothing."""
    reason = why_not(track)
    if reason:
        raise Refused(reason)
    witness = audio_identity.stat_source(track.filepath)
    if data.get("revision") != media_review.revision_token(witness) or data.get("fingerprint") != fingerprint(track):
        raise Refused("The Track or its file changed since this page was opened. Reload the page and choose again.")
    keep = data.get("keep")
    if keep not in KEEP:
        raise Refused("Choose which part keeps the Track.", 400)
    info = flac_split.streaminfo(track.filepath)
    end_a, start_b = _boundaries(data, info)
    portions = data.get("portions") if isinstance(data.get("portions"), dict) else {}
    portions = {part: _portion(portions.get(part), label) for part, label in zip(PARTS, ("first", "second"))}
    found = dependencies(track)
    if blocked := dependency_blockers(keep, found):
        raise Refused(" ".join(blocked))
    seen = _seen(data.get("references"))
    if seen is None or new_uses(seen, found["references"]):
        raise Refused("What uses this Track changed since this page was opened. Reload the page and choose again.")
    from library.services import analysis_backend
    for part, portion in portions.items():
        category = Category.objects.filter(pk=portion["category_id"]).first()
        if category is None:
            raise Refused("The chosen category does not exist.", 400)
        if part == keep:
            if category.pk != track.category_id:
                raise Refused("The part that keeps the Track keeps its category here. Change it on Track Detail afterwards, "
                              "which also moves the file.", 400)
            if portion["ready2air"] and not track.ready2air:
                if refusal := media_review.approval_refusal(track.pk):
                    raise Refused(refusal)
        else:
            if analysis_backend.for_category_code(category.code) != "d4p":
                raise Refused(f"The category {category.code} is not analyzed with D4-P.", 400)
            if portion["ready2air"] and found["held"]:
                raise Refused("The recording is on hold, so a part of it cannot be Ready to Air.")
    confirmed = data.get("confirm_markers") or []
    needed = markers_to_confirm(track) if keep != "new" else {}
    confirmed = {name for name in confirmed if isinstance(name, str)} if isinstance(confirmed, list) else set()
    if missing := sorted(set(needed) - confirmed):
        raise Refused("Confirm that these cue points are cleared or recalculated for the part that keeps the Track: "
                      + ", ".join(cue_markers.LABELS[name] for name in missing) + ".")
    return {"keep": keep, "end_a": end_a, "start_b": start_b, "sample_rate": info["sample_rate"],
            "total_samples": info["total_samples"], "portions": portions, "source": witness,
            "fingerprint": data["fingerprint"], "markers": needed, "before": portion_of(track),
            "references": found["references"]}


def request(track_id, user, data) -> MediaRemediation:
    track = Track.objects.select_related("artist", "album", "genre", "category").filter(pk=track_id).first()
    if track is None:
        raise Refused("The Track no longer exists.", 404)
    plan = check_plan(track, data)
    # Both parts, their staged copies and the kept recording: up to four times the file, which _room doubles.
    media_remediation._room(2 * plan["source"]["size"])
    return media_remediation._begin(track_id, user, kind=K.SPLIT, report={"split": plan})


# ------------------------------------------------------------------ preparing (the background worker)

def _tag(path, portion, recording) -> None:
    from mutagen.flac import FLAC
    audio, source = FLAC(str(path)), FLAC(str(recording))
    if audio.tags is None:
        audio.add_tags()
    audio.tags.clear()
    for name in COPIED_TAGS:
        if source.tags is not None and name in source:
            audio[name] = source[name]
    for field, name in TAGS.items():
        if portion.get(field) not in (None, ""):
            audio[name] = str(portion[field])
    audio.clear_pictures()
    for picture in source.pictures:
        audio.add_picture(picture)
    audio.save()


def _analyzed(candidate, portion, config) -> dict:
    """What the analysis of this part gives: decoded strictly, as publishing will decode it again."""
    from library.management.commands import analyze_tracks
    from library.services import analysis_jobs
    category = Category.objects.get(pk=portion["category_id"])
    values = analysis_jobs.analysis_values(config, category)
    rate, window, points, next_db, cue_db, cue_min = values
    prepared = publication._decode(candidate, candidate, (rate, window, points), "d4p")
    times, levels, identity = prepared.times, prepared.envelope_db, prepared.identity
    length = times[-1]
    calculated = cue_out.calculation(prepared.tail or {}, identity, cue_out.settings_for(category, config))
    settings = hidden_track_detection.DetectionSettings()
    chosen = {name: value for name, value in asdict(settings).items() if name != "required_active_ratio_percent"}
    spans = hidden_track_detection.detect_hidden_track_candidates(
        times, levels, required_active_ratio=settings.required_active_ratio, **chosen)
    flac = prepared.native_flac or {}
    return {"duration": round(identity["frames"] / identity["sample_rate"], 3), "identity": identity,
            "cue_in": analyze_tracks.detect_cue_in(times, levels, length, cue_db, cue_min),
            "next_start": analyze_tracks.detect_next_start(times, levels, length, next_db),
            "cue_out": calculated.get(cue_markers.CUE_OUT),
            "hidden": [{"gap_start": round(c.silence_start, 2), "resumed_at": round(c.resumed_start, 2)} for c in spans[:3]],
            "flac": {name: flac.get(name) for name in ("checksum", "samples")}}


def prepare(op) -> None:
    track = Track.objects.filter(pk=op.track_id).first()
    plan = op.report["split"]
    try:
        if track is None:
            raise flac_split.Unusable("The Track was deleted.")
        if not audio_identity.same_witness(plan["source"], audio_identity.stat_source(track.filepath)):
            raise flac_split.Unusable("The Track's file changed since the boundaries were chosen.")
        folder = media_remediation._private("remediation", op.folder)
        for leftover in folder.iterdir():                    # of an interrupted attempt
            shutil.rmtree(leftover) if leftover.is_dir() else leftover.unlink()
        files = {part: folder / f"{part}.flac" for part in PARTS}
        source_sha256 = publication._digest(track.filepath)
        cut = flac_split.split(track.filepath, plan["end_a"], plan["start_b"], files["a"], files["b"])
        config, parts = AnalysisConfig.load(), {}
        for part, proof in zip(PARTS, cut["parts"]):
            candidate, portion = files[part], plan["portions"][part]
            _tag(candidate, portion, track.filepath)
            found = _analyzed(candidate, portion, config)
            if found["identity"]["frames"] != proof["samples"]:
                raise flac_split.Unusable("A part's analyzed length differs from its audio. Nothing was changed.")
            # "size" is the finished file's, tags included.
            found.update({**proof, **media_remediation._played(candidate, {}), "sha256": publication._digest(candidate),
                          "size": candidate.stat().st_size})
            media_remediation._durable(candidate)
            parts[part] = found
        if not audio_identity.same_witness(plan["source"], audio_identity.stat_source(track.filepath)):
            raise flac_split.Unusable("The Track's file changed while it was split.")
    except (flac_split.Unusable, media_remediation._Failed, publication.PublicationFailed) as exc:
        media_remediation._finish_failed(op, str(exc), op.report)
        return
    except OSError as exc:
        media_remediation._finish_failed(op, f"The parts could not be written: {exc.strerror or type(exc).__name__}.", op.report)
        return
    report = {**op.report, "parts": parts, "source_sha256": source_sha256, "source_checksum": cut["source_checksum"], "bits": cut["bits"],
              "channels": cut["channels"]}
    if not MediaRemediation.objects.filter(pk=op.pk, state=S.PREPARING).update(
            state=S.READY, candidate="a.flac", candidate_size=sum(part["size"] for part in parts.values()),
            live=plan["source"], report=report, detail=""):
        media_remediation._discard_folder(op)              # cancelled meanwhile


def candidate_of(op, part) -> Path:
    return media_remediation.folder_of(op) / f"{part}.flac"


# ------------------------------------------------------------------ applying

def same_recording(path, made_from, sha256) -> bool:
    """Whether ``path`` holds exactly the recording the parts were made from. A change time that differs can be a
    publication that failed and put the file back, or other audio written into it with its size and modification time
    kept: only the bytes can say, and the file must stay as it is while they are read."""
    witness = audio_identity.stat_source(path)
    if audio_identity.same_witness(made_from, witness):
        return True
    if not audio_identity.same_content_witness(made_from, witness):
        return False
    try:
        digest = publication._digest(path)
    except OSError:
        return False
    return digest == sha256 and audio_identity.same_witness(witness, audio_identity.stat_source(path))


def changed_since_staged(track, op, found=None) -> str:
    """Why the staged parts may no longer be published for ``track``, or an empty string."""
    plan = op.report["split"]
    if not same_recording(track.filepath, plan["source"], op.report["source_sha256"]):
        return "The Track's file changed since the parts were made. Cancel this split and start again."
    if fingerprint(track) != plan["fingerprint"]:
        return "The Track's details or cue points changed since the parts were made. Cancel this split and start again."
    found = found or dependencies(track)
    if blocked := dependency_blockers(plan["keep"], found):
        return " ".join(blocked)
    if found["held"] and any(plan["portions"][part]["ready2air"] for part in PARTS if part != plan["keep"]):
        return "The recording has been put on hold, so a part of it cannot be Ready to Air. Cancel and start again."
    keep = plan["keep"]
    if keep in PARTS and plan["portions"][keep]["ready2air"] and not track.ready2air:
        return media_review.approval_refusal(track.pk) or ""
    return ""


def approval(track, op, data) -> dict:
    """The report to record with an operator's approval of the staged parts, or Refused. ``data``: what the page showed
    of the Track's uses (``references``) and, if they changed since the parts were asked for, ``confirm_references``."""
    if data is None:
        raise Refused("A split is applied from its Split Track page.")
    found = dependencies(track)
    if changed := changed_since_staged(track, op, found):
        raise Refused(changed)
    plan = op.report["split"]
    seen = _seen(data.get("references"))
    if seen is None or new_uses(seen, found["references"]):
        raise Refused("What uses this Track changed since the page showed it. Nothing was applied. Look again and decide.")
    if (news := new_uses(_agreed(plan), found["references"])) and data.get("confirm_references") is not True:
        raise Refused(f"What uses this Track changed since you prepared the split ({'; '.join(news)}). Nothing was applied. "
                      "Confirm that you have seen it, then apply again.")
    return {**op.report, "split": {**plan, "confirmed": found["references"]}}


def _new_path(portion, taken=()) -> Path:
    """A free name in the category's folder, none of ``taken``."""
    category = Category.objects.get(pk=portion["category_id"])
    stem = re.sub(r"[^\w .,'()&+-]", "", f"{portion['artist']} - {portion['title']}")
    # Cut by bytes: a file name has 255 of them, and a letter of another script takes up to four.
    stem = re.sub(r"\s+", "_", stem.strip(" .-")).encode()[:180].decode(errors="ignore") or "split"
    folder = publication._root() / category.code
    folder.mkdir(exist_ok=True)
    for number in range(1, 100):
        path = folder / (f"{stem}.flac" if number == 1 else f"{stem}_{number}.flac")
        if str(path) not in taken and not path.exists() and not path.is_symlink() \
                and not Track.objects.filter(filepath=str(path)).exists():
            return path
    raise publication.PublicationFailed("configuration", "no free file name for a new part")


def _details(portion) -> dict:
    """The database columns of a part's details, creating the artist, album and genre it names."""
    artist, _ = Artist.get_or_create_ci(portion["artist"])
    album = genre = None
    if portion["album"]:
        album, _ = Album.objects.get_or_create(title=portion["album"], album_artist=portion["album_artist"],
                                               defaults={"year": portion["year"]})
    if portion["genre"]:
        genre, _ = Genre.objects.get_or_create(name=portion["genre"])
    return {"title": portion["title"], "artist": artist, "album": album, "genre": genre, "year": portion["year"],
            "track_number": portion["track_number"], "disc_number": portion["disc_number"], "composer": portion["composer"],
            "publisher": portion["publisher"], "record_label": portion["record_label"], "comments": portion["comments"],
            "ready2air": portion["ready2air"]}


class _Split:
    """The two parts of one split, published together: ``media_publication`` asks each destination for its part."""

    def __init__(self, op, track, destinations):
        self.op, self.plan, self.parts = op, op.report["split"], op.report["parts"]
        self.destinations, self.track = destinations, track
        self.made, self.kept_original, self.spoiled = {}, {}, False
        self.published = [part for part in PARTS if part in destinations]

    def part(self, dest) -> "_Part":
        return _Part(self, next(part for part, path in self.destinations.items() if Path(path) == Path(dest)))

    def done(self, part, track) -> None:
        self.made[part] = track
        if len(self.made) == len(self.published):
            self._finish()

    def _finish(self) -> None:
        op, now = self.op, timezone.now()
        keep, tracks = self.plan["keep"], {part: self.made[part].pk for part in PARTS}
        if keep == "new":
            self._retire()
        attention = sorted(self.plan["markers"])
        MediaRemediation.objects.filter(pk=op.pk).update(
            state=S.COMPLETED, finished_at=now, detail="",
            # ``followed``: the report entry and the checks, which are made after this is committed (``follow_through``).
            result={"keep": keep, "tracks": tracks, "cleared_markers": attention, "markers_before": self.plan["markers"],
                    "before": self.plan["before"], "followed": False},
            **self.kept_original)
        media_remediation._audit(op, "completed", op.approved_by, keep=keep, tracks=tracks,
                                 original_kept=bool(self.kept_original), cleared_cue_points=attention)

    def _retire(self) -> None:
        """Two new Tracks: the recording keeps its Track, file and history, is not Ready to Air and is held."""
        track_id, user = self.op.track_id, self.op.approved_by
        if not held(track_id):
            described = media_review.describe(track_id)
            media_review.decide(track_id, "hold", user=user, token=described["token"], need="replace",
                                reason=f"Split into Tracks {self.made['a'].pk} and {self.made['b'].pk}. This Track keeps the "
                                       f"whole recording and its history.")
        Track.objects.filter(pk=track_id).update(ready2air=False, updated_at=timezone.now())


class _Part:
    """What ``media_publication`` asks of the owner of one destination (see ``swap_audio``)."""

    def __init__(self, split, name):
        self.split, self.name, self.operation, self.identical = split, name, split.op.pk, False
        self.kept = split.plan["keep"] == name
        self.original = None
        if self.kept:
            self.original = media_remediation._private("originals", split.op.folder) / Path(split.track.filepath).name

    def edit(self, staged):
        """``staged`` must be a copy of exactly the part that was verified and listened to; its tags are written already."""
        if publication._digest(staged) != self.split.parts[self.name]["sha256"]:
            self.split.spoiled = True
            raise publication.PublicationFailed("changed", "a prepared part is not the one that was verified")

    def authorize(self, prepared):
        """Under the locks of the files and the Track: everything the approval was based on, once more."""
        split = self.split

        def refuse(why):
            raise publication.PublicationFailed("changed", why, path=prepared.dest)
        op = MediaRemediation.objects.select_for_update(of=("self",)).filter(pk=split.op.pk).first()
        track = Track.objects.select_for_update(of=("self",)).filter(pk=split.op.track_id).first()
        if op is None or op.state != S.APPLYING:
            refuse("the split is no longer approved")
        if track is None or track.filepath != split.track.filepath:
            refuse("the Track was moved or deleted")
        review = media_review.current(track.pk)
        if (review.pk if review else None) != op.review_id:
            refuse("the media review changed since it was approved")
        if reason := media_review.owner(track):
            refuse(f"the audio is managed by another part of the system now ({reason})")
        if busy := media_remediation.loaded(track):
            refuse(busy)
        found = dependencies(track)
        if changed := changed_since_staged(track, op, found):
            refuse(changed)
        if news := new_uses(_agreed(op.report["split"]), found["references"]):
            refuse(f"what uses the Track changed since you approved it ({'; '.join(news)})")
        if self.kept:
            if prepared.prior_track_id != track.pk or str(prepared.dest) != track.filepath:
                refuse("the Track's file is not where it was")
            if prepared.prior_digest != op.report["source_sha256"]:
                refuse("the Track's file is not the recording that was split")
        elif prepared.prior is not None or prepared.prior_track_id is not None:
            refuse("a file with the new part's name appeared")
        if not audio_identity.same_audio(split.parts[self.name]["identity"], prepared.identity):
            refuse("a prepared part does not hold the audio that was verified")

    def register(self, prepared):
        """The Track of this part, its analysis and waveform, inside the publishing transaction."""
        split, op, portion = self.split, self.split.op, self.split.plan["portions"][self.name]
        info = flac_split.streaminfo(prepared.dest)
        length = prepared.times[-1]
        audio = {"duration_seconds": length, "sample_rate": info["sample_rate"], "channels": info["channels"],
                 "bit_depth": info["bits"], "updated_at": timezone.now()}
        if self.kept:
            before = split.plan["before"]
            renamed = {}                     # a code and credits of the whole recording do not describe another song
            if portion["artist"] != before["artist"]:
                renamed.update(related_artists="", isrc="")
            elif portion["title"] != before["title"]:
                renamed.update(isrc="")
            Track.objects.filter(pk=split.op.track_id).update(**renamed, **_details(portion), **audio)
            self._clear_markers(prepared, length)
            track = Track.objects.select_related("artist", "category").get(pk=split.op.track_id)
        else:
            track = Track.objects.create(filepath=str(prepared.dest), filename=Path(prepared.dest).name, format="flac",
                                         category_id=portion["category_id"], uploaded_by=op.requested_by,
                                         **_details(portion), **{k: v for k, v in audio.items() if k != "updated_at"})
            track = Track.objects.select_related("artist", "category").get(pk=track.pk)
        _analyze(track, prepared, media_replaced=self.kept)
        after = Track.objects.select_related("artist", "album", "genre", "category").get(pk=track.pk)
        if self.kept:
            if prepared.prior is None or not audio_identity.same_content_witness(
                    audio_identity.stat_source(self.original), prepared.prior):
                raise publication.PublicationFailed("storage", "the recording could not be kept", path=prepared.dest)
            split.kept_original = {"original_name": self.original.name, "original_sha256": prepared.prior_digest,
                                   "original_size": prepared.prior["size"],
                                   "retain_until": timezone.now() + media_remediation.RETENTION}
        split.done(self.name, after)
        return after, not self.kept

    def _clear_markers(self, prepared, length):
        """The cue points that analysis does not calculate refer to places in the recording. The marker authority clears
        them as it does for new media, and keeps what was approved in their history."""
        clear = {name: None for name in self.split.plan["markers"] if name not in CALCULATED}
        if not clear:
            return
        row = cue_markers.snapshot(self.split.op.track_id)
        outcome = cue_markers.apply_calculation(
            self.split.op.track_id, clear, basis_revision=row["cue_marker_revision"], media_replaced=True,
            audio_revision=audio_identity.revision(prepared.identity), duration=length)
        if not outcome.ok:
            raise publication.PublicationFailed("analysis", f"its cue points could not be reset: "
                                                            f"{outcome.error or outcome.conflict}", path=prepared.dest)


def _analyze(track, prepared, *, media_replaced) -> None:
    from library.management.commands import analyze_tracks
    from library.services import analysis_jobs
    from library.services.analysis_worker import _Worker
    settings = AnalysisConfig.load()
    values = analysis_jobs.analysis_values(settings, track.category)
    outcome = analyze_tracks.analyze_one_track(
        (track.pk, track.filepath, track.filename, prepared.times[-1], track.title, track.artist.name, track.related_artists),
        values, analyze_tracks.get_waveforms_dir(), True, media_replaced=media_replaced, prepared=prepared,
        cue_out_settings=cue_out.settings_for(track.category, settings))
    if not outcome:
        raise publication.PublicationFailed(
            "analysis", f"its cue points or waveform could not be saved: {outcome.waveform_error or outcome.reason}",
            path=prepared.dest)
    after = Track.objects.get(pk=track.pk)
    config = {**analysis_jobs.configuration(values, track.category, settings), "backend": prepared.backend}
    analysis_jobs.finish_published(after, source=outcome.source, config=config,
                                   result=_Worker.result(after, outcome, outcome.markers, ""))


def apply(op) -> None:
    track = Track.objects.select_related("artist").filter(pk=op.track_id).first()
    plan = op.report["split"]
    if track is None or not all(candidate_of(op, part).is_file() for part in PARTS):
        media_remediation._finish_failed(
            op, "The Track was deleted." if track is None else "A prepared part is no longer there.", op.report)
        return
    try:
        destinations = {}
        for part in PARTS:
            destinations[part] = track.filepath if plan["keep"] == part else \
                str(_new_path(plan["portions"][part], set(destinations.values())))
        # Recorded before anything is published: after an interruption, these are the paths whose journals decide.
        op.report = {**op.report, "split": {**plan, "destinations": destinations}}
        MediaRemediation.objects.filter(pk=op.pk).update(report=op.report)
        split = _Split(op, track, destinations)
        split.track = track
        original = (media_remediation._private("originals", op.folder) / Path(track.filepath).name)
        original.unlink(missing_ok=True)                 # a second name left by an attempt that never reached its journal
        publication.publish([(candidate_of(op, part), destinations[part]) for part in PARTS],
                            f"Split of Track {track.pk}", swap=split)
    except publication.PublicationFailed as exc:
        if exc.last_good == "uncertain":
            MediaRemediation.objects.filter(pk=op.pk, state=S.APPLYING).update(
                detail="The outcome is being established. The files are not loaded for air until then.")
        else:
            media_remediation._wait_again(op, f"Not applied: {exc}. Nothing was changed.")
    finally:
        try:
            (media_remediation._private("originals") / op.folder).rmdir()   # empty unless the recording is kept
        except OSError:
            pass
    if MediaRemediation.objects.filter(pk=op.pk, state=S.COMPLETED).exists():
        media_remediation._discard_folder(op)
        follow_through(op.pk)


# ------------------------------------------------------------------ after the publication (and again, until it is done)

UNFOLLOWED = "The split is complete. Its Upload History entry or its checks are not recorded yet; the analyzer tries again."


def _locked(pk) -> MediaRemediation:
    return MediaRemediation.objects.select_for_update(of=("self",)).get(pk=pk)


def _noted(op, **values) -> None:
    MediaRemediation.objects.filter(pk=op.pk).update(result={**op.result, **values})


def _record_history(pk) -> None:
    """One session in Media Upload History for the two parts, recorded once, together with the note that it was."""
    from library.services import upload_history
    with transaction.atomic():
        op = _locked(pk)
        if op.result.get("session"):
            return
        keep, sizes, when = op.result["keep"], [op.report["parts"][part]["size"] for part in PARTS], op.finished_at
        tracks = Track.objects.select_related("artist", "album", "genre", "category").in_bulk(op.result["tracks"].values())
        made = [tracks.get(op.result["tracks"][part]) for part in PARTS]
        session = upload_history.register(
            op.approved_by, [(Path(track.filepath).name if track else "deleted Track", size)
                             for track, size in zip(made, sizes)], source=UploadSession.Source.SPLIT, key=uuid.UUID(op.folder))
        for position, (part, track) in enumerate(zip(PARTS, made)):
            item = session.items.get(position=position)
            if track is None:
                upload_history.not_imported(item, UploadItem.Result.FAILED, "The Track was deleted after the split.")
                continue
            upload_history.imported(item, track, size=sizes[position])
            UploadItem.objects.filter(pk=item.pk).update(split_role="kept" if keep == part else "new", imported_at=when)
        upload_history.settle(session)
        session.items.update(created_at=when)
        UploadSession.objects.filter(pk=session.pk).update(
            created_at=when, note=f"Split of Track {op.track_id}, {op.track_label}. The recording is kept."[:500])
        _noted(op, session=session.pk)


def _request_check(part, pk) -> None:
    """The integrity and playback check of one part's file, as for any file an operator asks about; asked for once."""
    with transaction.atomic():
        op = _locked(pk)
        asked = op.result.get("checks") or []
        if part in asked:
            return
        try:
            media_review.verify(op.result["tracks"][part], op.approved_by)
        except media_review.Refused as exc:                # the Track or its file is gone: nothing is left to check
            log.warning("split %s: no check of Track %s: %s", pk, op.result["tracks"][part], exc)
        _noted(op, checks=[*asked, part])


def follow_through(pk) -> None:
    """What a completed split still owes. Each step is committed with the note of it, so one that failed or was
    interrupted is made later, once; the split itself is complete and is never repeated."""
    failed = False
    for name, step in (("the report entry", _record_history),
                       *((f"the check of part {part}", partial(_request_check, part)) for part in PARTS)):
        try:
            step(pk)
        except Exception:  # noqa: BLE001
            if not connection.is_usable():
                raise                                    # the worker's lock went with the connection
            log.exception("split %s: %s is still to be done", pk, name)
            failed = True
    with transaction.atomic():
        op = _locked(pk)
        MediaRemediation.objects.filter(pk=pk).update(detail=UNFOLLOWED if failed else "",
                                                      result={**op.result, "followed": not failed})


def follow_through_pending() -> None:
    """Only for the holder of the analysis worker's lock."""
    for pk in MediaRemediation.objects.filter(kind=K.SPLIT, state=S.COMPLETED, result__followed=False).values_list(
            "pk", flat=True):
        follow_through(pk)


# ------------------------------------------------------------------ what an operator sees

def describe(op, witness, review, found=None) -> dict:
    plan = op.report.get("split", {})
    parts = op.report.get("parts", {})
    return {
        "id": op.pk, "state": op.state, "stage": op.get_state_display(), "by": op.requested_by_name,
        "at": op.created_at.isoformat(), "detail": op.detail, "keep": plan.get("keep"),
        "end_a": plan["end_a"] / plan["sample_rate"] if plan else None,
        "start_b": plan["start_b"] / plan["sample_rate"] if plan else None, "portions": plan.get("portions"),
        "parts": {name: {key: part[key] for key in ("duration", "cue_in", "next_start", "cue_out", "hidden", "flac",
                                                    "playback", "size")} for name, part in parts.items()},
        "token": media_remediation._token(op, review, witness) if op.state == S.READY else "",
        "references": seen_token(found["references"]) if found and op.state == S.READY else "",
        "changes": new_uses(_agreed(plan), found["references"]) if found and op.state == S.READY else [],
        "can_cancel": op.state in (S.PENDING, S.PREPARING, S.READY, S.APPROVED),
        "result": op.result,
        "original_kept": bool(op.original_name) and op.original_deleted_at is None,
    }


def page_state(track) -> dict:
    """Everything the editor needs about the Track and its latest split. Reads; changes nothing."""
    witness = audio_identity.stat_source(track.filepath)
    review = media_review.current(track.pk)
    latest = MediaRemediation.objects.filter(track_id=track.pk, kind=K.SPLIT).first()
    busy = latest is not None and latest.state in MediaRemediation.OPEN
    reason = "" if busy else why_not(track)
    found = dependencies(track)
    state = {"cannot": reason, "operation": describe(latest, witness, review, found) if latest else None,
             "revision": media_review.revision_token(witness) if witness else "", "fingerprint": fingerprint(track),
             "duration": track.duration_seconds, "current": portion_of(track), "references": seen_token(found["references"]),
             "dependencies": {name: value for name, value in found.items() if name != "references"},
             "blockers": {keep: dependency_blockers(keep, found) for keep in KEEP},
             "markers": {cue_markers.LABELS[name]: value for name, value in markers_to_confirm(track).items()},
             "marker_names": sorted(markers_to_confirm(track)), "suggestion": {"spans": [], "note": ""}}
    if not reason:
        state["suggestion"] = suggestion(track)
        try:
            info = flac_split.streaminfo(track.filepath)
        except flac_split.Unusable:                         # while an operation is open, the reason above is not asked
            return state
        state["duration"] = info["total_samples"] / info["sample_rate"] if info["total_samples"] else track.duration_seconds
        state["sample_rate"] = info["sample_rate"]
    return state
