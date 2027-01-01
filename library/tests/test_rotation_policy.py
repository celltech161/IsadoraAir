"""Roadmap 2.8-A: what a Track weight counts for, new-music promotion, and how the log builder uses both."""
import math
import random
from collections import Counter
from datetime import timedelta
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from library.models import (Artist, Category, CategoryKind, Holiday, LogFillConfig, LogItem, NewMusicTrack, PlayEvent, PlaylistLog,
                            RecencyConfig, Rotation, RotationPolicy, RotationPolicyCategory, RotationSlot, Track)
from library.services import log_builder, new_music, rotation_policy
from library.services.rotation_policy import DEFAULT, LEGACY, Entitlement, Promotion, Rule, SelectionPolicy

NOW = timezone.now()


class Station(TestCase):
    """A music category and a spoken one, and the Tracks a test asks for, each by its own artist."""

    @classmethod
    def setUpTestData(cls):
        cls.music = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})[0]
        cls.talk = CategoryKind.objects.get_or_create(code="talk", defaults={"name": "Talk"})[0]
        cls.rock = Category.objects.create(code="RPROCK", name="RP Rock", kind=cls.music)
        cls.jazz = Category.objects.create(code="RPJAZZ", name="RP Jazz", kind=cls.music)
        cls.news = Category.objects.create(code="RPNEWS", name="RP News", kind=cls.talk)

    number = 0

    def track(self, category=None, title=None, artist=None, ready=True, **values):
        Station.number += 1
        n = Station.number
        values.setdefault("duration_seconds", 200)
        return Track.objects.create(
            filepath=f"/srv/isadoraair/music/rp{n}.flac", filename=f"rp{n}.flac", title=title or f"RP Title {n}",
            artist=artist or Artist.objects.get_or_create(name=f"RP Artist {n}")[0], category=category or self.rock,
            ready2air=ready, **values)

    def policy(self, **values):
        RotationPolicy.objects.update_or_create(pk=1, defaults={"baseline_at": NOW - timedelta(days=400), **values})
        return rotation_policy.load()

    def new(self, track, days=0, **values):
        return NewMusicTrack.objects.create(
            track=track, identities=[new_music.identity(track.artist.name, track.title)], title=track.title, artist=track.artist.name,
            origin="approved", started_at=timezone.now() - timedelta(days=days), **values)

    def airs(self, track, when=None, **values):
        when = when or timezone.now()
        return PlayEvent.objects.create(track=track, track_title=track.title, track_artist=track.artist.name, started_at=when, **values)

    def scheduled(self, track, category=None, when=None, played=False, status="approved", hour=3):
        when = when or timezone.now() + timedelta(hours=2)
        log = PlaylistLog.objects.get_or_create(date=when.date(), hour=hour, defaults={"status": status})[0]
        return LogItem.objects.create(playlist_log=log, position=log.items.count(), scheduled_time=when, track=track,
                                      category=category or track.category, played_at=when if played else None)


