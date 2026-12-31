import time
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from library.models import AnalysisConfig, Track
from library.services import audio_identity, cue_markers, media_publication, stereo_analysis, waveform_cache
from library.services.related_artists import extract_credited_artists, merge_related_artists
# Aliased on import: this file uses `existing_artist_names_casefolded`
# as a parameter/local-variable name everywhere below (analyze_one_
# track's own signature), so importing the loader under the SAME name
# would shadow it -- `existing_artist_names_casefolded()` inside the
# `if existing_artist_names_casefolded is None:` branch would then try
# to call None (or raise UnboundLocalError), not the loader function.
from library.services.related_artists import existing_artist_names_casefolded as load_existing_artist_names_casefolded


def repick_cue_points_from_json(json_path, next_start_db, cue_in_db, cue_in_min):
    """Fast-path cue-point re-evaluation: read a track's already-computed
    envelope out of its waveform JSON and apply fresh thresholds without
    another ffmpeg decode. Returns `(next_start, cue_in, payload)` where
    the third value is the loaded JSON with `next_start`/`cue_in_seconds`
    replaced in place -- callers write it back to disk so the JSON stays
    consistent with the DB.

    Raises `LookupError` when the JSON pre-dates envelope persistence
    (older than analyze_tracks's envelope save) so the caller can decide
    to fall back to a full re-analyze. Any other IO/parse failure raises
    the underlying exception -- upstream should treat it as
    "skip this track, log, keep going."

    Extracted so both the /categories/repick-cue-points endpoint and a
    future CLI command can share exactly the same
    load-envelope-apply-thresholds pipeline -- if we drift the two
    apart, cue points from the two paths could disagree, which would be
    a very frustrating bug to track down."""
    import json as _json
    payload = _json.loads(Path(json_path).read_text(encoding="utf-8"))
    next_start, cue_in = repick_from_payload(payload, next_start_db, cue_in_db, cue_in_min)
    payload["next_start"] = next_start
    payload["cue_in_seconds"] = cue_in
    return next_start, cue_in, payload


def repick_from_payload(payload, next_start_db, cue_in_db, cue_in_min):
    """Cue In and Next Start from an already-validated cache payload's envelope (see
    library.services.waveform_cache): ``(next_start, cue_in)``. LookupError without envelope.

    An envelope known to be too low (stereo_analysis.threshold_shift) is compared with thresholds lowered as much, but
    never below digital silence, which is not lowered."""
    times = payload.get("envelope_times")
    envelope_db = payload.get("envelope_db")
    if not times or not envelope_db:
        raise LookupError(
            "waveform cache has no envelope data -- "
            "pre-envelope-persistence file, needs a full re-analyze"
        )
    duration = payload.get("analysis_duration")
    shift = stereo_analysis.threshold_shift(payload)
    if shift:
        next_start_db, cue_in_db = (max(stereo_analysis.DB_FLOOR, value + shift) for value in (next_start_db, cue_in_db))
    next_start = detect_next_start(times, envelope_db, duration, next_start_db)
    cue_in = detect_cue_in(times, envelope_db, duration, cue_in_db, cue_in_min)
    return next_start, cue_in


# Lossless formats without native metadata support -- normalize to
# FLAC at analysis time so the library ends up single-format and
# tag-friendly. Kept in sync with fix_unknown_artists.TRANSCODE_EXTS.
TRANSCODE_TO_FLAC_EXTS = {".wav", ".aif", ".aiff"}


def apply_category_thresholds(base_cfg_values, next_start_override, cue_in_override):
    """Overlay per-Category `next_start_threshold_db_override` and
    `cue_in_threshold_db_override` on top of the base AnalysisConfig
    tuple. Either override may be None (meaning "use the global"),
    in which case the base value passes through unchanged.

    Extracted as a standalone helper so all three callers of
    analyze_one_track (this command's bulk loop, sync_track_file, and
    api_track_reanalyze) resolve overrides the same way. Analyzer
    itself stays domain-pure: it takes threshold values and doesn't
    know or care where they came from.

    Returns a fresh tuple in the exact shape analyze_one_track already
    destructures (sample_rate, window_seconds, target_points,
    next_start_db, cue_in_db, cue_in_min)."""
    (sample_rate, window_seconds, target_points,
     next_start_db, cue_in_db, cue_in_min) = base_cfg_values
    if next_start_override is not None:
        next_start_db = float(next_start_override)
    if cue_in_override is not None:
        cue_in_db = float(cue_in_override)
    return (sample_rate, window_seconds, target_points,
            next_start_db, cue_in_db, cue_in_min)


