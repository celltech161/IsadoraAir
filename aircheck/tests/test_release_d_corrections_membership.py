"""2.1-B Release D corrections (D4.1): one per-file program membership decision.

A recording root can carry several programs and have several files (continuations, recoveries); a duration
rollover opens a second root. Library artist/title, where Recording History lists a file, the programs its row
names and the Delete confirmation all come from the same decision (aircheck.scheduling.membership): a file
holds a program only when its own recorded span overlaps the program's actual air by more than incidental
handle audio. These run through the guarded runner (FileFixture is a TransactionTestCase with ffmpeg files).
"""
from datetime import datetime, timedelta, timezone as dt_timezone
from uuid import uuid4

from aircheck.models import ManualRecording, ManualRecordingLeg, RecordingCoverage, RecordingOccurrence
from aircheck.scheduling import membership
from aircheck.scheduling.coordinator import ns
from aircheck.scheduling.publication import TITLE_LIMIT, library_metadata, register_library
from aircheck.scheduling.resolve import occurrence_id
from aircheck.tests.test_release_d_files import FileFixture
from library.models import Rotation

UTC = dt_timezone.utc


def utc(day, hour, minute=0, second=0):
    return datetime(2026, 12, day, hour, minute, second, tzinfo=UTC)


class MembershipFixture(FileFixture):
    def setUp(self):
        super().setUp()
        self.rotations = {}

    def program(self, label, start, end, *, program=None, generated=True, pre=5, post=5, state="completed",
                content=None):
        """A recorded program with its actual air and its stored naming identity."""
        name = program or label.split(" - ")[0]
        content = content or self.rotations.get(name) or Rotation.objects.create(name=name)
        self.rotations[name] = content
        key = f"run|rotation:{content.pk}|{start.isoformat()}|{uuid4().hex[:6]}"
        return RecordingOccurrence.objects.create(
            id=occurrence_id(key), key=key, mode="program", content_kind="rotation", content_id=content.pk,
            label=label, nominal_start=start, nominal_end=end or start + timedelta(hours=1), state=state,
            actual_start=start, actual_end=end, pre_roll=pre, post_roll=post,
            evidence={"name": {"program": name, "generated": generated}},
            outcome={"captured": {"covered_seconds": 3600, "wanted_seconds": 3600, "gaps": []}})

    def root(self, opener, *joined):
        """A scheduler-opened root: the opener, then programs that joined it, in that order."""
        root = ManualRecording.objects.create(
            id=uuid4(), open=False, state="completed", requested_at=opener.actual_start - timedelta(seconds=5),
            applied={"destination": {"path": str(self.folder)}, "library_category_id": self.category.pk,
                     "station_zone": "UTC"},
            authority=f"scheduler:{opener.pk}", name="rec", current_leg_id=uuid4(), owner=uuid4())
        RecordingCoverage.objects.create(occurrence=opener, recording=root, role="opened", begun_at=opener.actual_start)
        for occurrence in joined:
            RecordingCoverage.objects.create(occurrence=occurrence, recording=root, role="associated",
                                             begun_at=occurrence.actual_start)
        return root

    def file(self, root, name, first=None, end=None, **fields):
        """A published leg whose recorder result reports its first and end sample (or nothing)."""
        leg = self.leg(root, name, **fields)
        result = {}
        if first is not None:
            result["first_sample_utc_ns"] = ns(first)
        if end is not None:
            result["end_sample_utc_ns"] = ns(end)
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(result=result)
        leg.refresh_from_db()
        return leg

    def listed(self):
        """{file id: {program label: file dict}} from Recording History."""
        found = {}
        for item in self.overview()["history"]:
            for file in item["files"]:
                found.setdefault(file["id"], {})[item["label"]] = file
        return found

    def statuses(self, leg):
        return {m.occurrence.label: (m.status, m.extent) for m in membership.memberships(leg)}


