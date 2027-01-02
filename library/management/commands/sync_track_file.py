from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import OperationalError, router, transaction

from library.management.commands.analyze_tracks import (
    analyze_one_track, apply_category_thresholds, get_waveforms_dir,
)
from library.management.commands.import_songs import parse_tags
from library.models import AnalysisConfig, Album, Artist, Category, Genre, Track
from library.services import audio_identity, isrc, media_publication, source_paths, waveform_cache
from library.services.related_artists import resolve_fallback_metadata


#: The command waits this long for a running analysis to end. A worker with a queue keeps the lock for minutes; a delivery does not.
LOCK_PATIENCE_SECONDS = 5.0


def sync_track_file(filepath, ready2air=True, wave_dir=None, *, immutable_path=False, metadata=None,
                    expected_witness=None, adopt_track_id=None, bind=None, prepared=None, leave_analysis=False,
                    withdraw=False):
    """Sync exactly one file into the library and force fresh analysis.
    Built for ingestion pipelines (e.g. syndicated show fetchers) that write or replace a file
    at a known path under LIBRARY_ROOT and need the Track row's tags AND
    waveform/cue points to reflect the new content immediately -- unlike
    import_songs, which leaves analysis fields stale on a same-path
    re-import, and unlike analyze_tracks' default scope, which skips
    tracks that already have a (possibly stale) next_start_seconds.

    Extracted from this command's own handle() so both the CLI and a
    direct caller share one code path (same reasoning as
    analyze_tracks.analyze_one_track, also called directly by
    library/views.py's api_library_upload).

    ready2air: True (the CLI default below, unchanged from this
    function's original command-only behavior) presumes an unattended
    ingestion pipeline delivering NEW programming meant to air, with no
    human in the loop to flip the gate. Pass False for content that
    should require human review before ever being schedulable -- e.g.
    an Aircheck recording, which is archival (a record of what already
    aired), not new programming.

    wave_dir: None (default, unchanged behavior for every existing
    caller) uses the real get_waveforms_dir(). A caller may pass an
    explicit scratch directory instead so analysis writes its waveform
    JSON there rather than into the real WAVEFORMS_DIR -- see
    weather/publication.py::publish_weather_asset, which analyzes into
    a publication-owned scratch directory and only publishes the
    resulting <track_id>.json into the real directory once analysis
    has genuinely succeeded, so a failed first-generation analysis
    never touches the real waveform directory AT ALL (nothing to scan
    for or clean up afterward).

    immutable_path: use the existing Track without replacing its metadata on
    retry. The caller must own a verified, no-overwrite publication identity.

    metadata: optional {"artist": ..., "title": ...} from a caller that knows
    the file's authoritative identity (an Aircheck recording, 2.1-B Release
    D). Both values replace tag/file-name derived ones; None (every other
    caller) keeps the unchanged tag and file-name fallback.

    expected_witness / adopt_track_id / bind (2.1-B Release D corrections,
    D5.2): for a caller that verified the file's content itself (the
    Aircheck recorder hashes its publication against its durable identity).
    ``expected_witness`` is that file's identity -- device, inode, size,
    mtime, ctime, type, as ``library.services.track_deletion.source_witness``
    returns it -- taken while the verified descriptor was open. The file must
    be exactly that entry when its tags are read and again under the path's
    registration lock; anything else (a replacement, an in-place rewrite) is
    refused with nothing registered. With it, an existing Track at the path
    is adopted only if it is ``adopt_track_id`` (the caller's own Track from
    an interrupted earlier attempt); any other is refused, never adopted.
    ``bind(track, created)`` runs inside the registering transaction, under
    the lock, so the caller can record its ownership of the Track atomically
    with its creation (or raise to roll the creation back). Every other caller
    passes none of these and is unchanged.

    prepared: the finished strict decode of exactly this file, from
    ``library.services.media_publication``, which validated it before it
    was renamed here. It is applied instead of decoding the file again.

    withdraw: if the analysis fails because the audio does not decode, the Track is not Ready to Air and keeps no cue point of the
    audio before, unless an operator accepted exactly this recording (``_register_undecodable``). Such a recording keeps its
    readiness and the operator's cue points whatever the analysis gives: accepting it did not approve it for the air.

    leave_analysis: the caller may not analyze now (it does not have the
    analyzer's lock). The file is validated just as strictly, and then the
    Track is registered; the background analyzer does the rest
    (``_register_unanalyzed``).

    Raises CommandError (a plain exception outside management-command
    context -- callers that aren't a Command themselves should just
    catch it like any other exception) on: not a file, not under
    LIBRARY_ROOT, LIBRARY_ROOT/<category_code>/... folder has no
    matching Category, the file vanishing or changing before its Track
    is registered (see below), or analysis failure. Returns (track,
    created) on success.

    3.11: the Track is registered inside a transaction that holds the
    path's registration lock (library.services.source_paths), and the
    file is re-checked under that lock: a recall (remove_track_file)
    that removed it first makes this fail with nothing registered, and
    a file replaced since its tags were read is not registered with the
    previous file's metadata. The lock is released when that write
    commits -- before analysis -- unless the caller wraps this call in
    its own transaction."""
    filepath = Path(filepath).resolve()
    # Before any tag is read: an unsettled delivery owns the file, or it is private staging. Binding under the
    # path lock in _register.
    fenced = media_publication.blocked(filepath)
    if fenced:
        raise CommandError(f"{filepath}: {fenced}; no Track was registered or updated")

    if not filepath.is_file():
        raise CommandError(f"Not a file: {filepath}")
    # Identity of the file whose tags are read below; re-checked under the path lock before registering.
    witness = audio_identity.stat_source(filepath)
    if expected_witness is not None and not _matches_expected(witness, expected_witness):
        raise CommandError(
            f"{filepath} is not the verified file (it was replaced or changed after verification); "
            f"no Track was registered or updated"
        )

    root = Path(getattr(settings, "LIBRARY_ROOT", "/srv/isadoraair/music")).resolve()
    try:
        rel = filepath.relative_to(root)
    except ValueError:
        raise CommandError(f"{filepath} is not under LIBRARY_ROOT ({root})")

    parts = rel.parts
    category_code = parts[0] if len(parts) > 1 else ""
    if not category_code:
        raise CommandError(
            f"{filepath} is directly in LIBRARY_ROOT -- expected "
            f"LIBRARY_ROOT/<category_code>/..."
        )

    category_obj = Category.objects.filter(code=category_code).first()
    if category_obj is None:
        raise CommandError(
            f"No Category exists for folder '{category_code}'. Create "
            f"it in admin (with a kind) first."
        )

    tags, info = parse_tags(filepath)

    def clean(val):
        return val.replace("\x00", "").strip() if val else val

    # Same fallback-metadata humanization as every other ingest
    # path -- this pipeline's delivered filenames aren't
    # necessarily any better-formed than a manual upload's.
    title, artist_name = resolve_fallback_metadata(
        filepath.stem, clean(tags.get("title")), clean(tags.get("artist")),
    )
    if metadata and clean(metadata.get("title")) and clean(metadata.get("artist")):
        title, artist_name = clean(metadata["title"]), clean(metadata["artist"])
    album_title = clean(tags.get("album")) or ""
    album_artist_name = clean(tags.get("album_artist")) or ""
    genre_name = clean(tags.get("genre")) or ""
    fmt = filepath.suffix.lstrip(".").lower()

    artist_obj, _ = Artist.get_or_create_ci(artist_name)

    album_obj = None
    if album_title:
        album_obj, _ = Album.objects.get_or_create(
            title=album_title,
            album_artist=album_artist_name,
            defaults={"year": tags.get("year")},
        )

    genre_obj = None
    if genre_name:
        genre_obj, _ = Genre.objects.get_or_create(name=genre_name)

    defaults = {
        "filename": clean(filepath.name),
        "format": fmt,
        "title": clean(title),
        "artist": artist_obj,
        "album": album_obj,
        "genre": genre_obj,
        "year": tags.get("year"),
        "track_number": tags.get("track_number"),
        "disc_number": tags.get("disc_number"),
        "duration_seconds": info.get("duration_seconds"),
        "sample_rate": info.get("sample_rate"),
        "channels": info.get("channels"),
        "bit_depth": info.get("bit_depth"),
        "category": category_obj,
        # Set on every sync (not just creation) so a fresh file
        # overwriting a track a human had pulled from rotation gets its
        # own clean review state, not the old content's manual override.
        "ready2air": ready2air,
    }

    code = _Isrc(filepath, witness, tags.get("isrc"), same=immutable_path or expected_witness is not None)
    if leave_analysis:
        found = {}
        try:
            track, created = _register_unanalyzed(filepath, witness, defaults, found)
        except AnalysisFailed as exc:
            code.settle(exc.track_id)
            raise
        return code.settle(track.pk, found.get("identity"), track), created
    if expected_witness is not None:
        track, created = _register(filepath, witness, defaults, immutable_path=True,
                                   expected_witness=expected_witness, adopt_track_id=adopt_track_id, bind=bind)
    elif immutable_path:
        track, created = _register(filepath, witness, defaults, immutable_path=True)
    else:
        track, created = _register(filepath, witness, defaults, keep_accepted=withdraw)
    known = withdraw and not created and _accepted(track, witness)

    if getattr(prepared, "unanalyzed", False):
        media_publication.apply_unanalyzed(track, prepared)
        return code.settle(track.pk, prepared.identity, track), created

    cfg = AnalysisConfig.load()
    cfg_values = (
        cfg.analysis_sample_rate, cfg.analysis_window_seconds, cfg.waveform_points,
        cfg.next_start_threshold_db, cfg.cue_in_threshold_db, cfg.cue_in_min_seconds,
    )
    # Fold in the track's category-level threshold overrides if any --
    # sync_track_file is a swap-in-place op so the new content
    # inherits the current row's category (unchanged in defaults
    # above), which may carry its own next-start/cue-in overrides.
    if track.category_id:
        category = Category.objects.only(
            "next_start_threshold_db_override", "cue_in_threshold_db_override"
        ).get(pk=track.category_id)
        cfg_values = apply_category_thresholds(
            cfg_values,
            category.next_start_threshold_db_override,
            category.cue_in_threshold_db_override,
        )
    wave_dir = wave_dir if wave_dir is not None else get_waveforms_dir()

    # existing_related="" forces fresh related-artist extraction --
    # new content at this path means the previous episode's
    # related-artist guess shouldn't be carried over. force=True is
    # otherwise irrelevant to analyze_one_track's own behavior: it
    # always recomputes waveform/cue points when called directly.
    row = (
        track.id, track.filepath, track.filename, track.duration_seconds,
        track.title, artist_obj.name, "",
    )
    # New content at this path: the calculated markers rebind to it (protection that applied to
    # the replaced audio is superseded and audited by the cue-marker authority).
    # ``prepared`` is passed only when there is one: a long-lived worker that loaded the previous release's
    # analyze_one_track keeps working until it is restarted.
    analyzed = analyze_one_track(row, cfg_values, wave_dir, force=True, media_replaced=not (immutable_path or known),
                                 **({} if prepared is None else {"prepared": prepared}))

    if not analyzed:
        if prepared is not None:
            raise CommandError(f"the validated analysis could not be applied: {analyzed.waveform_error or analyzed.reason}")
        code.settle(track.pk)
        from library.services.media_review import REFUSED_CODES
        refused = getattr(analyzed, "code", "") in REFUSED_CODES      # otherwise it says nothing about the file
        if refused and withdraw:
            from library.management.commands.import_songs import NOT_DECODABLE, read_decodable
            problem = read_decodable(filepath)[2]
            if problem.startswith(NOT_DECODABLE):        # the analysis can fail for other reasons, too
                _register_undecodable(filepath, getattr(analyzed, "source", None) or witness, defaults, problem)
        raise AnalysisFailed(
            f"Track row synced (id={track.id}) but analysis failed -- "
            f"check the file is readable by ffmpeg: {filepath}", track.pk, getattr(analyzed, "source", None) or witness,
            problem=(analyzed.reason or "the analysis failed") if refused else "",
        )

    return code.settle(track.pk, prepared.identity if prepared is not None else None, track,
                       getattr(analyzed, "audio_revision", None)), created


