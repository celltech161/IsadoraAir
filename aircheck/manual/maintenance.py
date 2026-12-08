"""Bounded background reconciliation for the manual recorder's private sources."""

from datetime import timedelta
import logging
import os
from pathlib import Path
from uuid import UUID, uuid4

from django.db import DatabaseError, close_old_connections
from django.db.models import Q
from django.utils import timezone

from aircheck.manual import finalize, storage
from aircheck.manual.authority import normal_completion, write_authority
from aircheck.models import ManualOrphanStage, ManualRecordingLeg as Leg

logger = logging.getLogger(__name__)
MAX_FAILURES = 4
ORPHAN_BATCH = 16


class Worker:
    def __init__(self, authority, staging, destination, *, allowed=lambda: True, unavailable=lambda exc: None):
        self.authority = authority
        self.staging = staging
        self.finalizer = finalize.Finalizer(staging, destination)
        self.allowed = allowed
        self.unavailable = unavailable
        self.orphan_scan = None
        self.orphan_scan_done = False

    def initialize(self):
        # The service acquires both runtime leases before clearing durable claims.
        with write_authority():
            Leg.objects.filter(claim__isnull=False).update(claim=None)

    def loop(self, stop):
        try:
            while not stop.is_set():
                if not self.allowed():
                    return
                try:
                    self.inventory()
                    job = self.tick()
                except DatabaseError as exc:
                    self.unavailable(exc)
                    return
                except OSError as exc:
                    logger.warning("Manual Aircheck maintenance storage unavailable: %s", exc)
                    job = False
                stop.wait(0.2 if job else 1)
        finally:
            if self.orphan_scan:
                self.orphan_scan.close()
            close_old_connections()

    def inventory(self):
        if self.orphan_scan_done:
            return
        if self.orphan_scan is None:
            self.orphan_scan = iter(self.staging.directories())
        for _ in range(ORPHAN_BATCH):
            entry = next(self.orphan_scan, None)
            if entry is None:
                self.orphan_scan = None
                self.orphan_scan_done = True
                break
            try:
                identity = UUID(entry)
            except ValueError:
                continue
            if str(identity) != entry:
                continue
            with write_authority():
                if not Leg.objects.filter(pk=identity).exists():
                    path = str(Path(self.staging.binding.root) / entry)
                    ManualOrphanStage.objects.get_or_create(id=entry, defaults={"path": path})

    def claim(self):
        with write_authority():
            candidates = Leg.objects.filter(claim__isnull=True)
            now = timezone.now()
            job = (candidates.filter(Q(due__isnull=True) | Q(due__lte=now), state="writing")
                   .exclude(owner=self.authority.owner).order_by("started_at").first())
            if job is None:
                job = candidates.filter(state__in=("pending", "recovery", "publishing", "published"),
                                        due__lte=now).order_by("due", "started_at").first()
            if job:
                job.claim = uuid4()
                job.save(update_fields=["claim"])
            return job

    def update(self, job, *, keep_claim=False, **values):
        with write_authority():
            claim = job.claim
            if not keep_claim:
                values["claim"] = None
            changed = Leg.objects.filter(pk=job.pk, claim=claim).update(**values)
            if changed != 1:
                raise DatabaseError("manual finalization ownership became uncertain")
            for name, value in values.items():
                setattr(job, name, value)

    def tick(self):
        if not self.allowed():
            return False
        job = self.claim()
        if not job:
            return False
        try:
            if job.manifest["stage"]["scope"] != self.staging.binding.scope():
                raise storage.StorageIdentityError("bound stage configuration differs from the accepted leg")
            if job.state == "writing":
                self.reconcile_source(job)
            elif job.state == "published":
                self.after_publication(job)
            else:
                self.deliver(job)
        except DatabaseError:
            raise
        except FileNotFoundError as exc:
            self.retry(job, f"missing material: {exc}", terminal="missing")
        except finalize.DisputedSource as exc:
            self.retry(job, str(exc), terminal="quarantined")
        except storage.StorageIdentityError as exc:
            self.retry(job, str(exc), defer=True)
        except (OSError, ValueError, KeyError, finalize.FinalizationError, TimeoutError) as exc:
            self.retry(job, str(exc))
        return True

    def reconcile_source(self, job):
        with self.staging.existing(job.manifest) as stage, stage.open_source():
            evidence = stage.read("result.json") or {}
        root = job.recording
        matched = evidence.get("recording_id") == str(job.pk)
        normal = matched and normal_completion(evidence, root.cancelled, job.pk)
        self.update(job, state="pending" if normal else "recovery", recovered=not normal,
                    result=evidence if matched else {}, due=timezone.now(),
                    problem="" if normal else "source interrupted or terminal evidence incomplete")

    def deliver(self, job):
        if job.state != "publishing":
            plan = self.finalizer.prepare(job)
            self.update(job, keep_claim=True, state="publishing", publication=plan)
        # Revalidate current claim and committed candidate immediately before promotion.
        self.staging.binding.verify()
        self.require_claim(job)
        self.finalizer.publish(job)
        from aircheck.scheduling.publication import register_library

        library = ("review" if job.recovered else "pending") if register_library(job.recording) else "disabled"
        self.update(job, state="published", due=timezone.now(), problem="", library_state=library, attempts=0)

    def require_claim(self, job):
        if not self.allowed() or not Leg.objects.filter(pk=job.pk, claim=job.claim, state=job.state).exists():
            raise DatabaseError("manual publication authority unavailable")

    def after_publication(self, job):
        plan = job.publication
        if plan.get("deletion"):
            # 2.1-B Release D corrections (D5.3): an operator deleted this recording. Nothing registers it
            # again, even if its original file is restored at the pathname.
            self.update(job, due=None, problem="")
            return
        self.finalizer.verify_destination(job)
        binding = self.finalizer.binding
        with self.finalizer.verified(plan, "name", binding.output_fd) as final:
            verified = os.fstat(final)
            self.require_claim(job)
            if not plan.get("cleanup_complete"):
                if not job.recovered:
                    # No source is ever removed while its publication is still only prepared.
                    # Missing source is safe after verified promotion (also covers repeated cleanup).
                    try:
                        with self.staging.existing(job.manifest) as stage, stage.open_source() as source:
                            if (os.fstat(source).st_size != plan["source_bytes"]
                                    or finalize.digest_file(source) != plan["source_sha256"]):
                                raise finalize.DisputedSource("source differs from the verified publication; retained")
                            self.require_claim(job)
                            stage.cleanup()
                    except FileNotFoundError:
                        pass
                try:
                    with self.finalizer.verified(plan, "candidate", binding.root_fd):
                        self.finalizer.remove_temporary(plan["candidate"])
                except FileNotFoundError:
                    pass
                self.update(job, keep_claim=True, publication=dict(plan, cleanup_complete=True))
            if job.library_state == "pending" and job.recovered:
                from aircheck.scheduling.files import reviewed

                if not reviewed(job):
                    # D5.4: a recovered recording is registered only after an explicit review of exactly this
                    # publication, whatever queued it.
                    self.update(job, library_state="review", due=None,
                                problem="Recovered recording: review it before it is added to the Library.")
                    return
            if job.library_state == "pending":
                from library.management.commands.sync_track_file import sync_track_file

                try:
                    self.require_claim(job)
                    path = Path(binding.output) / plan["name"]
                    if category_id := job.recording.applied.get("library_category_id"):
                        from django.conf import settings
                        from library.models import Category

                        relative = path.resolve().relative_to(Path(settings.LIBRARY_ROOT).resolve())
                        if len(relative.parts) < 2 or not Category.objects.filter(pk=category_id, code=relative.parts[0]).exists():
                            raise ValueError("The publication path no longer matches the accepted Library category.")
                    from aircheck.scheduling.publication import library_metadata

                    artist, title = library_metadata(job)
                    # D5.2: the identity of exactly the file just verified against the durable publication.
                    # Removing the candidate's second name changes only its ctime; content changes would
                    # change its size or mtime. The Library registers it only if it is still exactly this
                    # entry under the path's lock.
                    current = os.fstat(final)
                    if (current.st_ino, current.st_size, current.st_mtime_ns) != (
                            verified.st_ino, verified.st_size, verified.st_mtime_ns):
                        raise finalize.DisputedSource("publication changed after its content was verified")
                    witness = finalize.stat_key(current)
                    track, _ = sync_track_file(str(path), ready2air=False, immutable_path=True,
                                               metadata={"artist": artist, "title": title},
                                               expected_witness=witness, adopt_track_id=job.library_track_id,
                                               bind=lambda track, created: self.bind_track(job, track))
                except DatabaseError:
                    raise
                except Exception as exc:
                    attempts = job.attempts + 1
                    self.update(job, library_state="failed" if attempts >= MAX_FAILURES else "pending",
                                attempts=attempts, problem=f"Library registration: {exc}"[:2048],
                                due=None if attempts >= MAX_FAILURES else self.next_due(attempts))
                    return
                self.update(job, library_track_id=track.pk, library_state="registered", due=None, problem="")
            else:
                self.update(job, due=None, problem="")

    def bind_track(self, job, track):
        """Inside the registering transaction (path lock held): record that this leg owns the Track, or
        refuse -- rolling the Track's creation back -- if the leg is no longer this registration's."""
        with write_authority(durable=False):
            bound = (Leg.objects.filter(pk=job.pk, claim=job.claim, library_state="pending")
                     .exclude(publication__has_key="deletion").update(library_track_id=track.pk))
        if bound != 1:
            # Not a database fault: this registration attempt fails (and its Track is rolled back).
            raise ValueError("Library registration is no longer authorized for this recording")
        job.library_track_id = track.pk

    def next_due(self, attempts):
        return timezone.now() + timedelta(seconds=min(300, 2 ** min(attempts + 1, 8)))

    def retry(self, job, reason, *, terminal=None, defer=False):
        problem = reason[:2048]
        attempts = job.attempts + 1
        exhausted = attempts >= MAX_FAILURES and not defer
        if job.state == "published":
            values = {}
            if (terminal or exhausted) and job.library_state == "pending":
                # D5.3: no work remains queued, so the registration is an actionable failure, never an
                # indefinite "pending" (retry it from Recording History or the admin).
                values["library_state"] = "failed"
            self.update(job, state="published", problem=problem, attempts=attempts,
                        due=None if terminal or exhausted else self.next_due(attempts), **values)
        elif terminal or exhausted:
            self.update(job, state=terminal or "quarantined", problem=problem, attempts=attempts, due=None)
        else:
            self.update(job, problem=problem, attempts=attempts, due=self.next_due(attempts))