class RecoveredCounterexampleTests(MembershipFixture):
    """The review's PE/PF case: PE's recovered file closed at 00:38:33 UTC; PF began airing at 00:48:35."""

    def setUp(self):
        super().setUp()
        self.pe = self.program("PE - 2026-12-01", utc(1, 23, 38, 30), utc(2, 0, 38, 30))
        self.pf = self.program("PF - 2026-12-02", utc(2, 0, 48, 35), utc(2, 1, 48, 35))
        self.rec = self.root(self.pe, self.pf)
        self.recovered = self.file(self.rec, "PE-recovered.flac", utc(1, 23, 38, 25), utc(2, 0, 38, 33),
                                   recovered=True)
        self.later = self.file(self.rec, "PF-part-2.flac", utc(2, 0, 48, 30), utc(2, 1, 48, 40), ordinal=1)

    def test_recovered_file_is_attributed_only_to_the_program_it_holds(self):
        self.assertEqual(self.statuses(self.recovered),
                         {"PE - 2026-12-01": ("member", "full"), "PF - 2026-12-02": ("absent", None)})
        self.assertEqual(library_metadata(self.recovered), ("PE", "PE - 2026-12-01 (recovered)"))
        listed = self.listed()[str(self.recovered.pk)]
        self.assertEqual(list(listed), ["PE - 2026-12-01"])
        row = listed["PE - 2026-12-01"]
        # Shared-file and Delete confirmation context: PF is never named for this file.
        self.assertEqual((row["covers"], row["covers_unknown"], row["handles_only"]), (["PE - 2026-12-01"], [], False))
        self.assertEqual(row["membership"], {"status": "member", "extent": "full"})

    def test_earlier_program_ending_before_a_later_leg_begins_is_not_claimed_for_it(self):
        self.assertEqual(self.statuses(self.later)["PE - 2026-12-01"], ("absent", None))
        self.assertEqual(library_metadata(self.later), ("PF", "PF - 2026-12-02 (part 2)"))
        listed = self.listed()[str(self.later.pk)]
        self.assertEqual(list(listed), ["PF - 2026-12-02"])
        self.assertEqual(listed["PF - 2026-12-02"]["covers"], ["PF - 2026-12-02"])

    def test_root_association_alone_is_not_membership(self):
        # Both programs are associated with the root; each file still names only its own.
        self.assertEqual(set(RecordingCoverage.objects.filter(recording=self.rec).values_list("occurrence__label",
                                                                                              flat=True)),
                         {"PE - 2026-12-01", "PF - 2026-12-02"})
        self.assertNotIn("PF", library_metadata(self.recovered)[1])
        self.assertNotIn("PE", library_metadata(self.later)[1])