class FormulaTests(Station):
    def sql(self, track, policy, codes=None, promoted=()):
        sql, params = log_builder._effective_weight_sql(codes, policy, promoted)
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT {sql} FROM library_track WHERE id = %s", [*params, track.pk])
            return float(cursor.fetchone()[0])

    def test_sql_and_python_agree_for_every_weight_age_policy_and_promotion(self):
        odd = SelectionPolicy(multipliers=(0.01, 0.01, 0.7, 2.5, 40, 100), never_played=7.5, dormant=1.1, new_music=4)
        track = self.track()
        for policy in (DEFAULT, LEGACY, odd):
            for level in range(6):
                for last in (None, NOW, NOW - timedelta(hours=5), NOW - timedelta(days=364), NOW - timedelta(days=366),
                             NOW - timedelta(days=4000), NOW + timedelta(minutes=5)):
                    for promoted in ((), (track.pk,)):
                        Track.objects.filter(pk=track.pk).update(rotation_weight=level, last_played_at=last)
                        want = log_builder.compute_effective_weight(level, 0, last, policy=policy, promoted=bool(promoted))
                        self.assertAlmostEqual(self.sql(track, policy, promoted=promoted) / want, 1, places=2)

    def test_sql_and_python_agree_with_a_holiday_boost(self):
        holiday = Holiday.objects.create(code="RPHOL", name="H", month=1, day=1, max_weight_boost=3)
        track = self.track(rotation_weight=0)
        track.holidays.add(holiday)
        for policy in (DEFAULT, LEGACY):
            self.assertAlmostEqual(self.sql(track, policy, ["RPHOL"]) / rotation_policy.weight(policy, 0, 3, None, now=NOW), 1,
                                   places=3)

    def test_the_former_weighting_is_exactly_reproduced(self):
        for level in range(6):
            for boost in (0, 2):
                for days, bonus in ((1, 1), (366, 2), (None, 2)):
                    last = None if days is None else NOW - timedelta(days=days)
                    former = (level + 1 + boost) * (1 + math.log(1 + 24 * (days or 365))) * bonus
                    self.assertAlmostEqual(rotation_policy.weight(LEGACY, level, boost, last, now=NOW) * 3, former, places=6)

    def test_the_factors_combine_as_documented(self):
        def f(*args, **kw):
            return rotation_policy.factors(DEFAULT, *args, now=NOW, **kw)
        self.assertEqual([f(level, 0, NOW)[0] for level in range(6)], [0.25, 0.5, 1, 1.5, 3, 6])
        self.assertEqual(f(2, 0, None, promoted=True)[2:], (3, 6))                      # 18 for new and never played
        self.assertEqual(f(2, 0, NOW, promoted=True)[2:], (1, 6))                       # its first play ends the 3
        self.assertEqual(f(2, 0, NOW - timedelta(days=366))[2], 2)                      # dormant, not also never played
        self.assertEqual(f(2, 0, None)[1], f(2, 0, NOW - timedelta(days=365))[1])       # a finite wait

    def test_draws_follow_the_weights_and_weight_0_is_drawn_too(self):
        last = timezone.now() - timedelta(days=5)
        tracks = {self.track(rotation_weight=w, last_played_at=last).pk: w for w in range(6)}
        counts, policy = Counter(), self.policy()
        for _ in range(1200):
            counts[tracks[log_builder._weighted_order(log_builder._tracks_for_category(self.rock), policy=policy).first().pk]] += 1
        for level, multiplier in enumerate(rotation_policy.DEFAULT_MULTIPLIERS):
            expected = 1200 * multiplier / 12.25
            self.assertLess(abs(counts[level] - expected), 5 * math.sqrt(expected) + 1, (level, counts))
        self.assertGreater(counts[0], 0)


class OneChanceEachTests(Station):
    """r0197: a Track of several categories came once for each of them, and every row drew its own random number."""

    def test_additional_categories_do_not_multiply_a_tracks_chance(self):
        last = timezone.now() - timedelta(days=5)
        several, single = self.track(last_played_at=last), self.track(last_played_at=last)
        kind = CategoryKind.objects.create(code="rpother", name="O")
        several.additional_categories.set([Category.objects.create(code=f"RPX{i}", name=f"X{i}", kind=kind) for i in range(4)])
        draws = Counter(log_builder._weighted_order(log_builder._tracks_for_category(self.rock)).first().pk for _ in range(600))
        self.assertLess(draws[several.pk], 380, draws)
        self.assertGreater(draws[single.pk], 220, draws)

    def test_a_pool_lists_each_track_once(self):
        track = self.track(self.jazz)
        track.additional_categories.set([self.rock, self.jazz])
        holiday = Holiday.objects.create(code="RPONE", name="H", month=1, day=1)
        track.holidays.add(holiday)
        for pool in (log_builder._tracks_for_category(self.rock), log_builder._tracks_for_category(self.jazz),
                     log_builder._music_holiday_pool(["RPONE"], None)):
            self.assertEqual(list(pool.values_list("pk", flat=True)), [track.pk])


