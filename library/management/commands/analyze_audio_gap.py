"""Summarize the bounded audio-gap ring around an operator timestamp."""

import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from hardware.models import AudioPipeline
from library.services import audio_gap_events, audio_gap_history


def _nested(record, *keys):
    value = record
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _finite_numbers(values):
    return [value for value in values if isinstance(value, (int, float))]


def _maximum_zero_delta_run(records, *keys):
    longest = current = 0
    for record in records:
        if _nested(record, *keys) == 0:
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return longest


#: The encoder's telemetry since r0194 ("probe 2"). Its audio arrives in blocks of about a second, so the age of the last
#: block and the time between two readings say nothing by themselves. Measured in normal operation: a block at most 1.7 s
#: old, and the least delay of five seconds at most 0.15 s above that of the five seconds before.
BLOCK_PROBE = 2
NO_AUDIO_MS = 2500
BEHIND_MS = 250
BEHIND_SECONDS = 5.0


def _in_blocks(record):
    return _nested(record, "post", "probe") == BLOCK_PROBE


def encoder_delays(records):
    """``[(wall time, milliseconds)]``: where the encoder's audio fell behind the clock and stayed behind, as after audio
    that was lost or stood still. Only for telemetry in blocks; an encoder that started again is not compared with itself
    before."""
    runs = {}
    for record in records:
        post = record.get("post")
        if _in_blocks(record) and all(isinstance(post.get(key), (int, float)) for key in ("timestamp", "source_time")):
            runs.setdefault((post.get("pid"), post.get("generation")), {})[post["timestamp"]] = post["source_time"]
    found = []
    for run in runs.values():
        lags = [(at, (at - source) * 1000) for at, source in sorted(run.items())]
        behind = False
        first = middle = last = 0
        for number, (at, _lag) in enumerate(lags):
            if at - lags[0][0] < BEHIND_SECONDS or lags[-1][0] - at < BEHIND_SECONDS:
                continue
            while lags[first][0] <= at - BEHIND_SECONDS:
                first += 1
            middle = number + 1
            while last < len(lags) and lags[last][0] <= at + BEHIND_SECONDS:
                last += 1
            step = min(lag for _, lag in lags[middle:last]) - min(lag for _, lag in lags[first:middle]) \
                if first < middle < last else 0
            if step >= BEHIND_MS and not behind:
                found.append((at, step))
            behind = step >= BEHIND_MS
    return sorted(found)


