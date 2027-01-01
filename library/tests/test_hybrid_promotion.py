"""r0199, 2.8-A: Hybrid promotion, targeted exposure followed by weighted preference, in one share. And that the other modes are as before."""
import csv
import io
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client

from library.models import LogItem, MediaReview, PlaylistLog, Rotation, RotationPolicy, RotationSlot
from library.services import category_health, log_builder, new_music, new_music_report, rotation_policy
from library.tests.test_new_music_promotion import DAY, Promoted
from updatecenter.management.commands.updatecenter_probe import _classify_operation


class Hybrid(Promoted):
    def hybrid(self, **values):
        return self.policy(**{"promotion": "hybrid", "max_share": 100, "window_days": 40, "target_days": 30, "debut_days": 7,
                              "target_spins": 3, **values})

    def stage(self, track, category=None, **values):
        """(is it owed a slot, is it preferred in a draw)"""
        policy, category = self.hybrid(**values), category or self.rock
        return track.pk in policy.due(category), track.pk in policy.boosted(category)

    def state(self, track):
        return next(row for row in new_music_report.page(new_music_report.clean({}), 1, self.now)["items"] if row["id"] == track.pk)


class Stages(Hybrid):
    ordinary = 4

    def test_from_the_first_day_to_the_end_of_the_window(self):
        names = {"awaiting_debut": "Awaiting its debut", "behind": "Targeted exposure: behind its target",
                 "on_schedule": "Targeted exposure: on schedule", "achieved_weighted": "Target reached, weighted preference continues",
                 "elapsed_weighted": "Target period over, weighted preference continues", "expired": "Window over"}
        for days, plays, owed, preferred, state in (
                (0, 0, True, True, "awaiting_debut"), (20, 0, True, True, "awaiting_debut"),
                (20, 1, True, True, "behind"), (5, 1, False, True, "on_schedule"),
                (20, 3, False, True, "achieved_weighted"), (35, 3, False, True, "achieved_weighted"),
                (29.99, 2, True, True, "behind"), (30.01, 2, False, True, "elapsed_weighted"), (39.99, 0, False, True, "elapsed_weighted"),
                (40.01, 0, False, False, "expired"), (40.01, 3, False, False, "expired")):
            with self.subTest(days=days, plays=plays):
                track = self.fresh(days=days)
                for n in range(plays):
                    self.airs(track, self.now - timedelta(days=days) + timedelta(hours=n + 1))
                self.assertEqual(self.stage(track), (owed, preferred))
                row = self.state(track)
                self.assertEqual((row["state"], row["state_name"]), (state, names[state]))
                self.assertEqual((bool(row["targeted_in"]), bool(row["preferred_in"]), row["urgency"] is not None), (owed, preferred, owed))
                self.assertEqual(row["factors"]["new_music"], 6 if preferred else 1)

    def test_an_operator_ends_both(self):
        track = self.fresh(days=3)
        new_music.end([track.pk], user=get_user_model().objects.create_superuser("op"), now=self.now)
        self.assertEqual(self.stage(track), (False, False))
        self.assertEqual(self.state(track)["state"], "expired")

    def test_upcoming_plays_hold_back_but_end_nothing(self):
        track = self.fresh(days=10)
        for n in range(3):
            self.scheduled(track, when=self.now + (n + 1) * DAY, hour=n)
        self.assertEqual(self.stage(track), (False, True))
        self.assertEqual(self.state(track)["state"], "awaiting_debut")                  # nothing has aired
        LogItem.objects.all().delete()
        self.assertEqual(self.stage(track), (True, True))

    def test_copies_have_one_promotion(self):
        first = self.fresh(days=5)
        copy = self.track(title=first.title, artist=first.artist)
        new_music.sweep()
        policy = self.hybrid()
        self.assertEqual((set(policy.due(self.rock)), set(policy.boosted(self.rock))), ({first.pk}, {first.pk}))
        for n in range(3):
            self.airs(copy, self.now - DAY * (n + 1))                                   # a play of any copy counts for all
        self.assertEqual(self.stage(first), (False, True))

    def test_categories_have_their_own_rules(self):
        track = self.fresh(days=20, also=[self.jazz])
        self.rule(self.jazz, target_spins=9)
        for n in range(3):
            self.airs(track, self.now - DAY * (n + 1))
        self.assertEqual((self.stage(track), self.stage(track, self.jazz)), ((False, True), (True, True)))
        self.rule(self.rock, excluded=True)
        self.assertEqual((self.stage(track), self.stage(track, self.jazz)), ((False, False), (True, True)))
        self.assertEqual(self.stage(track, self.news), (False, False))

    def test_one_share_for_both(self):
        owed, done = self.fresh(days=3), self.fresh(days=10)
        for n in range(3):
            self.airs(done, self.now - DAY * (n + 1))
        for n in range(10):
            self.scheduled(self.old[n % 4] if n > 1 else done, when=self.now - timedelta(hours=n + 1), played=True, hour=n)
        self.assertEqual((self.stage(owed, max_share=20), self.stage(done, max_share=20)), ((False, False), (False, False)))
        self.assertEqual((self.stage(owed, max_share=40), self.stage(done, max_share=40)), ((True, True), (False, True)))
        policy = self.hybrid(max_share=28)                                              # room for one: 2 of 10, and then 3 of 11
        policy.picked(done, self.rock)                                                  # taken by the weighted preference
        self.assertEqual((policy.due(self.rock), policy.boosted(self.rock)), ({}, frozenset()))

    def test_hold_and_ready(self):
        track = self.fresh(days=3)
        MediaReview.objects.create(track=track, current=True, decision=MediaReview.Decision.HELD, created_at=self.now,
                                   ready_before=True, ready_after=True)
        self.assertEqual(self.stage(track), (False, False))
        self.assertEqual(self.state(track)["state"], "ineligible")

    def test_reports(self):
        done = self.fresh(days=10)
        for n in range(3):
            self.airs(done, self.now - DAY * (n + 1))
        self.fresh(days=1)
        self.hybrid()
        lines = list(csv.reader(io.StringIO("".join(list(new_music_report.export(new_music_report.clean({})))[1:]))))
        self.assertEqual({line[lines[0].index("State")] for line in lines[1:]},
                         {"Awaiting its debut", "Target reached, weighted preference continues"})
        client = Client()
        client.force_login(get_user_model().objects.create_superuser("op"))
        page = client.get("/reports/new-music/", secure=True)
        self.assertContains(page, "Target period over, weighted preference continues")
        row = next(r for r in category_health.report()["rows"] if r["name"] == self.rock.name)
        self.assertEqual((row["new"]["tracks"], row["new"]["after"]), (2, 1))
        self.policy(promotion="weighted")
        self.assertNotContains(client.get("/reports/new-music/", secure=True), "weighted preference continues")