class _Isrc:
    """What becomes of the ISRC when a file is synced: the file's fills an empty one, a different one is reported and not taken, and
    a Track whose file is proven to hold other audio than before does not keep the code of the earlier one (docs/ISRC.md).

    Made before the Track is registered, while its row and waveform still tell about the earlier audio. ``same``: the caller
    guarantees that a Track which is there already is this very recording's."""

    def __init__(self, filepath, witness, code, *, same):
        self.path, self.code, self.witness, self.same = str(filepath), code or "", witness, same
        self.pk, self.had, self.earlier = None, "", {}
        track = Track.objects.filter(filepath=self.path).first()
        if track is not None:
            self.pk, self.had = track.pk, track.isrc
            if track.isrc and not same:
                self.earlier = isrc.earlier_waveform(track)
                self.same = audio_identity.same_witness(self.earlier.get("source"), witness) or _accepted(track, witness)

    def settle(self, track_id, identity=None, track=None, revision=None):
        """``identity``: of the audio of the synced file. Without one, it is that of the waveform, if that is of this file.
        ``revision``: of the audio that the analysis measured, which a conversion to FLAC keeps. Returns ``track``.

        Nothing is changed unless the Track still has the synced file, and the code it had when the sync began. Both are checked
        under the lock that every delivery and move of the file takes, with the row locked against an operator's edit."""
        using = router.db_for_write(Track)
        row, code, why = None, None, "the file is being delivered or moved"
        try:
            with transaction.atomic(using=using):
                path = Track.objects.using(using).filter(pk=track_id).values_list("filepath", flat=True).first()
                if path is None:
                    return track                             # deleted meanwhile
                source_paths.acquire(path, using, timeout_ms=source_paths.REGISTRATION_LOCK_TIMEOUT_MS)
                row = Track.objects.using(using).select_for_update(of=("self",)).filter(pk=track_id, filepath=path).first()
                if row is not None and self._is_synced(row, revision):
                    code = self._settle(row, identity, using)
                else:
                    why = "the file or its Track changed again during the sync"
        except OperationalError:
            code = None
        if code is None:
            self._unsettled(track_id, why)
            code = Track.objects.filter(pk=track_id).values_list("isrc", flat=True).first()
        if track is not None and code is not None:
            track.isrc = code
        return track

    def _is_synced(self, row, revision):
        """The Track's file is the one whose tags were read, or the FLAC that this sync's analysis made of it."""
        if row.filepath == self.path and audio_identity.same_witness(self.witness, audio_identity.stat_source(row.filepath)):
            return True
        return bool(revision) and waveform_cache.measured_audio_revision(row) == revision

    def _settle(self, row, identity, using):
        if row.isrc != (self.had if row.pk == self.pk else ""):
            # Somebody else has set or removed it since. What the file says is at most worth a remark.
            code, said = (row.isrc, isrc.decide(row.isrc, self.code)[1]) if row.isrc else ("", "")
            audio = isrc.SAME
        else:
            audio = isrc.SAME if self.same or not row.isrc else isrc.compare(self.earlier.get("audio_identity"), identity or self._measured(row))
            code, said = isrc.decide(row.isrc, self.code, audio)
        if code != row.isrc:
            Track.objects.using(using).filter(pk=row.pk).update(isrc=code)
        if said:
            isrc.report(row, said, before=row.isrc, after=code, path="sync_track_file", uncertain=audio == isrc.UNKNOWN)
        return code

    def _measured(self, row):
        now = waveform_cache.validate(row).payload or {}
        return now.get("audio_identity") if audio_identity.same_witness(now.get("source"), audio_identity.stat_source(row.filepath)) else None

    def _unsettled(self, track_id, why):
        row = Track.objects.filter(pk=track_id).first()
        if row is None or self.same or not self.had or row.isrc != self.had or isrc.normalize(row.isrc) == self.code:
            return                                           # nothing was in question; an empty one is filled by the next sync
        isrc.report(row, f"{why}, so it was not decided whether its ISRC {row.isrc} belongs to the file; it was kept. Check it",
                    before=row.isrc, after=row.isrc, path="sync_track_file", uncertain=True)


