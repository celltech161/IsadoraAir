"""The slow half of an audio-gap capture, in a process of its own (monitoring/services/gap_captures.py).

    manage.py collect_audio_gap <capture id>                   started by the Monitoring page
    manage.py collect_audio_gap --automatic REASON --at TIME   started by the engine for a confirmed interruption

Every item is bounded in time and size, and an item that cannot be had is listed as unavailable in the capture: missing
evidence is never proof of health. All text is stripped of credentials, addresses and mail addresses before it is kept.
"""
import io
import json
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from hardware.models import AudioPipeline
from library.services import audio_gap_events, audio_gap_history
from monitoring.services import gap_captures

TEXT_MAX = 4 * 1024 * 1024
COMMAND_TIMEOUT_S = 20
ROWS_MAX = 200
AUDIO_UNITS = ("isadoraair-engine", "isadoraair-encoders", "stereotool", "isadoraair-manual-aircheck", "isadoraair-loopback-trim",
               "isadoraair-loopback-watch")
RUN = Path("/run/isadoraair")

_SECRET_NAME = re.compile(r"SECRET|PASS|TOKEN|KEY|CREDENTIAL|DSN", re.IGNORECASE)
_PATTERNS = (
    (re.compile(r"([A-Za-z][A-Za-z0-9+.-]{0,31}://)[^\s/@]+@"), r"\1[removed]@"),
    (re.compile(r"""(?i)((?:secret|passw(?:or)?d|token|api[_-]?key|credential|authorization)[a-z0-9_-]{0,32}["']?\s*[=:]\s*["']?)[^\s"',;]+"""),
     r"\1[removed]"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9+/=._~-]{8,}"), r"\1 [removed]"),
    # Bounded (64 is the longest local part): without a bound one very long word takes hours.
    (re.compile(r"[\w.+-]{1,64}@[\w-]{1,255}\.[\w.-]+"), "[mail address]"),
    (re.compile(r"\b(?!127\.)\d{1,3}(?:\.\d{1,3}){3}\b"), "[address]"),
    (re.compile(r"(?i)(?<![\w:])(?:[0-9a-f]{1,4}:){3,7}[0-9a-f]{0,4}(?::[0-9a-f]{1,4})*(?![\w:])"), "[address]"),
)


def _secrets():
    found = set()
    for name in dir(settings):
        value = getattr(settings, name, None) if name.isupper() and _SECRET_NAME.search(name) else None
        if isinstance(value, str) and len(value) >= 6:
            found.add(value)
    for database in settings.DATABASES.values():
        if len(str(database.get("PASSWORD") or "")) >= 6:
            found.add(str(database["PASSWORD"]))
    return sorted(found, key=len, reverse=True)


def clean(text, secrets=None):
    # Patterns first: they recognize a value by its name, which a secret that is itself a common word would erase.
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    for value in _secrets() if secrets is None else secrets:
        text = text.replace(value, "[removed]")
    return text


def run(*command):
    """Bounded output of a read-only command. It is cut at the front: the end is nearest to the incident."""
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=COMMAND_TIMEOUT_S, check=False)
    if result.returncode != 0 and not result.stdout:
        raise RuntimeError(f"{command[0]} exited with {result.returncode}: {result.stderr.decode(errors='replace')[:200]}")
    return result.stdout[-TEXT_MAX:].decode("utf-8", "replace")