class Built(Hybrid):
    def how(self, **values):
        self.hybrid(**values)
        ctx = self.plan()
        return ctx, [(pick["track"].pk, pick["preference"]) for pick in ctx.picks]

    def test_who_is_owed_goes_first_then_the_others_are_preferred(self):
        owed, done = self.fresh(days=3), self.fresh(days=10)
        for n in range(3):
            self.airs(done, self.now - DAY * (n + 1))
        ctx, picks = self.how(new_music_factor=100)
        self.assertEqual(picks[0], (owed.pk, "targeted"))
        self.assertIn((done.pk, "weighted"), picks)
        self.assertEqual((ctx.diagnostics.promoted_picks, ctx.diagnostics.preferred_picks), (1, 1))
        for pick in ctx.picks:                                                          # and the end of the hour goes by length alone
            if (pick["scheduled_time"] - self.hour).total_seconds() > 3600 - log_builder.PAIR_LANDING_THRESHOLD_SECONDS:
                self.assertEqual(pick["preference"], "")

    def test_the_row_keeps_how(self):
        owed, done = self.fresh(days=3), self.fresh(days=10)
        for n in range(3):
            self.airs(done, self.now - DAY * (n + 1))
        self.hybrid(new_music_factor=100)
        rotation = Rotation.objects.create(name="H")
        for position in range(20):
            RotationSlot.objects.create(rotation=rotation, position=position, category=self.rock)
        log, _ = log_builder._build_from_rotation(self.hour.date(), self.hour.hour, rotation)
        found = {i.track_id: i.new_music_preference for i in log.items.all() if i.new_music_preference}
        self.assertEqual(found, {owed.pk: "targeted", done.pk: "weighted"})

    def test_separation_comes_first_and_an_owed_track_is_not_forced(self):
        from library.models import RecencyConfig
        RecencyConfig.objects.update(artist_separation=5, title_separation=5)
        owed = self.fresh(days=3)
        self.scheduled(owed, when=self.hour - timedelta(hours=1), played=True, hour=(self.hour.hour - 1) % 24)
        _ctx, picks = self.how(target_spins=9)
        self.assertNotIn(owed.pk, [pk for pk, _ in picks[:15]])
        self.assertEqual({how for _, how in picks}, {""})

    def test_live_fill(self):
        owed = self.fresh(days=3)
        log = PlaylistLog.objects.create(date=self.hour.date(), hour=self.hour.hour, status="approved")
        picks = [{"position": 0, "scheduled_time": self.hour, "track": self.old[0], "category": self.rock}]
        log_builder.fill_remaining_hour(picks, 200, self.hour, policy=self.hybrid())
        items = log_builder.append_fill_items(log, picks[1:], 1)
        self.assertIn((owed.pk, "targeted"), [(item.track_id, item.new_music_preference) for item in items])


class Unchanged(Hybrid):
    ordinary = 4

    def test_the_other_modes(self):
        owed, done = self.fresh(days=3), self.fresh(days=10)
        for n in range(3):
            self.airs(done, self.now - DAY * (n + 1))
        for mode, due, boosted in (("disabled", set(), set()), ("weighted", set(), {owed.pk, done.pk}), ("targeted", {owed.pk}, {owed.pk}),
                                   ("hybrid", {owed.pk}, {owed.pk, done.pk})):
            policy = self.policy(promotion=mode, max_share=100)
            self.assertEqual((set(policy.due(self.rock)), set(policy.boosted(self.rock))), (due, boosted), mode)
        self.policy(promotion="targeted", max_share=100)
        self.assertEqual(self.state(done)["state_name"], "Target reached")

    def test_an_upgrade_selects_nothing_and_is_additive(self):
        self.assertEqual(RotationPolicy._meta.get_field("promotion").default, "disabled")
        loader = MigrationExecutor(connection).loader
        for name in ("0128_logitem_new_music_selection", "0129_hybrid_promotion"):
            state = loader.project_state([("library", name)], at_end=False)
            for operation in loader.get_migration("library", name).operations:
                before = state.clone()
                operation.state_forwards("library", state)
                self.assertEqual(_classify_operation(operation, app_label="library", before_state=before, after_state=state)["classification"],
                                 "additive", operation)

    def test_r0198s_rules_read_hybrid_as_no_promotion(self):
        """A process that still runs r0198 after an operator chose Hybrid prefers nobody until its restart: it compares with its two modes."""
        self.fresh(days=3)
        promotion = self.hybrid().promotion
        self.assertNotIn(promotion.mode, (rotation_policy.WEIGHTED, rotation_policy.TARGETED))