def _register_unanalyzed(filepath, witness, defaults, found):
    """Validate the file, and only then give it its Track, in one step with what an analysis would have changed: no waveform and no
    cue point of the audio before counts for it. It plays from its beginning to its end until the background analyzer has
    measured it.

    ``found``: receives the identity of the audio. A file whose audio does not decode is registered, so that Media review lists it, but not Ready to Air, whatever the Track was
    before: that was for other audio. The next good delivery sets it again."""
    from library.management.commands.import_songs import NOT_DECODABLE, NOT_DECODED, read_decodable
    track = Track.objects.filter(filepath=str(filepath)).first()
    if track is not None and track.next_start_seconds is not None and waveform_cache.validate(track).status == waveform_cache.TRUSTED:
        return _register(filepath, witness, defaults, exact=True, keep_accepted=True)     # analyzed already: it is exactly this file
    problem = read_decodable(filepath, found)[2]
    if problem and not problem.startswith((NOT_DECODABLE, NOT_DECODED)):
        raise CommandError(f"{filepath} {problem}; no Track was registered or updated")
    if problem:
        _register_undecodable(filepath, witness, defaults, problem)
    return _register_reset(filepath, witness, defaults)


def _accepted(track, witness) -> bool:
    """An operator has accepted exactly this recording as it is (docs/MEDIA_REVIEW.md)."""
    from library.services import media_review
    review = media_review.current(track.pk)
    return review is not None and review.decision == media_review.D.ACCEPTED and media_review.still_applies(review, track, witness)