class SettingsTests(Station):
    def test_invalid_settings_are_refused(self):
        for values in ({"weight_0": 0}, {"weight_3": -1}, {"weight_5": 101}, {"weight_5": float("inf")}, {"weight_4": float("nan")},
                       {"weight_1": 0.1}, {"never_played_factor": 0}, {"new_music_factor": 1e9}, {"debut_days": 31},
                       {"target_days": 60}, {"max_share": 0}, {"max_share": 101}, {"target_spins": 0}, {"promotion": "always"}):
            with self.subTest(values), self.assertRaises(ValidationError):
                RotationPolicy(**values).full_clean()
        RotationPolicy().full_clean()
        RotationPolicy(**{f"weight_{n}": 1 for n in range(6)}).full_clean()             # equal is allowed

    def test_without_a_row_the_defaults_apply_and_promotion_is_off(self):
        RotationPolicy.objects.all().delete()
        self.assertEqual(rotation_policy.load(), DEFAULT)
        self.assertEqual(RotationPolicy().promotion, "disabled")

    def test_the_installation_wrote_down_what_is_not_new(self):
        self.assertIsNotNone(RotationPolicy.objects.get().baseline_at)

    def test_a_category_can_differ_or_be_left_out(self):
        self.policy(promotion="weighted", target_spins=3, max_share=20)
        RotationPolicyCategory.objects.create(category=self.rock, target_spins=9, max_share=50)
        RotationPolicyCategory.objects.create(category=self.jazz, excluded=True)
        rules = rotation_policy.rules(RotationPolicy.objects.get())
        self.assertEqual((rules[self.rock.pk].target_spins, rules[self.rock.pk].max_share), (9, 0.5))
        self.assertNotIn(self.jazz.pk, rules)
        self.assertNotIn(self.news.pk, rules)


class PromotionStateTests(SimpleTestCase):
    def new(self, days, spins=0, upcoming=(), **rule):
        """The urgency after so many days; ``upcoming`` in days from now."""
        return Entitlement(NOW - timedelta(days=days), None, spins, [NOW + timedelta(days=n) for n in upcoming]).urgency(Rule(**rule), NOW)

    def test_urgency(self):
        self.assertGreater(self.new(0), 0)                                              # a debut is owed at once
        self.assertGreater(self.new(6), self.new(1))                                    # and more so towards its deadline
        self.assertEqual(self.new(1, spins=1), 0)                                       # one of three after a day: on schedule
        self.assertGreater(self.new(15, spins=1), 0)                                    # one after half the period: behind
        self.assertEqual(self.new(15, spins=3), 0)                                      # reached
        self.assertEqual(self.new(1, upcoming=[1]), 0)                                    # it is in a log already
        self.assertEqual(self.new(31), 0)                                               # the period is over
        self.assertGreater(self.new(6, upcoming=[2]), 0)                                # in a log, but after the first play is due
        self.assertEqual(self.new(8, upcoming=[2]), 0)                                  # too late already, and on its way
        self.assertGreater(self.new(29, spins=2, upcoming=[2]), 0)                      # the third comes after the period
        self.assertEqual(self.new(20, target_days=15), 0)
        self.assertEqual(self.new(5, window_days=5), 0)

    def test_the_share_limits_promotion_within_a_category(self):
        class Slot:
            pk = 1
        new = set(range(100))
        promotion = Promotion("weighted", NOW, {1: Rule(max_share=0.2)}, {n: Entitlement(NOW) for n in new}, {1: new}, {1: new})
        taken = 0
        for position in range(200):
            promoted = bool(promotion.boosted(Slot))
            taken += promoted
            promotion.picked(position % 100 if promoted else 999, Slot)
            self.assertLessEqual(taken, 0.2 * (position + 1) + 1e-9)
        self.assertEqual(taken, 40)
        Slot.pk = 2
        self.assertEqual(promotion.boosted(Slot), frozenset())                          # a category that does not take part


class PromotionLoadTests(Station):
    def test_disabled_promotes_nothing_and_asks_nothing(self):
        self.new(self.track())
        self.policy(promotion="disabled")
        with self.assertNumQueries(1):
            policy = rotation_policy.load()
        self.assertIsNone(policy.promotion)
        self.assertEqual(policy.boosted(self.rock), frozenset())

    def test_only_what_aired_counts_as_a_play(self):
        track, other = self.track(), self.track()
        self.new(track, days=10)
        self.new(other, days=10)
        self.airs(track, NOW - timedelta(days=5))
        self.airs(track, NOW - timedelta(days=11))                                      # before its window
        self.scheduled(track)                                                           # upcoming
        self.scheduled(other, when=NOW - timedelta(days=1), hour=4)                     # skipped: never aired
        self.scheduled(other, when=NOW + timedelta(days=1), hour=5, status="draft")     # not approved
        found = self.policy(promotion="targeted").promotion.tracks
        self.assertEqual((found[track.pk].spins, len(found[track.pk].upcoming)), (1, 1))
        self.assertEqual((found[other.pk].spins, found[other.pk].upcoming), (0, []))

    def test_the_log_that_is_being_replaced_does_not_count(self):
        track = self.track()
        self.new(track)
        item = self.scheduled(track)
        self.policy(promotion="targeted")
        log = item.playlist_log
        self.assertEqual(rotation_policy.load(building=(log.date, log.hour)).promotion.tracks[track.pk].upcoming, [])

    def test_who_is_promoted(self):
        fresh, old, ended, known, spoken = (self.track() for _ in range(5))
        Track.objects.filter(pk=spoken.pk).update(category=self.news)
        self.new(fresh)
        self.new(old, days=31)
        self.new(ended, ended_at=NOW)
        self.new(spoken)
        NewMusicTrack.objects.filter(pk=self.new(known).pk).update(origin="known")
        self.assertEqual(self.policy(promotion="weighted", max_share=100).boosted(self.rock), {fresh.pk})

    def test_the_settings_stay_the_same_within_a_build(self):
        before = self.policy(weight_5=6)
        RotationPolicy.objects.update(weight_5=50, promotion="targeted")
        self.assertEqual(before.multipliers[5], 6)
        self.assertEqual(rotation_policy.load().multipliers[5], 50)