def detect_next_start(times, envelope_db, duration, threshold_db):
    if not times or not envelope_db:
        return None

    last_loud = None
    for idx in range(len(envelope_db) - 1, -1, -1):
        if envelope_db[idx] > threshold_db:
            last_loud = idx
            break

    if last_loud is None:
        return float(duration) if duration is not None else None

    if last_loud + 1 < len(times):
        t = times[last_loud + 1]
    else:
        t = times[last_loud]

    if duration is not None and t > duration:
        t = float(duration)
    return float(t)


def detect_cue_in(times, envelope_db, duration, threshold_db, min_seconds):
    if not times or not envelope_db:
        return None

    first_loud = None
    for idx, db in enumerate(envelope_db):
        if db > threshold_db:
            first_loud = idx
            break

    if first_loud is None:
        return 0.0 if duration is not None else None

    t = times[first_loud]
    t = max(0.0, t)
    if duration is not None and t > duration:
        t = float(duration)
    if t < min_seconds:
        t = 0.0
    return float(t)


def get_waveforms_dir():
    from django.conf import settings as django_settings
    wave_dir = Path(getattr(django_settings, "WAVEFORMS_DIR", "/srv/isadoraair/waveforms"))
    wave_dir.mkdir(parents=True, exist_ok=True)
    return wave_dir


class AnalysisOutcome:
    """What one analysis did: truthy when the Track was analyzed (decode and envelope succeeded),
    with the cue-marker authority's result for the calculated markers (``markers``).

    r0124: being analyzed does not mean a new waveform was installed. ``promotion`` is set only when
    the new cache was promoted (``waveform_installed``); otherwise ``waveform_error`` says why the
    previous cache was kept. ``audio_problem`` says why the decoded audio could not be identified
    (the new cache is then displayable but never trusted); empty when it was identified.
    ``code`` classifies a refusal (library.services.analysis_jobs), ``source`` is the witness of the
    file that was tried and ``backend`` the analysis that tried it."""

    def __init__(self, analyzed, markers=None, reason="", promotion=None, waveform_error="", audio_problem="",
                 duration=None, audio_revision=None, code="", source=None, backend="", override_expired=False,
                 verification=None, integrity_report=None):
        self.analyzed, self.markers, self.reason, self.promotion = analyzed, markers, reason, promotion
        self.waveform_error, self.audio_problem = waveform_error, audio_problem
        self.duration, self.audio_revision = duration, audio_revision
        self.code, self.source, self.backend = code, source, backend
        self.override_expired = override_expired         # the markers had changed since it was confirmed
        self.verification = verification                 # only a range-verified analysis has one (range_analysis)
        self.integrity_report = integrity_report         # what the inspector found, if it was asked

    @property
    def waveform_installed(self) -> bool:
        return self.promotion is not None

    def __bool__(self):
        return self.analyzed

    def __repr__(self):
        return f"AnalysisOutcome(analyzed={self.analyzed!r}, reason={self.reason!r})"


def _clear_processed_analysis_request(track_id, basis, *, expected_path=None):
    """Clear only the explicit request this analysis actually observed.

    A newer click while this run is decoding writes a different timestamp and
    therefore survives for the next timer pass.  Terminal decode/publication
    outcomes clear only the explicit request. A missing Next Start independently
    keeps a Track eligible. A D4-P failure can require that the Track still refers
    to the path it tried, so a relocation does not consume the request.
    """
    requested_at = basis.get("analysis_requested_at")
    if requested_at is not None:
        requested = Track.objects.filter(id=track_id, analysis_requested_at=requested_at)
        if expected_path is not None:
            requested = requested.filter(filepath=expected_path)
        requested.update(analysis_requested_at=None)