def _register_undecodable(filepath, witness, defaults, problem):
    """Always raises ``AnalysisFailed``. The Track is registered, but not Ready to Air. Only an operator's acceptance of exactly this
    recording (docs/MEDIA_REVIEW.md) leaves it as it is; that a check has looked at the file is none."""
    from library.management.commands.import_songs import NOT_DECODABLE
    said = problem if problem.startswith(NOT_DECODABLE) else ""

    def accepted(track):
        if _accepted(track, witness):
            raise AnalysisFailed(f"The audio of Track {track.pk} {'does not decode' if said else 'could not be decoded now'}; an operator has "
                                 f"accepted this recording, so the Track stays as it is: {filepath}", track.pk, witness, problem=said)
    track, _ = _register_reset(filepath, witness, {**defaults, "ready2air": False}, unless=accepted)
    why = "check the file is readable by ffmpeg" if said else f"{problem}, which says nothing about the file"
    raise AnalysisFailed(f"Track row synced (id={track.pk}) but analysis failed -- {why}: {filepath}. The Track is not Ready to Air", track.pk, witness, problem=said)


def _register_reset(filepath, witness, defaults, unless=None):
    """Register the file without anything that was measured on the audio before, and ask for its analysis."""
    from library.services import cue_markers
    with transaction.atomic():
        track, created = _register(filepath, witness, defaults, exact=True, unless=unless, keep_accepted=True)
        if not created and _accepted(track, witness):    # the same recording: its cue points are not of other audio
            cue_markers.request_analysis(Track.objects.filter(pk=track.pk))
            return track, created
        outcome = cue_markers.apply_calculation(
            track.pk, {"cue_in_seconds": 0.0, "next_start_seconds": None, cue_markers.CUE_OUT: None},
            basis_revision=cue_markers.snapshot(track.pk)["cue_marker_revision"], media_replaced=True, duration=track.duration_seconds)
        if not outcome.ok:
            raise CommandError(f"{filepath}: its cue points could not be reset ({outcome.error or outcome.conflict}); no Track was "
                               f"registered or updated")
        cue_markers.request_analysis(Track.objects.filter(pk=track.pk))
    track.refresh_from_db()
    return track, created