class ConfirmedMembershipTests(MembershipFixture):
    def test_combined_file_holds_both_programs_fully(self):
        a = self.program("Morning Show - 2026-12-01", utc(1, 6), utc(1, 7))
        b = self.program("Talk Hour - 2026-12-01", utc(1, 7), utc(1, 8))
        leg = self.file(self.root(a, b), "combined.flac", utc(1, 5, 59, 55), utc(1, 8, 0, 5))
        self.assertEqual(self.statuses(leg), {a.label: ("member", "full"), b.label: ("member", "full")})
        self.assertEqual(library_metadata(leg), ("Morning Show", f"{a.label} + {b.label}"))
        listed = self.listed()[str(leg.pk)]
        self.assertEqual(set(listed), {a.label, b.label})
        for row in listed.values():
            self.assertEqual(row["covers"], [a.label, b.label])
            self.assertEqual(row["membership"], {"status": "member", "extent": "full"})

    def test_continuation_files_each_hold_part_of_the_program(self):
        x = self.program("Morning Show - 2026-12-01", utc(1, 6), utc(1, 7))
        rec = self.root(x)
        first = self.file(rec, "part-1.flac", utc(1, 5, 59, 55), utc(1, 6, 30))
        second = self.file(rec, "part-2.flac", utc(1, 6, 30, 4), utc(1, 7, 0, 5), ordinal=1)
        self.assertEqual(self.statuses(first), {x.label: ("member", "partial")})
        self.assertEqual(self.statuses(second), {x.label: ("member", "partial")})
        self.assertEqual(library_metadata(first), ("Morning Show", x.label))
        self.assertEqual(library_metadata(second), ("Morning Show", f"{x.label} (part 2)"))
        listed = self.listed()
        for leg in (first, second):
            self.assertEqual(listed[str(leg.pk)][x.label]["membership"], {"status": "member", "extent": "partial"})

    def test_duration_rollover_files_each_hold_part_of_the_program(self):
        # The program reached the file limit: a second root (opened by the same occurrence) recorded the rest.
        x = self.program("Marathon - 2026-12-01", utc(1, 6), utc(1, 10))
        before = self.file(self.root(x), "rollover-1.flac", utc(1, 5, 59, 55), utc(1, 8))
        after = self.file(self.root(x), "rollover-2.flac", utc(1, 8), utc(1, 10, 0, 5))
        for leg in (before, after):
            self.assertEqual(self.statuses(leg), {x.label: ("member", "partial")})
            self.assertEqual(library_metadata(leg), ("Marathon", x.label))
        listed = self.listed()
        self.assertEqual(set(listed[str(before.pk)]) | set(listed[str(after.pk)]), {x.label})

    def test_neighboring_handle_audio_is_not_membership(self):
        # A continuation file's closing handle ran 5 s into the next program, which goes on in a later file.
        x = self.program("Morning Show - 2026-12-01", utc(1, 6), utc(1, 7))
        y = self.program("Talk Hour - 2026-12-01", utc(1, 7), utc(1, 8))
        rec = self.root(x, y)
        RecordingCoverage.objects.filter(recording=rec, occurrence=y).update(begun_at=utc(1, 7, 0, 6))
        tail = self.file(rec, "tail.flac", utc(1, 6, 30), utc(1, 7, 0, 5), ordinal=1)
        rest = self.file(rec, "rest.flac", utc(1, 7, 0, 9), utc(1, 8, 0, 5), ordinal=2)
        self.assertEqual(self.statuses(tail), {x.label: ("member", "partial"), y.label: ("incidental", None)})
        self.assertEqual(self.statuses(rest), {x.label: ("absent", None), y.label: ("member", "partial")})
        self.assertEqual(library_metadata(tail), ("Morning Show", f"{x.label} (part 2)"))
        self.assertEqual(library_metadata(rest), ("Talk Hour", f"{y.label} (part 3)"))
        listed = self.listed()
        self.assertEqual(list(listed[str(tail.pk)]), [x.label])
        self.assertEqual(listed[str(tail.pk)][x.label]["covers"], [x.label])
        self.assertEqual(list(listed[str(rest.pk)]), [y.label])

    def test_a_file_with_only_handle_audio_stays_reachable_and_says_so(self):
        # The program never aired inside this file: only its leading handle was captured.
        x = self.program("Morning Show - 2026-12-01", utc(1, 6), utc(1, 7))
        leg = self.file(self.root(x), "handles.flac", utc(1, 5, 59, 55), utc(1, 5, 59, 59))
        self.assertEqual(self.statuses(leg), {x.label: ("absent", None)})
        row = self.listed()[str(leg.pk)][x.label]
        self.assertEqual((row["covers"], row["handles_only"]), ([], True))
        artist, title = library_metadata(leg)
        self.assertEqual((artist, title), ("Aircheck", "Aircheck - 2026-12-01 05:59"))


class UncertainTimingTests(MembershipFixture):
    def test_file_without_recorded_timing_is_neutral_reachable_and_marked_unknown(self):
        pe = self.program("PE - 2026-12-01", utc(1, 23, 38, 30), utc(2, 0, 38, 30))
        pf = self.program("PF - 2026-12-02", utc(2, 0, 48, 35), utc(2, 1, 48, 35))
        leg = self.file(self.root(pe, pf), "interrupted.flac", recovered=True)   # no terminal evidence
        self.assertEqual(self.statuses(leg), {pe.label: ("unknown", None), pf.label: ("unknown", None)})
        artist, title = library_metadata(leg)
        self.assertEqual(artist, "Aircheck")
        self.assertTrue(title.startswith("Aircheck - ") and title.endswith(" (recovered)"), title)
        self.assertNotIn("PE", title)
        self.assertNotIn("PF", title)
        listed = self.listed()[str(leg.pk)]
        self.assertIn(pe.label, listed)          # still reachable under its recording
        row = listed[pe.label]
        self.assertEqual(row["membership"], {"status": "unknown", "extent": None})
        self.assertEqual(row["covers_unknown"], [pe.label, pf.label])

    def test_program_whose_air_was_never_observed_is_unknown_not_claimed(self):
        a = self.program("Morning Show - 2026-12-01", utc(1, 6), utc(1, 7))
        b = self.program("Talk Hour - 2026-12-01", utc(1, 7), None)
        RecordingOccurrence.objects.filter(pk=b.pk).update(actual_start=None)
        leg = self.file(self.root(a, b), "a.flac", utc(1, 5, 59, 55), utc(1, 7, 0, 5))
        self.assertEqual(self.statuses(leg), {a.label: ("member", "full"), b.label: ("unknown", None)})
        self.assertEqual(library_metadata(leg), ("Morning Show", a.label))
        row = self.listed()[str(leg.pk)][a.label]
        self.assertEqual((row["covers"], row["covers_unknown"]), ([a.label, b.label], [b.label]))

    def test_program_with_unknown_end_is_not_claimed_complete(self):
        x = self.program("Morning Show - 2026-12-01", utc(1, 6), None)
        leg = self.file(self.root(x), "x.flac", utc(1, 6, 10), utc(1, 6, 50))
        self.assertEqual(self.statuses(leg), {x.label: ("member", "partial")})
        early = self.file(self.root(x), "y.flac", utc(1, 5, 59, 55), utc(1, 6, 50))
        self.assertEqual(self.statuses(early), {x.label: ("member", "unknown")})