def analyze_one_track(row, cfg_values, wave_dir, force, existing_artist_names_casefolded=None, *,
                      media_replaced=False, source=cue_markers.SOURCE_ANALYSIS, requested_by=None,
                      override=(), override_confirmed=False, keep_previous_waveform=False, update_track_metadata=True,
                      prepared=None, on_stage=None, override_revision=None, cue_out_settings=None, backend=None,
                      range_fallback=False, keep_markers=False):
    """Analyze exactly one track (waveform + cue points + related artists),
    writing results directly to the DB and a waveform JSON file. `row` is
    (track_id, filepath, filename, duration, title, artist_name,
    existing_related) -- the same shape as the bulk command's own
    `.values_list(...)` rows, so both the command's loop and a one-off
    caller (e.g. right after a fresh upload, see library/views.py's
    api_library_upload) share this one code path instead of the upload
    path needing its own copy of this logic. Returns True if analyzed,
    False if skipped (missing file or decode failure).

    `existing_artist_names_casefolded` gates extract_credited_artists's
    bare '&'/'and' split -- pass the bulk-loaded set when calling this
    in a loop (see this command's handle()); a single-track caller
    (api_track_reanalyze, sync_track_file) can leave it None and this
    loads it itself with one extra query, which is fine off a hot loop.

    Cue In and Next Start reach the Track only through the cue-marker authority, checked
    against the marker revision read here, before the (long) decode: a marker an operator
    edited meanwhile wins, and a protected (locked or historical) marker is preserved unless
    ``media_replaced`` (the caller just published new audio at this Track) or an operator's
    confirmed ``override``. ``override_revision`` is the marker revision that confirmation was given
    for: if it is no longer the one read here, the analysis goes on without the override. Returns an
    AnalysisOutcome (truthy when analyzed).

    The outputs are bound to a source witness. The analysis (D4-P, library.services.stereo_analysis) requires
    strict identity and a complete stereo result, then pairs the M2 cache promotion with the marker and
    metadata transaction. If a Track changes during decoding or publication, another pass can analyze the
    current file.

    ``prepared`` (library.services.media_publication) is a strict decode of exactly this file made
    before it was published. Nothing is decoded here; the markers, metadata and
    waveform are then one publication, and the promotion is handed back to the caller, whose
    transaction decides it.

    ``cue_out_settings``: the automatic Cue Out settings (library.services.cue_out); default: the Track's own now.
    An analysis that finds none clears an earlier automatic one.

    ``backend`` is ignored. There is one analysis since r0197, but a service that an update does not restart may still
    name the retired one here.

    ``range_fallback``: if D4-P refuses the file's contents, analyze its audio range where that can be verified
    (library.services.range_analysis). Only the background worker asks for this, and it always starts with this
    release's modules. Every other caller stays strict.

    ``keep_markers``: only the waveform. The caller has proven that the audio is the one the cue points were set for.

    ``on_stage(name)`` is told when converting, analyzing and publishing begin.

    Services that an update does not restart load this file beside the older library modules they already
    hold: nothing introduced later than r0171 may be imported here (read new attributes with getattr), except
    library.services.cue_out, which imports nothing of the application itself."""
    from library.services import cue_out
    (sample_rate, window_seconds, target_points,
     next_start_db, cue_in_db, cue_in_min) = cfg_values
    track_id, filepath, filename, duration, title, artist_name, existing_related = row
    basis = cue_markers.snapshot(track_id)
    if basis is None:
        return AnalysisOutcome(False, reason="Track not found", code="track_gone")
    # One revision decides both: whether the confirmation still holds, and (below) whether the result is stale.
    override_expired = bool(override) and override_revision not in (None, basis["cue_marker_revision"])
    if override_expired:
        override, override_confirmed = (), False

    backend = "d4p"
    fenced = None if prepared is not None else media_publication.blocked(filepath)
    if fenced:
        return AnalysisOutcome(False, reason=fenced, code="publication_pending")   # an explicit request stays pending

    stage = on_stage or (lambda name: None)
    if Path(filepath).suffix.lower() in TRANSCODE_TO_FLAC_EXTS:
        # A WAV or AIFF becomes a FLAC, and that is analyzed. The original stays until all of it is published.
        def analyze(new_row, prepared):
            return analyze_one_track(
                new_row, cfg_values, wave_dir, force, existing_artist_names_casefolded, media_replaced=media_replaced,
                source=source, requested_by=requested_by, override=override, override_confirmed=override_confirmed,
                update_track_metadata=update_track_metadata, prepared=prepared, on_stage=on_stage,
                override_revision=override_revision, cue_out_settings=cue_out_settings, keep_markers=keep_markers)
        stage("converting")
        from library.services import flac_conversion
        try:
            outcome = flac_conversion.convert_in_place(
                row, analyze, revision=basis["cue_marker_revision"], backend=backend,
                parameters=(sample_rate, window_seconds, target_points))
            outcome.override_expired = outcome.override_expired or override_expired
            return outcome
        except flac_conversion.Refused as exc:
            print(f"  Track {track_id}: not converted: {exc}")
            if exc.code not in ("not_admitted", "publication_pending", "on_air", "source_changed"):
                _clear_processed_analysis_request(track_id, basis, expected_path=filepath)
            return AnalysisOutcome(False, reason=str(exc), code=exc.code, source=audio_identity.stat_source(filepath), backend=backend)
    fp = Path(filepath)

    if not fp.is_file():
        print(f"  Missing file for track {track_id}: {filepath}")
        _clear_processed_analysis_request(track_id, basis, expected_path=filepath)
        return AnalysisOutcome(False, reason="missing file", code="missing_file", backend=backend)
    started_ns = time.time_ns()
    witness_before = audio_identity.stat_source(fp)
    tried = {"source": witness_before, "backend": backend}
    stage("analyzing")

    tail = flac = verification = report = None
    if prepared is not None:
        if (sample_rate, window_seconds, target_points) != prepared.parameters:
            return AnalysisOutcome(False, reason="the analysis settings changed while the file was validated")
        if not audio_identity.same_content_witness(prepared.witness, witness_before):
            return AnalysisOutcome(False, reason="the file is not the one that was validated")
        started_ns, witness = prepared.started_ns, witness_before
        times, envelope_db = prepared.times, prepared.envelope_db
        samples_left, samples_right = prepared.samples_left, prepared.samples_right
        identity = prepared.identity
        window_seconds = getattr(prepared, "window_seconds", None) or window_seconds
        tail, flac = getattr(prepared, "tail", None), getattr(prepared, "native_flac", None)
        verification = getattr(prepared, "verification", None)
    else:
        began, result = time.monotonic(), None
        try:
            result = stereo_analysis.analyze(fp, witness_before, sample_rate, window_seconds, target_points)
        except stereo_analysis.AnalysisFailed as exc:
            code, reason = getattr(exc, "code", "undecodable"), str(exc)
            if range_fallback and code in stereo_analysis.CONTENT_CODES:
                from library.services import range_analysis
                found = range_analysis.after_refusal(
                    exc, fp, witness_before, sample_rate, window_seconds, target_points,
                    timeout=audio_identity.DEFAULT_TIMEOUT_SECONDS - (time.monotonic() - began))
                result, verification, report = found.result, found.verification, found.report
                code, reason = found.code, found.reason
                tried["integrity_report"] = report
        if result is None:
            print(f"  Track {track_id}: D4-P analysis failed: {reason}")
            # Consume only the request for the file that failed.
            if audio_identity.same_witness(witness_before, audio_identity.stat_source(fp)):
                _clear_processed_analysis_request(track_id, basis, expected_path=filepath)
            return AnalysisOutcome(False, reason=reason, audio_problem=reason, code=code, **tried)
        witness = audio_identity.stat_source(fp)
        if not audio_identity.same_witness(witness_before, witness):
            return AnalysisOutcome(False, reason="source changed during analysis", code="source_changed", **tried)
        times, envelope_db = result.times, result.envelope_db
        samples_left, samples_right = result.samples_left, result.samples_right
        identity = result.identity
        # Shorter for short audio; recorded in the cache. An analyzer loaded before r0174 used the configured one.
        window_seconds = getattr(result, "window_seconds", window_seconds)
        tail, flac = getattr(result, "tail", None), getattr(result, "native_flac", None)
        if not waveform_cache.identity_consistent(identity, times[-1], window_seconds):
            _clear_processed_analysis_request(track_id, basis, expected_path=filepath)
            return AnalysisOutcome(False, reason="strict audio identity and analysis lengths disagree",
                                   code="inconsistent_length", **tried)

    analysis_duration = times[-1]
    effective_duration = analysis_duration if analysis_duration else (float(duration) if duration else None)
    next_start = detect_next_start(times, envelope_db, effective_duration, next_start_db)
    cue_in = detect_cue_in(times, envelope_db, effective_duration, cue_in_db, cue_in_min)

    # Deliberately no filename-based extraction here -- once a track
    # has human-readable title/artist (either genuinely tagged, or
    # already backfilled by the upload/import fallback-metadata path;
    # see related_artists.resolve_fallback_metadata), those DB fields
    # are the only extraction source. Inspecting the filename here too
    # would be a second, potentially-conflicting source of truth for a
    # normally-tagged track.
    #
    # force controls whether we RE-RUN discovery, never whether a
    # discovery is allowed to REPLACE what's already there --
    # merge_related_artists only ever appends, so a forced reanalyze
    # (or the /track/<pk>/ Reanalyze Track action, which calls this
    # with force=True) can never erase a manually-entered related
    # artist, even one this extractor wouldn't have found on its own.
    update_fields = {}
    if update_track_metadata:
        if force or not existing_related:
            if existing_artist_names_casefolded is None:
                existing_artist_names_casefolded = load_existing_artist_names_casefolded()
            discovered = extract_credited_artists(
                artist_name, title, artist_name,
                existing_artist_names_casefolded=existing_artist_names_casefolded,
            )
            update_fields["related_artists"] = merge_related_artists(
                existing_related, discovered, primary_artist_name=artist_name,
            )
        else:
            update_fields["related_artists"] = existing_related

        if effective_duration and effective_duration != duration:
            update_fields["duration_seconds"] = effective_duration

    # A detector that found nothing writes nothing: a failed detection never nulls a marker.
    calculated = {name: value for name, value in (("cue_in_seconds", cue_in), ("next_start_seconds", next_start))
                  if value is not None}
    calculated |= cue_out.calculation(tail, identity, cue_out_settings or cue_out.settings_for_track(track_id))
    audio_revision = audio_identity.revision(identity)
    if verification is not None:
        audio_revision = audio_identity.measured_revision(identity)
    payload = None
    if samples_left and samples_right:
        payload = waveform_cache.build_payload(
            track_id, identity=identity, source=witness, analysis={
                "sample_rate": int(sample_rate), "window_seconds": float(window_seconds),
                "waveform_points": int(target_points)},
            writer="analysis", started_ns=started_ns, analysis_duration=analysis_duration, times=times,
            envelope_db=envelope_db, samples_left=samples_left, samples_right=samples_right,
            envelope_method=stereo_analysis.ENVELOPE_METHOD,
        )
        if tail is not None:
            payload["tail"] = tail       # an extra key: earlier releases read such a cache unchanged
        if verification is not None:
            payload["verification"] = verification
        if flac is not None:
            payload["native_flac"] = flac       # the same; library.services.native_flac reads it, and nothing decides by it

    promotion, waveform_error = None, ""
    stage("publishing")
    try:
        # The cache and the calculated markers are one publication.
        # The lease keeps another writer from replacing the cache before we
        # either commit the database changes or restore the previous cache.
        with transaction.atomic():
            current = (Track.objects.select_for_update().filter(pk=track_id)
                       .values_list("filepath", flat=True).first())
            if current != filepath or not audio_identity.same_witness(witness, audio_identity.stat_source(fp)):
                return AnalysisOutcome(False, reason="Track source changed before publication",
                                       code="source_changed", **tried)

            marker_result = cue_markers.Result(track_id=track_id) if keep_markers else cue_markers.apply_calculation(
                track_id, calculated, basis_revision=basis["cue_marker_revision"], source=source,
                requested_by=requested_by, override=override, override_confirmed=override_confirmed,
                media_replaced=media_replaced, audio_revision=audio_revision, duration=effective_duration,
            )
            if not marker_result.ok:
                if marker_result.error or prepared is not None:
                    raise waveform_cache.PromotionRefused(
                        "marker_authority", marker_result.error or marker_result.conflict)
                print(f"  Track {track_id}: calculated cue markers not applied: "
                      f"{marker_result.conflict or marker_result.error}")
            if payload is None:
                waveform_error = "stereo audio did not decode into a displayable waveform"
            else:
                promotion = waveform_cache.promote(track_id, payload, wave_dir, expected_source=witness, keep_previous=True)
                update_fields["waveform_path"] = str(promotion.path)
            if update_fields:
                Track.objects.filter(id=track_id).update(**update_fields)
            _clear_processed_analysis_request(track_id, basis)
    except BaseException as exc:
        if promotion is not None:
            promotion.undo()
        if isinstance(exc, (waveform_cache.PromotionRefused, waveform_cache.WaveformBusy, OSError)):
            return AnalysisOutcome(
                False, reason="waveform publication failed", waveform_error=str(exc), **tried,
                code="marker_refused" if getattr(exc, "code", "") == "marker_authority" else "operational")
        raise
    if prepared is not None:
        prepared.promotion = promotion
    elif promotion is not None and not keep_previous_waveform:
        try:
            promotion.discard()
        except OSError as exc:
            # The database and durable cache replacement have already committed.
            print(f"  Track {track_id}: waveform rollback copy could not be cleaned up: {exc}")
    if waveform_error:
        print(f"  Waveform cache for track {track_id} not replaced: {waveform_error}")
    return AnalysisOutcome(True, markers=marker_result, promotion=promotion, waveform_error=waveform_error,
                           duration=effective_duration, audio_revision=audio_revision, source=witness,
                           backend=backend, override_expired=override_expired, verification=verification,
                           integrity_report=report)