class AnalysisFailed(CommandError):
    """The Track is registered with a file that could not be analyzed."""

    def __init__(self, message, track_id, source, problem=""):
        super().__init__(message)
        self.track_id, self.source, self.problem = track_id, source, problem


class _PathBusy(Exception):
    """The path's registration lock was not obtained within the bounded wait."""


def _matches_expected(witness, expected) -> bool:
    """The stat_source witness is exactly the caller's verified entry (see ``expected_witness``)."""
    try:
        dev, ino, size, mtime_ns, ctime_ns, _kind = expected
    except (TypeError, ValueError):
        return False
    return isinstance(witness, dict) and (witness.get("dev"), witness.get("ino"), witness.get("size"),
                                          witness.get("mtime_ns"), witness.get("ctime_ns")) == (
        dev, ino, size, mtime_ns, ctime_ns)


def _register(filepath, witness, defaults, *, immutable_path=False, expected_witness=None, adopt_track_id=None,
              bind=None, exact=False, unless=None, keep_accepted=False):
    """update_or_create the path's Track holding its registration lock, if the file is still the one read. ``exact``: its change
    time counts, too. ``unless(track)``: raises if the Track that is there already must stay as it is.
    ``keep_accepted``: a recording that an operator accepted as it is keeps its Ready to Air, on or off."""
    using = router.db_for_write(Track)
    try:
        with transaction.atomic(using=using):
            try:
                source_paths.acquire(filepath, using, timeout_ms=source_paths.REGISTRATION_LOCK_TIMEOUT_MS)
            except OperationalError as exc:
                # getattr: a worker that loaded the previous release's source_paths keeps working until restarted.
                if isinstance(exc, getattr(source_paths, "PathFenced", ())):
                    raise CommandError(f"{filepath}: {exc}; no Track was registered or updated") from exc
                raise _PathBusy from exc
            current = audio_identity.stat_source(filepath)
            if current is None:
                raise CommandError(
                    f"{filepath} disappeared before its Track could be registered (recalled or removed); "
                    f"no Track was registered or updated"
                )
            if expected_witness is not None and not _matches_expected(current, expected_witness):
                raise CommandError(
                    f"{filepath} is not the verified file (it changed before registration); no Track was "
                    f"registered or updated"
                )
            if not (audio_identity.same_witness if exact else audio_identity.same_content_witness)(witness, current):
                raise CommandError(
                    f"{filepath} changed while its metadata was being read; no Track was registered or "
                    f"updated -- sync it again"
                )
            if expected_witness is not None:
                existing = Track.objects.filter(filepath=str(filepath)).first()
                if existing is not None and existing.pk != adopt_track_id:
                    raise CommandError(
                        f"{filepath} already belongs to Library Track {existing.pk}, which is not this "
                        f"recording's; it was not adopted and nothing was registered"
                    )
                track, created = (existing, False) if existing is not None else (
                    Track.objects.create(filepath=str(filepath), **defaults), True)
                if bind is not None:
                    bind(track, created)
                return track, created
            if (unless is not None or keep_accepted) and (
                    existing := Track.objects.select_for_update(of=("self",)).filter(filepath=str(filepath)).first()):
                if unless is not None:
                    unless(existing)
                if keep_accepted and _accepted(existing, current):
                    defaults = {**defaults, "ready2air": existing.ready2air}
            if immutable_path:
                return Track.objects.get_or_create(filepath=str(filepath), defaults=defaults)
            return Track.objects.update_or_create(filepath=str(filepath), defaults=defaults)
    except _PathBusy as exc:
        raise CommandError(
            f"{filepath} is locked by a concurrent recall or cleanup (not obtained within "
            f"{source_paths.REGISTRATION_LOCK_TIMEOUT_MS} ms); no Track was registered or updated -- sync it again"
        ) from exc.__cause__