class Command(BaseCommand):
    help = "Complete one audio-gap capture, or make an automatic one."

    def add_arguments(self, parser):
        parser.add_argument("capture", nargs="?")
        parser.add_argument("--automatic", metavar="REASON")
        parser.add_argument("--at", type=float)

    def handle(self, *args, **options):
        os.nice(10)
        capture_id = options["capture"]
        if options["automatic"]:
            # The administrator may have switched this off after the engine read it.
            if not AudioPipeline.objects.filter(pk=1, audio_gap_auto_capture_enabled=True).exists():
                return
            try:
                capture, created = gap_captures.start(kind="automatic", reason=options["automatic"], at=options["at"], launch=False)
            except gap_captures.CaptureRefused as exc:
                raise CommandError(str(exc)) from exc
            if not created:
                return
            capture_id = capture["id"]
        if not capture_id:
            raise CommandError("Name a capture, or use --automatic.")
        try:
            with gap_captures.collector_lock(capture_id):
                self.collect(gap_captures.CAPTURES_DIR / capture_id)
        except (FileNotFoundError, BlockingIOError) as exc:
            raise CommandError("No such capture, or it is in use.") from exc
        gap_captures.prune()

    def collect(self, folder):
        self.folder, self.secrets, self.missing, self.files = folder, _secrets(), [], []
        capture = json.loads((folder / "capture.json").read_text(encoding="utf-8"))
        if capture["state"] != gap_captures.ACTIVE:
            return
        self.allotted = capture.get("allotted_bytes") or gap_captures.COLLECT_BYTES
        self.at = capture["requested_at"]
        self.since = min(capture["history"]["from"] or self.at, self.at) - 5
        # What changes from second to second first.
        self.keep("state-at-press/engine.json", self.engine_state)
        self.keep("state-at-press/encoders.json", lambda: self.json_file(gap_captures.POST_AUDIO_PATH))
        self.keep("state-at-press/diagnostics.json", lambda: self.json_file(audio_gap_history.HISTORY_DIR / audio_gap_history.STATUS_NAME))
        self.keep("state-at-press/alsa.txt", self.alsa)
        self.keep("release.json", self.release)
        self.keep("host.txt", self.host)
        # A further press may move the end; the maximum also bounds a clock that is set back meanwhile.
        for _second in range(gap_captures.AFTER_MAX_S):
            left = json.loads((folder / "capture.json").read_text(encoding="utf-8"))["collect_until"] - time.time()
            if left <= 0:
                break
            time.sleep(min(left, 1.0))
        self.until = time.time()
        try:
            if not gap_captures.copy_history(folder / "history-after", since=self.at - 1, room=self.room):
                self.missing.append({"item": "history-after", "reason": "the engine recorded nothing after the press"})
        except OSError as exc:
            self.missing.append({"item": "history-after", "reason": str(exc)[:200]})
        records = audio_gap_history.read_records(folder, self.since)
        self.keep("sessions.json", lambda: self.sessions(records))
        self.keep("silence-events.json", lambda: audio_gap_events.read_silence_events(start=self.since, end=self.until)[-1000:])
        self.keep("journal-audio.txt", lambda: self.journal(*(f"--unit={unit}" for unit in AUDIO_UNITS)))
        self.keep("journal-services.txt", lambda: self.journal("_PID=1"))
        self.keep("journal-kernel.txt", lambda: self.journal("--dmesg"))
        self.keep("playout.json", self.playout)
        self.keep("jobs.json", self.jobs)
        self.keep("events.json", self.events)
        self.keep("summary.txt", self.summary)
        self.keep("README.txt", lambda: README)

        def finish(value):
            value["unavailable"] += self.missing
            value.update(state=gap_captures.PARTIAL if self.missing else gap_captures.COMPLETE, finished_at=time.time(), files=self.files)
            value["history"]["covered_until"] = records[-1]["wall_ts"] if records else None
        gap_captures.update(folder, finish)

    def room(self, size):
        return gap_captures.collector_room(self.folder, self.allotted, size)

    def keep(self, name, gather):
        try:
            value = gather()
            text = value if isinstance(value, str) else json.dumps(value, indent=1, default=str, ensure_ascii=False)
            if not isinstance(value, str) and len(text) > TEXT_MAX:
                raise RuntimeError("larger than its limit")
            data = clean(text, self.secrets).encode("utf-8", "replace")
            if not self.room(len(data)):
                raise RuntimeError("no storage left for it")
            path = self.folder / name
            path.parent.mkdir(exist_ok=True)
            try:
                path.write_bytes(data)
            except OSError:
                path.unlink(missing_ok=True)        # half a file would look like evidence
                raise
            self.files.append(name)
        except Exception as exc:        # one missing item must not cost the others
            self.missing.append({"item": name, "reason": clean(f"{type(exc).__name__}: {exc}", self.secrets)[:200]})

    @staticmethod
    def json_file(path):
        return {"file_changed": path.stat().st_mtime, "content": json.loads(path.read_text(encoding="utf-8"))}

    def engine_state(self):
        """Decks, mode and the next items; not the parts of the state that describe people or connections."""
        state = self.json_file(RUN / "engine_state.json")
        content = state["content"]
        wanted = ("timestamp", "transport", "decks", "log_id", "hour", "manual_mode", "manual_from_mic", "mic_live", "remote_dj_live",
                  "output_recovery", "deck_recovery", "cue_out_playout", "engine_session_id", "runtime_commit")
        state["content"] = {key: content[key] for key in wanted if key in content}
        state["content"]["queue"] = (content.get("queue") or [])[:6]
        return state

    @staticmethod
    def alsa():
        """procfs only: no device is opened."""
        parts = []
        for path in sorted(Path("/proc/asound").glob("card*/pcm*/sub*")):
            status = (path / "status").read_text(errors="replace") if (path / "status").exists() else ""
            if status.strip() and status.strip() != "closed":
                parts.append(f"== {path}\n{status}{(path / 'hw_params').read_text(errors='replace')}")
        for name in ("/proc/asound/cards", "/sys/module/snd_aloop/version", "/sys/module/snd_aloop/srcversion"):
            if Path(name).exists():
                parts.append(f"== {name}\n{Path(name).read_text(errors='replace')}")
        if not parts:
            raise RuntimeError("no open ALSA endpoint is visible")
        return "\n".join(parts)

    @staticmethod
    def release():
        from monitoring.services.release_status import get_release_status
        checkout, running = get_release_status()
        return {"installed": checkout, "running": running}

    def host(self):
        return "\n".join(f"== {' '.join(command)}\n{run(*command)}" for command in (
            ("uname", "-srvm"), ("uptime",), ("free", "-m"), ("df", "-h", "/", "/run"),
            ("ps", "-eo", "pid,ni,cls,rtprio,pcpu,pmem,etimes,comm", "--sort=-pcpu")))[:200000]

    def journal(self, *selection):
        stamp = lambda value: datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")  # noqa: E731
        return run("journalctl", "--no-pager", "--quiet", "--no-hostname", "-o", "short-iso-precise", "--since", stamp(self.since),
                   "--until", stamp(self.until + 1), *selection) or "(no entries)\n"

    @staticmethod
    def sessions(records):
        """Where one recording session ends and the next begins: engine starts, and encoder starts by their own counter."""
        found, engine, frames = [], None, None
        for record in records:
            if record.get("kind") == "session" and record["session"] != engine:
                engine = record["session"]
                found.append({"at": record["wall_ts"], "engine_session": engine, "engine_started": record["session_started"]})
            count = (record.get("post") or {}).get("frame_count")
            if isinstance(count, (int, float)):
                if frames is not None and count < frames:
                    found.append({"at": record["wall_ts"], "encoder_restarted": True})
                frames = count
        return found

    def window(self):
        return (datetime.fromtimestamp(self.since, dt_timezone.utc), datetime.fromtimestamp(self.until, dt_timezone.utc))

    def playout(self):
        from library.models import PlayEvent
        since, until = self.window()
        return list(PlayEvent.objects.filter(started_at__gte=since - timedelta(minutes=10), started_at__lte=until).order_by("started_at").values(
            "started_at", "ended_at", "duration_played_seconds", "track_id", "log_item_id_snapshot", "track_title", "track_artist",
            "category_kind")[:ROWS_MAX])

    def jobs(self):
        """Work whose recorded time overlaps the history. Names of people and files are left out."""
        from isadoraair import backup_assurance
        from library.models import MediaRemediation, TrackAnalysisJob, TrackIntegrityCheck, UploadSession
        from updatecenter.models import UpdateJob
        since, until = self.window()

        def overlapping(model, start, end, *fields):
            rows = model.objects.filter(Q(**{f"{start}__lte": until}) & (Q(**{f"{end}__gte": since}) | Q(**{f"{end}__isnull": True})))
            return list(rows.order_by(f"-{start}").values(start, end, *fields)[:ROWS_MAX])
        result = {
            "analysis": overlapping(TrackAnalysisJob, "started_at", "finished_at", "track_id", "state", "stage"),
            "integrity_checks": overlapping(TrackIntegrityCheck, "started_at", "finished_at", "track_id", "state"),
            "repairs_replacements_splits": overlapping(MediaRemediation, "created_at", "finished_at", "track_id", "kind", "state"),
            "uploads_and_imports": overlapping(UploadSession, "created_at", "last_activity_at", "source", "selected_count"),
            "updates": overlapping(UpdateJob, "created_at", "finished_at", "state", "current_step", "target_release_id"),
            "note": "Ingest, weather and delivery jobs run as services: see journal-services.txt and units_cpu_ms in the history.",
        }
        try:
            result["backup_last_attempt"] = backup_assurance.read_last_attempt()
        except Exception as exc:
            result["backup_last_attempt"] = f"unavailable: {type(exc).__name__}"
        return result

    def events(self):
        from monitoring.models import SystemEvent
        since, until = self.window()
        return list(SystemEvent.objects.filter(created_at__gte=since, created_at__lte=until, category__in=(
            "engine", "hardware", "encoder", "encoders", "monitor", "monitoring", "library")).order_by("created_at").values(
            "created_at", "category", "level", "title", "repeat_count")[:ROWS_MAX])

    def summary(self):
        out = io.StringIO()
        moment = datetime.fromtimestamp(self.at).astimezone().isoformat(timespec="milliseconds")
        call_command("analyze_audio_gap", moment, "--window", "120", "--no-journal", "--path", str(self.folder), stdout=out)
        return out.getvalue()[-TEXT_MAX:]


README = """IsadoraAir audio-gap capture

capture.json        when and why, listening source, notes, state, and what could not be collected ("unavailable")
history/            the diagnostic history as it was at the press: gzip, one JSON record a line (zcat)
history-after/      the same for the seconds after it
summary.txt         an automatic reading of two minutes around the press
silence-events.json silences at the mixer output, with decks, positions and circumstance
sessions.json       engine and encoder starts inside the history: do not compare counters across them
state-at-press/     engine, encoder and ALSA state seconds after the press
playout.json, jobs.json, events.json, journal-*.txt, release.json, host.txt

The time in capture.json is the press, not the gap. FM is heard within a second or two; a stream 10 to 60 seconds after
the engine played it: search backwards from the press.
Missing evidence is not proof of health, and two things at the same time are not proof of a cause.
"""