class Command(BaseCommand):
    help = "Analyze tracks: compute waveforms, detect cue-in and next-start points, extract related artists."

    def add_arguments(self, parser):
        parser.add_argument(
            "--force",
            action="store_true",
            help="Re-analyze all tracks now, even those already analyzed, without analysis jobs.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            help="Limit the number of tracks to analyze (0 = no limit).",
        )

    def handle(self, *args, **options):
        # Not above: services that an update does not restart load this file beside older library modules.
        from library.services import analysis_worker, analyzer_admission
        limit = options["limit"]
        if not options["force"]:
            # The background worker: durable jobs, one Track at a time (docs/ANALYSIS_JOBS.md).
            try:
                analysis_worker.run(stdout=self.stdout, limit=limit)
            except analyzer_admission.NoLock as exc:
                raise CommandError(str(exc)) from exc
            return
        try:
            with analyzer_admission.admitted():
                try:
                    self.analyze_everything(limit, analyzer_admission.held)
                finally:
                    # Requests that arrived meanwhile were refused the lock, and their wake file is gone.
                    analysis_worker.jobs._touch()
        except analyzer_admission.NotAdmitted as exc:
            raise CommandError(str(exc)) from exc

    def analyze_everything(self, limit, held):
        force = True
        media_publication.recover_all()
        cfg = AnalysisConfig.load()
        cfg_values = (
            cfg.analysis_sample_rate, cfg.analysis_window_seconds, cfg.waveform_points,
            cfg.next_start_threshold_db, cfg.cue_in_threshold_db, cfg.cue_in_min_seconds,
        )

        wave_dir = get_waveforms_dir()

        qs = Track.objects.filter(filepath__isnull=False).order_by("id")
        if limit:
            qs = qs[:limit]

        # Fetch category threshold overrides in the same query so we
        # don't need a per-track Category round-trip inside the loop.
        # Tracks with no category get None/None for the two extra
        # fields and fall through to the global AnalysisConfig
        # thresholds via apply_category_thresholds() below.
        tracks = list(qs.values_list(
            "id", "filepath", "filename", "duration_seconds",
            "title", "artist__name", "related_artists",
            "category__next_start_threshold_db_override",
            "category__cue_in_threshold_db_override",
        ))

        # The bare '&'/'and' credit split uses one shared artist set per nonempty run.
        existing_artist_names_casefolded = load_existing_artist_names_casefolded() if tracks else None

        total = len(tracks)
        self.stdout.write(f"Found {total} tracks to analyze.")

        analyzed = 0
        skipped = 0

        for full_row in tracks:
            if held():
                raise CommandError(f"An update holds the analyzer. Stopped after {analyzed + skipped} of {total} tracks; "
                                   "run this again when the update is done.")
            # A delivery interrupted during a long batch does not wait for the batch to end.
            media_publication.recover_all(prune=False)
            # Split the row: analyze_one_track takes the original 7-tuple
            # (id, filepath, filename, duration, title, artist_name,
            # existing_related); the trailing two entries are the
            # category-level overrides we tacked onto values_list above.
            analysis_row = full_row[:7]
            ns_override, ci_override = full_row[7], full_row[8]
            per_track_cfg = apply_category_thresholds(cfg_values, ns_override, ci_override)
            if analyze_one_track(analysis_row, per_track_cfg, wave_dir, force,
                                  existing_artist_names_casefolded=existing_artist_names_casefolded):
                analyzed += 1
            else:
                skipped += 1

            if (analyzed + skipped) % 50 == 0:
                self.stdout.write(
                    f"  ... analyzed={analyzed} skipped={skipped} "
                    f"remaining={total - analyzed - skipped}"
                )

        self.stdout.write(
            f"\nDone. Analyzed: {analyzed}, skipped: {skipped}"
        )