class Command(BaseCommand):
    help = "Summarize pre/ALSA/post-StereoTool diagnostic evidence around a heard gap."

    def add_arguments(self, parser):
        parser.add_argument(
            "timestamp",
            help="Local ISO timestamp, e.g. '2026-09-24 13:24:50'",
        )
        parser.add_argument("--window", type=float, default=15.0,
                            help="Seconds before/after timestamp (default: 15).")
        parser.add_argument("--path", default=str(audio_gap_history.HISTORY_DIR),
                            help="History folder, one segment, the folder of an unpacked capture, or an r0193 JSONL file (normally leave unchanged).")
        parser.add_argument("--no-journal", action="store_true",
                            help="Do not print nearby journal activity.")

    def handle(self, *args, **options):
        try:
            target_dt = datetime.fromisoformat(options["timestamp"])
        except ValueError as exc:
            raise CommandError(f"Invalid ISO timestamp: {exc}") from exc
        if timezone.is_naive(target_dt):
            target_dt = timezone.make_aware(target_dt, timezone.get_current_timezone())
        target_epoch = target_dt.timestamp()
        window = max(0.1, float(options["window"]))

        everything = audio_gap_history.read_records(Path(options["path"]))
        # Records of the audio chain have no kind; the others are session marks and the host's own readings.
        all_records = [record for record in everything if "kind" not in record]
        try:
            diagnostics_enabled = bool(
                AudioPipeline.objects.filter(pk=1).values_list(
                    "audio_gap_diagnostics_enabled", flat=True).first())
        except Exception:
            diagnostics_enabled = None
        if diagnostics_enabled is False:
            self.stdout.write(
                "Audio-gap diagnostics are currently disabled; any samples "
                "shown below are retained data from an earlier enabled run.")
        records = [
            record for record in all_records
            if abs(record["wall_ts"] - target_epoch) <= window
        ]
        if not records:
            if diagnostics_enabled is False or not all_records:
                self.stdout.write(
                    "Audio-gap diagnostics are not currently enabled or no "
                    "retained diagnostic data is available.")
            coverage = "none"
            if all_records:
                coverage = (
                    f"{datetime.fromtimestamp(all_records[0]['wall_ts']).astimezone().isoformat()} .. "
                    f"{datetime.fromtimestamp(all_records[-1]['wall_ts']).astimezone().isoformat()}"
                )
            self.stdout.write(f"No diagnostic samples in window; retained coverage: {coverage}")
        else:
            # With what lies just outside the window: a delay shows only in comparison.
            delays = [(at, step) for at, step in encoder_delays([
                record for record in all_records
                if abs(record["wall_ts"] - target_epoch) <= window + 2 * BEHIND_SECONDS])
                if abs(at - target_epoch) <= window]
            self._summarize(records, target_epoch, delays)
        around = [record for record in everything if abs(record["wall_ts"] - target_epoch) <= window]
        self._print_sessions(around)
        self._print_host(around)
        self._print_silences(target_epoch, window)

        if not options["no_journal"]:
            self._print_journal(target_dt, window)

    @staticmethod
    def _stamp(value):
        return datetime.fromtimestamp(value).astimezone().isoformat(timespec="milliseconds")

    def _print_sessions(self, records):
        sessions = {record["session"]: record for record in records if record.get("kind") == "session"}
        if len(sessions) > 1:
            self.stdout.write("the engine started again inside this window; counters are not comparable across a start:")
            for record in sessions.values():
                self.stdout.write(f"  session {record['session']} started {self._stamp(record['session_started'])}")

    def _print_host(self, records):
        """The seconds in which the host was under most pressure. Context, not a cause."""
        host = [record for record in records if record.get("kind") == "host"]
        if not host:
            return

        def strain(record):
            pressure = record.get("pressure_us") or {}
            return max([(pressure.get(key) or 0) / 1000 for key in ("cpu_some", "io_full", "memory_some")]
                       + [record.get("main_loop_late_ms") or 0, (record.get("engine") or {}).get("wait_ms_worst_thread") or 0])
        self.stdout.write(f"host pressure ({len(host)} seconds; the 5 worst; coincidence is not a cause):")
        for record in sorted(sorted(host, key=strain)[-5:], key=lambda item: item["wall_ts"]):
            pressure, engine = record.get("pressure_us") or {}, record.get("engine") or {}
            self.stdout.write(
                f"  {self._stamp(record['wall_ts'])} cpu={pressure.get('cpu_some')}us io={pressure.get('io_full')}us "
                f"memory={pressure.get('memory_some')}us busy={(record.get('cpu') or {}).get('busy_pct')}% "
                f"engine_loop_late={record.get('main_loop_late_ms')}ms engine_worst_thread_wait={engine.get('wait_ms_worst_thread')}ms "
                f"services={record.get('units_cpu_ms')}")

    def _print_silences(self, target_epoch, window):
        events = audio_gap_events.read_silence_events(start=target_epoch - window, end=target_epoch + window)
        self.stdout.write(f"silences at the mixer output: {len(events) or 'none logged'}")
        for event in events[-40:]:
            titles = " -> ".join(dict.fromkeys(f"{deck['title']} @{deck['position']}s" for side in ("at_start", "at_end")
                                               for deck in (event.get(side) or {}).get("decks", ())))
            self.stdout.write(f"  {self._stamp(event['started'])} {event['duration_ms']} ms {event['circumstance']} {titles}")

    def _summarize(self, records, target_epoch, delays=()):
        def values(*keys):
            return _finite_numbers(_nested(record, *keys) for record in records)

        def pre_event_deltas(record):
            """Return (arrival-advisory, media-continuity) deltas.

            Schema 2 records separate them directly. Schema 1 compatibility is
            retained for rings spanning an Engine restart: its combined latch
            is attributed to continuity only when the latched PTS/DISCONT
            fields say so; otherwise it is conservatively advisory.
            """
            if (record.get("schema") or 0) >= 2:
                return (
                    _nested(record, "pre", "arrival_jitter_delta") or 0,
                    _nested(record, "pre", "continuity_event_delta") or 0,
                )
            combined = _nested(record, "pre", "transient_delta") or 0
            pts_gap = _nested(record, "pre", "last_transient_pts_gap_ns")
            discont = _nested(record, "pre", "last_transient_discont")
            is_continuity = bool(discont) or (
                isinstance(pts_gap, (int, float)) and abs(pts_gap) >= 8_000_000
            )
            return (0 if is_continuity else combined,
                    combined if is_continuity else 0)

        intervals = values("sample_interval_ms")
        pre_level_age = values("pre", "level_age_ms")
        pre_buffer_age = values("pre", "buffer_age_ms")
        queue_time = values("queue", "level_time_ns")
        alsa_delay = values("alsa", "delay")
        post_age = values("post", "age_ms")
        post_frame_age = values("post", "frame_age_ms")
        post_interval = values("post", "frame_interval_ms")
        post_source_delta = values("post", "source_time_delta_ms")
        post_writer_interval = values("post", "writer_interval_ms")
        post_source_clock_gap = values("post", "source_clock_gap_ms")
        def post_arrival_jitter_delta(record):
            value = _nested(record, "post", "arrival_jitter_delta")
            if not isinstance(value, (int, float)):
                # Schema-2 compatibility for rings spanning the v5 restart.
                value = _nested(record, "post", "transient_delta")
            return value or 0

        def post_suspect(record):
            """Whether the encoder's audio came later than it normally does."""
            if _in_blocks(record):
                return (_nested(record, "post", "frame_age_ms") or 0) >= NO_AUDIO_MS
            return any((
                (_nested(record, "post", "frame_interval_ms") or 0) >= 100,
                (_nested(record, "post", "frame_age_ms") or 0) >= 150,
                post_arrival_jitter_delta(record) > 0,
                abs(_nested(record, "post", "source_clock_gap_ms") or 0) >= 8,
            ))

        post_arrival_jitter_deltas = [
            post_arrival_jitter_delta(record) for record in records]
        pre_deltas = [pre_event_deltas(record) for record in records]
        pre_arrival_jitter_count = sum(item[0] for item in pre_deltas)
        pre_continuity_count = sum(item[1] for item in pre_deltas)
        post_arrival_jitter_count = sum(post_arrival_jitter_deltas)

        alsa_starvation_records = [
            record for record in records
            if (
                (_nested(record, "alsa", "delay") is not None
                 and _nested(record, "alsa", "delay") < 1764)
                or (_nested(record, "alsa", "state") not in (None, "RUNNING"))
            )
        ]
        post_stall_records = [
            record for record in records
            if (_nested(record, "post", "frame_age_ms") or 0) >= (NO_AUDIO_MS if _in_blocks(record) else 150)
        ]
        # In blocks, late arrival is the normal case and no advice.
        post_advisory = bool(post_stall_records or delays or any(
            post_arrival_jitter_delta(record) for record in records if not _in_blocks(record)))
        boundary_records = [
            record for record in records
            if isinstance(record.get("alsa_boundaries"), dict)
        ]
        boundary_fault_samples = sum(
            (_nested(record, "alsa_boundaries", boundary,
                     "non_running_count") or 0)
            + (_nested(record, "alsa_boundaries", boundary,
                       "pointer_reset_count") or 0)
            for record in boundary_records
            for boundary in (
                "B_pre_capture", "C_post_playback", "D_post_capture")
        )

        start = datetime.fromtimestamp(records[0]["wall_ts"]).astimezone().isoformat()
        end = datetime.fromtimestamp(records[-1]["wall_ts"]).astimezone().isoformat()
        self.stdout.write(f"samples={len(records)} coverage={start} .. {end}")

        def range_text(name, vals, scale=1.0, unit=""):
            if vals:
                self.stdout.write(
                    f"{name}: min={min(vals) / scale:.3f}{unit} "
                    f"max={max(vals) / scale:.3f}{unit}")
            else:
                self.stdout.write(f"{name}: not retained")

        range_text("sampler interval", intervals, unit="ms")
        range_text("pre level age", pre_level_age, unit="ms")
        range_text("pre buffer age", pre_buffer_age, unit="ms")
        range_text("queue level", queue_time, scale=1_000_000, unit="ms")
        range_text("ALSA delay", alsa_delay, unit=" frames")
        range_text("post frame interval", post_interval, unit="ms")
        range_text("post sample age", post_age, unit="ms")
        range_text("post frame age", post_frame_age, unit="ms")
        range_text("post source-time delta", post_source_delta, unit="ms")
        range_text("post writer interval", post_writer_interval, unit="ms")
        range_text("post source-clock gap", post_source_clock_gap, unit="ms")
        self.stdout.write(
            "latched evidence in window: "
            f"pre_continuity={pre_continuity_count:.0f} "
            f"pre_arrival_jitter_advisory={pre_arrival_jitter_count:.0f} "
            f"post_arrival_jitter_advisory={post_arrival_jitter_count:.0f}")
        self.stdout.write(
            "longest zero-delta run: "
            f"pre_buffers={_maximum_zero_delta_run(records, 'pre', 'buffer_delta')} samples, "
            f"sink_rendered={_maximum_zero_delta_run(records, 'sink', 'rendered_delta')} samples")
        self.stdout.write(
            "boundary assessment: "
            f"pre-StereoTool={'EVIDENCE' if pre_continuity_count else 'none'}, "
            f"ALSA runway={'EVIDENCE' if alsa_starvation_records else 'none'}, "
            f"StereoTool-adjacent ALSA="
            f"{'EVIDENCE' if boundary_fault_samples else 'none'}, "
            f"post-StereoTool="
            f"{'ADVISORY' if post_advisory else 'none'}")
        if pre_continuity_count or alsa_starvation_records or boundary_fault_samples:
            self.stdout.write(
                "conclusion: corroborating continuity/runway evidence is present; "
                "inspect the boundary-specific samples below")
        elif post_stall_records or delays:
            self.stdout.write(
                "conclusion: no transport-level discontinuity evidence, but the "
                "encoder's audio stood still or fell behind; inspect the times below")
        elif pre_arrival_jitter_count or post_advisory:
            self.stdout.write(
                "conclusion: no transport-level discontinuity evidence; raw "
                "pre/post arrival jitter is advisory scheduler context only")
        else:
            self.stdout.write(
                "conclusion: no transport-level discontinuity evidence in the "
                "retained window")
        self.stdout.write(
            "content-integrity limitation: healthy transport does not exclude "
            "a short repeated, muted, time-corrected, or corrupted PCM fragment")

        if boundary_records:
            self.stdout.write("StereoTool-adjacent ALSA boundary telemetry:")
            for boundary in (
                "A_pre_playback", "B_pre_capture",
                "C_post_playback", "D_post_capture",
            ):
                snapshots = [
                    _nested(record, "alsa_boundaries", boundary)
                    for record in boundary_records
                ]
                snapshots = [item for item in snapshots if isinstance(item, dict)]
                if not snapshots:
                    self.stdout.write(f"  {boundary}: unavailable")
                    continue
                states = sorted({
                    item.get("state") for item in snapshots if item.get("state")
                })
                non_running = sum(
                    item.get("non_running_count", 0) or 0 for item in snapshots)
                resets = sum(
                    item.get("pointer_reset_count", 0) or 0 for item in snapshots)
                read_errors = sum(
                    item.get("read_errors", 0) or 0 for item in snapshots)
                delay_lows = _finite_numbers(
                    item.get("delay_min", item.get("delay")) for item in snapshots)
                delay_highs = _finite_numbers(
                    item.get("delay_max", item.get("delay")) for item in snapshots)
                hw_stalls = _finite_numbers(
                    item.get("hw_ptr_stall_max_ms") for item in snapshots)
                appl_stalls = _finite_numbers(
                    item.get("appl_ptr_stall_max_ms") for item in snapshots)
                evidence = bool(non_running or resets)
                self.stdout.write(
                    f"  {boundary}: {'EVIDENCE' if evidence else 'none'} "
                    f"states={states or ['unknown']} non_running={non_running} "
                    f"pointer_resets={resets} read_errors={read_errors} "
                    f"delay={min(delay_lows) if delay_lows else None}.."
                    f"{max(delay_highs) if delay_highs else None} "
                    f"hw_stall_max={max(hw_stalls) if hw_stalls else None}ms "
                    f"appl_stall_max={max(appl_stalls) if appl_stalls else None}ms "
                    f"appl_ptr_observable={snapshots[-1].get('appl_ptr_observable')}"
                )

        for at, step in delays:
            self.stdout.write(f"encoder audio fell behind by {step:.0f} ms at {self._stamp(at)}")

        notable = []
        for record in records:
            close = abs(record["wall_ts"] - target_epoch) <= 0.15
            anomalous = any((
                (_nested(record, "sample_interval_ms") or 0) >= 100,
                (_nested(record, "pre", "buffer_age_ms") or 0) >= 100,
                (_nested(record, "alsa", "delay") is not None
                 and _nested(record, "alsa", "delay") < 1764),
                post_suspect(record),
                pre_event_deltas(record)[1] > 0,
                any(
                    (_nested(record, "alsa_boundaries", boundary,
                             "non_running_count") or 0) > 0
                    or (_nested(record, "alsa_boundaries", boundary,
                                "pointer_reset_count") or 0) > 0
                    for boundary in (
                        "B_pre_capture", "C_post_playback", "D_post_capture")
                ),
            ))
            if close or anomalous:
                notable.append(record)
        shown = sorted(sorted(notable, key=lambda record: abs(record["wall_ts"] - target_epoch))[:80],
                       key=lambda record: record["wall_ts"])
        self.stdout.write("notable/nearest samples:"
                          + (f" {len(shown)} of {len(notable)}, the nearest to the time asked for" if len(notable) > 80 else ""))
        for record in shown:
            stamp = datetime.fromtimestamp(record["wall_ts"]).astimezone().isoformat(timespec="milliseconds")
            self.stdout.write(
                f"  {stamp} dt={record.get('sample_interval_ms')}ms "
                f"pre_age={_nested(record, 'pre', 'buffer_age_ms')}ms "
                f"pre_delta={_nested(record, 'pre', 'buffer_delta')} "
                f"pre_continuity={pre_event_deltas(record)[1]} "
                f"pre_pts_gap={_nested(record, 'pre', 'last_continuity_pts_gap_ns')}ns "
                f"pre_discont={_nested(record, 'pre', 'last_continuity_discont')} "
                f"arrival_jitter={pre_event_deltas(record)[0]} "
                f"arrival_late={_nested(record, 'pre', 'last_arrival_jitter_late_by_ns')}ns "
                f"q={_nested(record, 'queue', 'level_time_ns')}ns "
                f"render_delta={_nested(record, 'sink', 'rendered_delta')} "
                f"alsa_delay={_nested(record, 'alsa', 'delay')} "
                f"post_dt={_nested(record, 'post', 'frame_interval_ms')}ms "
                f"post_age={_nested(record, 'post', 'age_ms')}ms "
                f"post_frame_age={_nested(record, 'post', 'frame_age_ms')}ms "
                f"post_arrival_jitter={post_arrival_jitter_delta(record)} "
                f"post_arrival_late={_nested(record, 'post', 'last_arrival_jitter_late_ms')}ms "
                f"post_source_delta={_nested(record, 'post', 'source_time_delta_ms')}ms "
                f"post_source_gap={_nested(record, 'post', 'source_clock_gap_ms')}ms")

    def _print_journal(self, target_dt, window):
        start = (target_dt - timedelta(seconds=window)).isoformat()
        end = (target_dt + timedelta(seconds=window)).isoformat()
        try:
            result = subprocess.run(
                ["journalctl", "--since", start, "--until", end,
                 "--no-pager", "-o", "short-iso-precise"],
                check=False, capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.stdout.write(f"nearby journal: unavailable ({exc})")
            return
        interesting = (
            "Starting ", "Finished ", "Deactivated ", "error", "Error",
            "warning", "Warning", "xrun", "underrun", "overrun",
            "Playing:", "Trigger:", "Re-opening output",
        )
        lines = [line for line in result.stdout.splitlines()
                 if any(token in line for token in interesting)]
        self.stdout.write("nearby journal activity:")
        if lines:
            for line in lines:
                self.stdout.write(f"  {line}")
        else:
            self.stdout.write("  none retained")