class StoredIdentityTests(MembershipFixture):
    def test_rotation_renamed_after_capture_keeps_the_original_identity(self):
        x = self.program("Evening Jazz - 2026-12-01", utc(1, 20), utc(1, 21))
        leg = self.file(self.root(x), "jazz.flac", utc(1, 19, 59, 55), utc(1, 21, 0, 5))
        Rotation.objects.filter(pk=x.content_id).update(name="Late Jazz")
        self.assertEqual(library_metadata(leg), ("Evening Jazz", "Evening Jazz - 2026-12-01"))

    def test_custom_program_name_uses_the_stored_program_identity(self):
        x = self.program("Ask A Kansan", utc(1, 9), utc(1, 10), program="Talk Hour", generated=False)
        leg = self.file(self.root(x), "ask.flac", utc(1, 8, 59, 55), utc(1, 10, 0, 5))
        Rotation.objects.filter(pk=x.content_id).update(name="Renamed Talk")
        self.assertEqual(library_metadata(leg), ("Talk Hour", "Ask A Kansan"))

    def test_pre_release_d_occurrence_without_identity_still_uses_the_content_name(self):
        x = self.program("Talk Hour", utc(1, 9), utc(1, 10))
        RecordingOccurrence.objects.filter(pk=x.pk).update(evidence={})
        leg = self.file(self.root(x), "legacy.flac", utc(1, 8, 59, 55), utc(1, 10, 0, 5))
        self.assertEqual(library_metadata(leg), ("Talk Hour", "Talk Hour"))


class LongTitleTests(MembershipFixture):
    def test_long_combined_names_keep_part_and_recovered_suffixes(self):
        a = self.program("A" * 160, utc(1, 6), utc(1, 7), program="Alpha")
        b = self.program("B" * 160, utc(1, 7), utc(1, 8), program="Beta")
        rec = self.root(a, b)
        leg = self.file(rec, "long.flac", utc(1, 6, 30), utc(1, 8, 0, 5), ordinal=1, recovered=True)
        artist, title = library_metadata(leg)
        self.assertEqual(artist, "Alpha")
        self.assertLessEqual(len(title), TITLE_LIMIT)
        self.assertTrue(title.endswith("… (part 2) (recovered)"), title[-40:])
        self.assertTrue(title.startswith("A" * 160 + " + B"))


class RegistrationBehaviorTests(MembershipFixture):
    def test_registration_opt_out_and_recovered_review_are_unchanged(self):
        x = self.program("Morning Show - 2026-12-01", utc(1, 6), utc(1, 7))
        RecordingOccurrence.objects.filter(pk=x.pk).update(library="off")
        rec = self.root(x)
        rec.applied = dict(rec.applied, register_library=True)
        rec.save(update_fields=["applied"])
        self.assertFalse(register_library(rec))
        RecordingOccurrence.objects.filter(pk=x.pk).update(library="on")
        self.assertTrue(register_library(rec))
        # A recovered file of unknown placement is still offered only through explicit review.
        leg = self.file(rec, "recovered.flac", recovered=True, library_state="review")
        row = self.listed()[str(leg.pk)][x.label]
        self.assertTrue(row["actions"]["add_to_library"])
        self.assertTrue(row["actions"]["review_required"])
        refused = self.add(leg)
        self.assertEqual(refused.status_code, 409)
        self.assertTrue(refused.json()["review_required"])