class FirstApprovalTests(Station):
    def setUp(self):
        self.policy()

    def record(self, track):
        return NewMusicTrack.objects.filter(track=track).first()

    def approve(self, track):
        with self.captureOnCommitCallbacks(execute=True):
            Track.objects.filter(pk=track.pk).update(ready2air=True)

    def test_the_window_begins_at_the_first_approval_not_at_the_import(self):
        track = self.track(ready=False)
        new_music.sweep()
        self.assertIsNone(self.record(track))
        self.approve(track)
        self.assertEqual(self.record(track).origin, "approved")

    def test_saving_a_track_that_is_approved_begins_it_too(self):
        with self.captureOnCommitCallbacks(execute=True):
            track = self.track()
        self.assertEqual(self.record(track).origin, "approved")

    def test_nothing_begins_it_again(self):
        track = self.track(ready=False)
        self.approve(track)
        NewMusicTrack.objects.update(started_at=NOW - timedelta(days=20))
        Track.objects.filter(pk=track.pk).update(ready2air=False)
        self.approve(track)                                                             # withdrawn and approved again
        with self.captureOnCommitCallbacks(execute=True):                               # new metadata, file facts and analysis
            track.refresh_from_db()
            track.title, track.duration_seconds, track.waveform_path = "Another", 100, "x.json"
            track.save()
        new_music.sweep()
        self.assertEqual(self.record(track).started_at, NOW - timedelta(days=20))
        self.assertEqual(NewMusicTrack.objects.count(), 1)

    def test_an_approval_written_past_the_model_is_found_before_the_next_build(self):
        track = self.track(ready=False)
        Track._base_manager.filter(pk=track.pk).update(ready2air=True)
        new_music.sweep()
        self.assertEqual(self.record(track).origin, "approved")

    def test_the_library_from_before_the_installation_is_not_new(self):
        track = self.track(ready=False)
        RotationPolicy.objects.update(baseline_at=timezone.now())
        self.approve(track)
        new_music.sweep()
        self.assertIsNone(self.record(track))

    def test_without_the_moment_of_installation_nothing_is_new(self):
        RotationPolicy.objects.update(baseline_at=None)
        self.track()
        self.assertEqual(new_music.sweep(), 0)

    def test_an_import_of_the_same_recording_continues_or_is_not_new(self):
        artist = Artist.objects.create(name="RP Same")
        first = self.track(title="Song", artist=artist)
        new_music.sweep()
        NewMusicTrack.objects.update(started_at=NOW - timedelta(days=9))
        self.airs(first, NOW - timedelta(days=3))
        first.delete()
        again = self.track(title=" song ", artist=artist)
        new_music.sweep()
        record = self.record(again)
        self.assertEqual((record.origin, record.started_at), ("continued", NOW - timedelta(days=9)))
        self.assertEqual(self.policy(promotion="weighted").promotion.tracks[again.pk].spins, 1)
        # Of one that was in the Library before, or that only the play records still know:
        old = self.track(title="Old", artist=artist)
        Track.objects.filter(pk=old.pk).update(created_at=NOW - timedelta(days=500))
        PlayEvent.objects.create(track_title="Gone", track_artist="RP Same", started_at=NOW - timedelta(days=90))
        copies = [self.track(title="Old", artist=artist), self.track(title="GONE", artist=artist)]
        new_music.sweep()
        self.assertEqual([self.record(track).origin for track in copies], ["known", "known"])

    def test_parts_and_conversions_are_as_new_as_their_original(self):
        original, part, late = self.track(), self.track(), self.track()
        self.new(original, days=12)
        new_music.follow(original.pk, [original.pk, part.pk])
        self.assertEqual(self.record(part).started_at, self.record(original).started_at)
        NewMusicTrack.objects.filter(track=original).delete()
        Track.objects.filter(pk=original.pk).update(created_at=NOW - timedelta(days=500))
        new_music.follow(original.pk, [late.pk])
        self.assertEqual(self.record(late).origin, "known")

    def test_an_error_does_not_undo_the_approval(self):
        track = self.track(ready=False)
        with patch.object(new_music, "register", side_effect=RuntimeError("x")), self.assertLogs("library.services.new_music"):
            self.approve(track)
        track.refresh_from_db()
        self.assertTrue(track.ready2air)

    def test_an_operator_enrolls_and_ends(self):
        from django.contrib.auth.models import User
        user = User.objects.create(username="rp")
        track, waiting = self.track(), self.track(ready=False)
        Track.objects.filter(pk=track.pk).update(created_at=NOW - timedelta(days=500))
        self.assertEqual(new_music.enroll([track.pk, waiting.pk], user=user), {"changed": 1, "skipped": 1})
        self.assertEqual(self.policy(promotion="weighted", max_share=100).boosted(self.rock), {track.pk})
        self.assertEqual(new_music.end([track.pk], user=user)["changed"], 1)
        self.assertEqual(rotation_policy.load().boosted(self.rock), frozenset())
        with self.assertRaises(new_music.Refused):
            new_music.enroll([], user=user)