class Command(BaseCommand):
    help = (
        "Sync exactly one file into the library and force fresh analysis. "
        "Built for ingestion pipelines (e.g. syndicated show fetchers) that "
        "write or replace a file at a known path under LIBRARY_ROOT and need "
        "the Track row's tags AND waveform/cue points to reflect the new "
        "content immediately -- unlike import_songs, which leaves analysis "
        "fields stale on a same-path re-import, and unlike analyze_tracks' "
        "default scope, which skips tracks that already have a (possibly "
        "stale) next_start_seconds."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "filepath",
            help="Full path to the file, already written under LIBRARY_ROOT/<category_code>/.",
        )

    def handle(self, *args, **options):
        from library.services import analyzer_admission
        waits = ""
        try:
            try:
                # The analyzer's work, so it needs the analyzer's lock: an update must be able to see it, and to keep it out.
                with analyzer_admission.admitted(patience=LOCK_PATIENCE_SECONDS):
                    track, created = sync_track_file(options["filepath"], withdraw=True)
            except analyzer_admission.NotAdmitted as exc:
                waits = str(exc)
                track, created = sync_track_file(options["filepath"], leave_analysis=True)
        except AnalysisFailed as exc:
            # The file is in place already and there is no job that says so: Media review lists what the check finds.
            from library.services import integrity_checks
            integrity_checks.request_after_refusal(exc.track_id, exc.source, problem=exc.problem)
            raise
        self.stdout.write(
            f"{'Created' if created else 'Updated'} track {track.id} "
            f"({track.category.code}/{Path(track.filepath).name}) and "
            + (f"left its analysis to the background analyzer. {waits}" if waits else "refreshed analysis.")
        )