class BuildTests(Station):
    """Whole hours, planned by the real builder."""

    def setUp(self):
        RecencyConfig.objects.update_or_create(pk=1, defaults={"artist_separation": 0, "title_separation": 0})
        LogFillConfig.load()
        LogFillConfig.objects.update(strategy="fixed_category", fallback_category=self.rock)
        Holiday.objects.all().delete()
        self.old = [self.track(last_played_at=NOW - timedelta(days=3)) for _ in range(40)]
        self.hour = timezone.localtime(NOW + timedelta(days=1))

    def plan(self, *categories):
        rotation = Rotation.objects.create(name=f"RP {Station.number} {random.random()}")
        for position, category in enumerate(categories or [self.rock] * 20):
            RotationSlot.objects.create(rotation=rotation, position=position, category=category)
        ctx, records, error = log_builder._plan_hour(
            self.hour.date(), self.hour.hour, [log_builder._plan_for_rotation(rotation)], 3600)
        self.assertIsNone(error)
        return ctx, records

    def ids(self, ctx):
        return [pick["track"].pk for pick in ctx.picks]

    def test_targeted_exposure_gives_a_new_track_its_debut_within_the_share(self):
        news = [self.track() for _ in range(10)]
        for track in news:
            self.new(track)
        self.policy(promotion="targeted", max_share=20, never_played_factor=0.01)
        ctx, _ = self.plan()
        chosen = [pk for pk in self.ids(ctx) if pk in {t.pk for t in news}]
        self.assertGreaterEqual(ctx.diagnostics.promoted_picks, 1)
        self.assertLessEqual(ctx.diagnostics.promoted_picks, 0.2 * len(ctx.picks))
        self.assertEqual(len(chosen), len(set(chosen)))

    def test_off_means_no_promotion(self):
        self.new(self.track())
        self.policy(promotion="disabled")
        self.assertEqual(self.plan()[0].diagnostics.promoted_picks, 0)

    def test_a_target_never_overrides_what_makes_a_track_ineligible(self):
        blocked = self.track(blocked_slots=list(range(168)))
        off, elsewhere, separated = self.track(), self.track(self.jazz), self.track()
        for track in (blocked, off, elsewhere, separated):
            self.new(track)
        Track.objects.filter(pk=off.pk).update(ready2air=False)
        RecencyConfig.objects.update(artist_separation=48)
        recent = self.track(artist=separated.artist, category=self.jazz)
        self.scheduled(recent, when=NOW, played=True, hour=6)
        self.policy(promotion="targeted", max_share=100)
        ctx, _ = self.plan()
        self.assertEqual(ctx.diagnostics.promoted_picks, 0)
        self.assertFalse({blocked.pk, off.pk, elsewhere.pk} & set(self.ids(ctx)))

    def test_an_additional_category_counts_as_its_own(self):
        track = self.track(self.jazz)
        track.additional_categories.add(self.rock)
        self.new(track)
        self.policy(promotion="targeted", max_share=100)
        self.assertIn(track.pk, self.ids(self.plan()[0]))

    def test_nothing_to_promote_leaves_the_ordinary_pool(self):
        self.policy(promotion="targeted")
        ctx, _ = self.plan()
        self.assertGreaterEqual(ctx.accumulated_seconds, 3570)

    def test_a_spoken_slot_is_never_promoted(self):
        for _ in range(3):
            self.new(self.track(self.news))
        policy = self.policy(promotion="targeted", max_share=100)
        self.assertEqual((policy.due(self.news), policy.boosted(self.news)), ({}, frozenset()))

    def test_a_holiday_slot_without_a_holiday_track_plays_ordinary_music(self):
        day = self.hour.date()
        Holiday.objects.create(code="RPEMPTY", name="E", month=day.month, day=day.day, max_share=1)
        self.policy()
        ctx, _ = self.plan()
        self.assertEqual(ctx.diagnostics.pool_exhausted_picks, 0)
        self.assertGreater(ctx.diagnostics.holiday_fallbacks, 0)
        self.assertGreaterEqual(ctx.accumulated_seconds, 3570)
        self.assertEqual(len(self.ids(ctx)), len(set(self.ids(ctx))))

    def test_a_category_of_holiday_tracks_only_keeps_them(self):
        day = self.hour.date()
        holiday = Holiday.objects.create(code="RPALL", name="A", month=day.month, day=day.day, max_share=0)
        track = self.track(self.jazz)
        track.holidays.add(holiday)
        self.policy()
        ctx, _ = self.plan(self.jazz, *[self.rock] * 19)
        self.assertEqual(ctx.picks[0]["track"].pk, track.pk)
        # With ordinary Tracks in the category, its holiday Tracks still wait for a holiday slot.
        plain = self.track(self.jazz)
        self.assertEqual(self.plan(self.jazz, *[self.rock] * 19)[0].picks[0]["track"].pk, plain.pk)

    def test_an_empty_slot_is_named_with_its_reason(self):
        from monitoring.models import SystemEvent
        empty = Category.objects.create(code="RPEMPTYC", name="RP Empty", kind=self.talk)
        unready = Category.objects.create(code="RPOFF", name="RP Off", kind=self.talk)
        self.track(unready, ready=False)
        blocked = Category.objects.create(code="RPBLK", name="RP Blocked", kind=self.talk)
        self.track(blocked, blocked_slots=list(range(168)))
        self.policy()
        ctx, records = self.plan(empty, self.rock, unready, blocked, *[self.rock] * 18)
        log_builder._emit_selection_diagnostics(ctx, records)
        event = SystemEvent.objects.get(title="Hour log selection needs attention")
        hour = f"Hour {self.hour.hour:02d}:00, slot"
        self.assertEqual(event.detail["reasons"], [
            f"{hour} 1 (RP Empty): the category has no Tracks",
            f"{hour} 3 (RP Off): none of the category's 1 Track(s) is Ready to Air",
            f"{hour} 4 (RP Blocked): all 1 Ready to Air Track(s) of the category are blocked at this hour"])

    def test_the_list_of_empty_slots_is_bounded(self):
        empty = Category.objects.create(code="RPEMPTYC", name="RP Empty", kind=self.talk)
        self.policy()
        ctx, _ = self.plan(*[empty] * 30, *[self.rock] * 18)
        self.assertEqual((len(ctx.diagnostics.unfilled), ctx.diagnostics.pool_exhausted_picks), (12, 30))

    def test_the_builder_reads_the_settings_once(self):
        self.new(self.track())
        self.policy(promotion="targeted")
        with patch.object(rotation_policy, "load", wraps=rotation_policy.load) as load:
            self.plan()
        self.assertEqual(load.call_count, 1)

    def test_an_approved_log_is_not_touched(self):
        item = self.scheduled(self.old[0])
        self.policy(weight_5=99, promotion="targeted")
        item.refresh_from_db()
        self.assertEqual(item.track_id, self.old[0].pk)
