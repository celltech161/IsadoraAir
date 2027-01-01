"""Roadmap 2.8-A: where promotion may act (category, time, share, separation), what counts for it, and that one recording has one
entitlement. Each test states one rule of docs/ROTATION_WEIGHTS.md, "New music"."""
import contextlib
import csv
import io
import threading
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from library.models import (Artist, Category, CategoryKind, Holiday, LogFillConfig, LogItem, MediaReview, NewMusicTrack, PlayEvent,
                            PlaylistLog, RecencyConfig, Rotation, RotationPolicy, RotationPolicyCategory, RotationSlot, Track)
from library.services import log_builder, new_music, new_music_report, rotation_policy
from library.tests.test_rotation_policy import Station

DAY = timedelta(days=1)


class Promoted(Station):
    """An hour tomorrow, 40 ordinary Tracks in Rock, and no separation unless a test asks for it."""
    ordinary = 40

    def setUp(self):
        self.now = timezone.now()
        RecencyConfig.objects.update_or_create(pk=1, defaults={"artist_separation": 0, "title_separation": 0})
        LogFillConfig.load()
        LogFillConfig.objects.update(strategy="fixed_category", fallback_category=self.rock)
        Holiday.objects.all().delete()
        self.hour = (timezone.localtime(self.now) + DAY).replace(minute=0, second=0, microsecond=0)
        self.policy()
        self.old = [self.track(last_played_at=self.now - 3 * DAY) for _ in range(self.ordinary)]
        new_music.sweep()
        NewMusicTrack.objects.update(origin="known")

    def fresh(self, category=None, days=0.0, also=(), **values):
        """A Track that was first approved ``days`` ago, by the product's own registration."""
        track = self.track(category, **values)
        track.additional_categories.set(also)
        new_music.sweep()
        NewMusicTrack.objects.filter(track=track).update(started_at=self.now - timedelta(days=days))
        return track

    def rule(self, category, **values):
        return RotationPolicyCategory.objects.create(category=category, **values)

    def boosted(self, category, mode="weighted", **values):
        return set(self.policy(**{"promotion": mode, "max_share": 100, **values}).boosted(category))

    def due(self, category, **values):
        return set(self.policy(**{"promotion": "targeted", "max_share": 100, "target_spins": 3, **values}).due(category))

    def plan(self, *categories, seconds=3600):
        rotation = Rotation.objects.create(name=f"RP {timezone.now().timestamp()}")
        for position, category in enumerate(categories or [self.rock] * 20):
            RotationSlot.objects.create(rotation=rotation, position=position, category=category)
        ctx, _records, error = log_builder._plan_hour(
            self.hour.date(), self.hour.hour, [log_builder._plan_for_rotation(rotation)], seconds)
        self.assertIsNone(error)
        return ctx

    @contextlib.contextmanager
    def preferences(self):
        """What each draw preferred as new music: ``[("draw" or "fit", Track ids)]``."""
        seen, draw, fit = [], rotation_policy.weight_sql, log_builder._extract_fit_candidates

        def drawn(policy, boost="0", params=(), promoted_ids=()):
            seen.append(("draw", set(promoted_ids)))
            return draw(policy, boost, params, promoted_ids)

        def fitted(qs, active_holiday_codes=None, policy=None, **kw):
            seen.append(("fit", set(kw.get("promoted", ()))))
            return fit(qs, active_holiday_codes, policy, **kw)
        with patch.object(rotation_policy, "weight_sql", drawn), patch.object(log_builder, "_extract_fit_candidates", fitted):
            yield seen


class CategoryBoundaryTests(Promoted):
    def holiday(self, share=1):
        day = self.hour.date()
        return Holiday.objects.create(code="RPDAY", name="D", month=day.month, day=day.day, max_share=share)

    def test_a_holiday_slot_does_not_promote_new_music_of_another_category(self):
        mine, other = self.fresh(), self.fresh(self.jazz)
        holiday = self.holiday()
        for track in (mine, other, *self.old):
            track.holidays.add(holiday)
        self.policy(promotion="weighted", max_share=100)
        with self.preferences() as seen:
            ctx = self.plan()
        self.assertIn(mine.pk, seen[0][1])
        self.assertFalse([ids for _, ids in seen if other.pk in ids])
        self.assertTrue(ctx.picks)

    def test_the_holiday_pool_itself_stays_station_wide(self):
        other = self.track(self.jazz)
        other.holidays.add(self.holiday())
        self.policy(promotion="weighted")
        self.assertEqual(self.plan().picks[0]["track"].pk, other.pk)

    def test_only_members_of_the_scheduled_category_are_preferred(self):
        rock, jazz, both = self.fresh(), self.fresh(self.jazz), self.fresh(self.jazz, also=[self.rock])
        self.assertEqual(self.boosted(self.rock), {rock.pk, both.pk})
        self.assertEqual(self.boosted(self.jazz), {jazz.pk, both.pk})
        self.assertEqual(self.due(self.rock), {rock.pk, both.pk})

    def test_an_excluded_category_gets_no_promotion_and_does_not_take_it_from_another(self):
        track = self.fresh(self.rock, also=[self.jazz])
        self.rule(self.rock, excluded=True)
        for find in (self.boosted, self.due):
            self.assertEqual((find(self.rock), find(self.jazz)), (set(), {track.pk}))
        RotationPolicyCategory.objects.all().delete()
        self.rule(self.jazz, excluded=True)
        for find in (self.boosted, self.due):
            self.assertEqual((find(self.rock), find(self.jazz)), ({track.pk}, set()))

    def test_the_target_is_that_of_the_scheduled_category(self):
        track = self.fresh(self.rock, days=20, also=[self.jazz])
        self.rule(self.jazz, target_spins=9)
        for days in (1, 2, 3):
            self.airs(track, self.now - timedelta(days=days))
        self.assertEqual((self.due(self.rock), self.due(self.jazz)), (set(), {track.pk}))

    def test_several_categories_give_no_more_chances(self):
        many = [Category.objects.create(code=f"RPM{i}", name=f"RP M{i}", kind=self.music) for i in range(4)]
        pool = Category.objects.create(code="RPPOOL", name="RP Pool", kind=self.music)
        several, single = self.fresh(pool, also=many), self.fresh(pool)
        policy = self.policy(promotion="weighted", max_share=100)
        wins = sum(log_builder.pick_track(pool, set(), set(), 0, 0, self.hour, policy=policy).pk == several.pk for _ in range(400))
        self.assertTrue(140 < wins < 260, wins)
        self.assertEqual(policy.boosted(pool), {several.pk, single.pk})

    def test_a_spoken_slot_is_never_promoted_also_for_music_filed_there(self):
        self.fresh(self.rock, also=[self.news])
        self.fresh(self.news, also=[self.rock])
        for find in (self.boosted, self.due):
            self.assertEqual(find(self.news), set())


class TimeTests(Promoted):
    def test_the_window_counts_at_the_time_of_playing_not_of_building(self):
        ending = self.fresh(days=29.5)
        self.assertEqual(self.boosted(self.rock), {ending.pk})                          # now
        for mode in ("weighted", "targeted"):
            self.policy(promotion=mode, max_share=100)
            with self.preferences() as seen:
                ctx = self.plan()                                                       # tomorrow it is no longer new
            self.assertFalse([ids for _, ids in seen if ids], mode)
            self.assertEqual(ctx.diagnostics.promoted_picks, 0)

    def test_an_occurrence_after_the_first_play_is_due_is_not_that_play(self):
        track = self.fresh(days=6)
        self.scheduled(track, when=self.now + 3 * DAY)
        self.assertEqual(self.due(self.rock), {track.pk})
        LogItem.objects.update(scheduled_time=self.now + DAY / 2)
        self.assertEqual(self.due(self.rock), set())

    def test_an_occurrence_after_the_target_period_does_not_count(self):
        track = self.fresh(days=28)
        self.scheduled(track, when=self.now + 3 * DAY)
        self.assertEqual(self.due(self.rock, target_spins=1), {track.pk})
        LogItem.objects.update(scheduled_time=self.now + DAY)
        self.assertEqual(self.due(self.rock, target_spins=1), set())

    def test_a_late_first_play_that_is_scheduled_is_not_scheduled_again_and_again(self):
        track = self.fresh(days=8)
        self.assertEqual(self.due(self.rock), {track.pk})
        self.scheduled(track, when=self.now + DAY)
        self.assertEqual(self.due(self.rock), set())

    def test_what_was_missed_passed_over_or_given_up_does_not_count(self):
        track = self.fresh()
        item = self.scheduled(track, when=self.now + timedelta(hours=2))
        self.assertEqual(self.due(self.rock), set())
        later = self.scheduled(self.old[0], when=self.now + timedelta(hours=2, minutes=4))
        LogItem.objects.filter(pk=later.pk).update(played_at=self.now)                  # the operator went past it
        self.assertEqual(self.due(self.rock), {track.pk})
        LogItem.objects.filter(pk=later.pk).update(played_at=None)
        LogItem.objects.filter(pk=item.pk).update(playback_claimed_at=self.now - timedelta(hours=1))   # a deck took it, and never aired it
        self.assertEqual(self.due(self.rock), {track.pk})
        LogItem.objects.filter(pk=item.pk).update(playback_claimed_at=None, scheduled_time=self.now - timedelta(minutes=5))   # the hour runs late
        self.assertEqual(self.due(self.rock), set())
        LogItem.objects.filter(pk=item.pk).update(scheduled_time=self.now - timedelta(minutes=15))      # missed
        self.assertEqual(self.due(self.rock), {track.pk})

    def hours(self, count, track, start, every=timedelta(hours=1), **values):
        for n in range(count):
            self.scheduled(track, when=start + n * every, hour=n % 24, **values)

    def test_the_share_looks_back_seven_days_from_the_hour_and_never_ahead(self):
        new = self.fresh(days=10)
        self.hours(10, self.old[0], self.now - 2 * DAY, played=True)
        self.assertEqual(self.boosted(self.rock, max_share=20), {new.pk})
        log = PlaylistLog.objects.create(date=(self.now + 5 * DAY).date(), hour=1, status="approved")
        for n in range(30):                                                             # a later hour, already approved
            LogItem.objects.create(playlist_log=log, position=n, scheduled_time=self.now + 5 * DAY, track=new, category=self.rock)
        self.assertEqual(self.boosted(self.rock, max_share=20), {new.pk})
        LogItem.objects.filter(playlist_log=log).update(scheduled_time=self.now - 8 * DAY, played_at=self.now - 8 * DAY)     # too long ago
        self.assertEqual(self.boosted(self.rock, max_share=20), {new.pk})
        LogItem.objects.filter(playlist_log=log).update(scheduled_time=self.now - DAY, played_at=self.now - DAY)
        self.assertEqual(self.boosted(self.rock, max_share=20), set())

    def test_the_share_limits_the_preference_and_never_the_ordinary_draw(self):
        small = Category.objects.create(code="RPSMALL", name="RP Small", kind=self.music)
        new = [self.fresh(small) for _ in range(20)]
        for mode in ("weighted", "targeted"):
            self.policy(promotion=mode, max_share=1)
            ctx = self.plan(*[small] * 20)
            self.assertEqual(ctx.diagnostics.promoted_picks, 0)
            self.assertEqual(ctx.diagnostics.pool_exhausted_picks, 0)
            self.assertLessEqual({p["track"].pk for p in ctx.picks}, {t.pk for t in [*new, *self.old]})
            self.assertGreaterEqual(ctx.accumulated_seconds, 3570)

    def test_several_hours_built_ahead_do_not_repeat_a_first_play(self):
        track = self.fresh()
        self.policy(promotion="targeted", max_share=100)
        rotation = Rotation.objects.create(name="RP ahead")
        for position in range(20):
            RotationSlot.objects.create(rotation=rotation, position=position, category=self.rock)
        never = self.policy(promotion="targeted", max_share=100, never_played_factor=0.01, new_music_factor=0.01)
        self.assertEqual(set(never.due(self.rock)), {track.pk})
        for hour in range(4):
            log, error = log_builder._build_from_rotation(self.hour.date(), hour, rotation)
            self.assertIsNone(error)
            PlaylistLog.objects.filter(pk=log.pk).update(status="approved")
        self.assertEqual(LogItem.objects.filter(track=track).count(), 1)
        first = LogItem.objects.get(track=track).playlist_log
        rebuilt, _ = log_builder._build_from_rotation(first.date, first.hour, rotation)  # its own log does not count
        self.assertEqual(rebuilt.items.filter(track=track).count(), 1)


class DebutTests(Promoted):
    """The first play and the number of plays are two targets: a log that is full of late plays meets only the second."""
    def after(self, days):
        """The Tracks that a slot so many days from now is owed to."""
        return set(rotation_policy.load().due(self.rock, self.now + days * DAY))

    def test_enough_late_plays_are_not_a_timely_first_play(self):
        track = self.fresh(days=6)
        for days in (2, 5, 9):                                                          # day 8, 11 and 15 of the window
            self.scheduled(track, when=self.now + days * DAY)
        self.policy(promotion="targeted", max_share=100, target_spins=3)
        self.assertEqual(self.after(0.5), {track.pk})
        early = self.scheduled(track, when=self.now + DAY / 2)                          # now one is in time
        self.assertEqual((self.after(0.6), self.after(2)), (set(), set()))
        early.delete()
        self.assertEqual(self.after(1.5), set())                                        # too late for it, and the three are planned
        self.airs(track, self.now - DAY)
        self.assertEqual(self.after(0.5), set())

    def test_a_single_play_that_comes_too_late(self):
        track = self.fresh(days=6)
        self.scheduled(track, when=self.now + 3 * DAY)
        self.rule(self.rock, target_spins=1)
        self.policy(promotion="targeted", max_share=100)
        self.assertEqual(self.after(0.5), {track.pk})
        self.assertEqual(self.after(1.5), set())
        self.scheduled(track, when=self.now + DAY / 2)
        self.assertEqual(self.after(0.6), set())

    def test_the_builds_before_the_deadline_add_one_play_and_those_after_it_none(self):
        track = self.fresh(days=5)
        for days in (4, 8, 12):
            self.scheduled(track, when=self.now + days * DAY)
        self.policy(promotion="targeted", max_share=100, target_spins=3, never_played_factor=0.01, new_music_factor=0.01)
        rotation = Rotation.objects.create(name="RP debut")
        for position in range(20):
            RotationSlot.objects.create(rotation=rotation, position=position, category=self.rock)
        for day, hour in ((1, 9), (1, 10), (3, 9), (3, 10)):                            # day 6 of the window, and day 8
            log, error = log_builder._build_from_rotation(self.hour.date() + (day - 1) * DAY, hour, rotation)
            self.assertIsNone(error)
            PlaylistLog.objects.filter(pk=log.pk).update(status="approved")
        planned = LogItem.objects.filter(track=track).exclude(scheduled_time__in=[self.now + days * DAY for days in (4, 8, 12)])
        self.assertEqual([item.playlist_log.hour for item in planned], [9])


class ShareHistoryTests(Promoted):
    """What counts as a slot that new music had."""
    ordinary = 3

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("rp-share")
        self.policy(promotion="weighted", max_share=20)

    def taken(self, category=None):
        """``[slots, slots with new music]``."""
        return rotation_policy.load().promotion.slots.get((category or self.rock).pk)

    def plays(self, track, *days):
        """Aired so many days ago, each in its own hour."""
        for n, ago in enumerate(days):
            self.scheduled(track, when=self.now - timedelta(days=ago), played=True, hour=n)

    def test_plays_before_an_enrollment_are_not_new_music(self):
        track = self.old[0]
        self.plays(track, 1, 2, 3, 4, 5, 6)
        self.plays(self.old[1], 0.5)
        new_music.enroll([track.pk], user=self.user)
        self.assertEqual(self.taken(), [7, 0])
        self.assertEqual(self.boosted(self.rock, max_share=20), {track.pk})             # and so it can be preferred

    def test_the_window_has_a_beginning_and_an_end(self):
        began, rule = self.now, rotation_policy.Rule()
        instant, over = timedelta(microseconds=1), began + 30 * DAY
        open_ended = rotation_policy.Entitlement(began)
        self.assertEqual([open_ended.is_new(at, rule) for at in (began - DAY, began - instant, began, over - instant, over)],
                         [False, False, True, True, False])
        ended = rotation_policy.Entitlement(began, began + 2 * DAY)
        self.assertEqual([ended.is_new(at, rule) for at in (began, began + 2 * DAY - instant, began + 2 * DAY)], [True, True, False])

    def test_plays_during_the_window_count_and_others_do_not(self):
        began = self.fresh(days=3)
        self.plays(began, 5, 4, 2, 1)
        self.assertEqual(self.taken(), [4, 2])
        NewMusicTrack.objects.filter(track=began).update(ended_at=self.now - 1.5 * DAY)
        self.assertEqual(self.taken(), [4, 1])
        NewMusicTrack.objects.filter(track=began).update(ended_at=None, started_at=self.now - 31.5 * DAY)      # over since 1.5 days
        self.assertEqual(self.taken(), [4, 3])

    def test_enrolling_again_begins_again(self):
        track = self.fresh(days=6)
        self.plays(track, 5, 4)
        self.assertEqual(self.taken(), [2, 2])
        new_music.end([track.pk], user=self.user)
        self.assertEqual(self.taken(), [2, 2])                                          # it was new when they aired
        new_music.enroll([track.pk], user=self.user)
        self.assertEqual(self.taken(), [2, 0])

    def test_the_time_it_aired_decides_and_not_the_time_it_was_planned_for(self):
        track = self.fresh(days=1)
        began = NewMusicTrack.objects.get(track=track).started_at
        item = self.scheduled(track, when=began - timedelta(minutes=5), played=True)
        self.assertEqual(self.taken(), [1, 0])
        LogItem.objects.filter(pk=item.pk).update(played_at=began + timedelta(minutes=2))                       # the hour ran late
        self.assertEqual(self.taken(), [1, 1])
        LogItem.objects.filter(pk=item.pk).update(scheduled_time=began + timedelta(minutes=2), played_at=began - timedelta(minutes=1))
        self.assertEqual(self.taken(), [1, 0])


class ReservationTests(Promoted):
    """An approved item reserves a play only if the engine would load it."""
    ordinary = 3

    def setUp(self):
        super().setUp()
        self.held = self.fresh()
        self.copy = self.track(title=self.held.title, artist=self.held.artist)
        new_music.sweep()
        self.item = self.scheduled(self.held, when=self.now + timedelta(hours=2))

    def hold(self, track):
        return MediaReview.objects.create(track=track, current=True, decision=MediaReview.Decision.HELD, created_at=self.now,
                                          ready_before=True, ready_after=False)

    def test_a_play_of_a_held_track_is_not_reserved_for_its_copy(self):
        self.assertEqual(self.due(self.rock), set())
        review = self.hold(self.held)
        self.assertEqual(self.due(self.rock), {self.copy.pk})
        row = {r["id"]: r for r in new_music_report.page(new_music_report.clean({}), 1)["items"]}[self.copy.pk]
        self.assertEqual((row["upcoming"], row["in_time"]), (0, 0))
        self.assertTrue(LogItem.objects.filter(pk=self.item.pk, track=self.held).exists())                      # the log stays as it is
        MediaReview.objects.filter(pk=review.pk).update(current=False)
        self.assertEqual(self.due(self.rock), set())                                    # released: it can air again

    def test_a_held_item_takes_no_part_of_the_share(self):
        at = self.now + DAY
        self.policy(promotion="weighted")
        self.assertEqual(rotation_policy.load(at=at).promotion.slots[self.rock.pk], [1, 1])
        self.hold(self.held)
        self.assertEqual(rotation_policy.load(at=at).promotion.slots.get(self.rock.pk, [0, 0]), [0, 0])
        LogItem.objects.filter(pk=self.item.pk).update(scheduled_time=self.now - DAY, played_at=self.now - DAY / 4)
        NewMusicTrack.objects.update(started_at=self.now - 2 * DAY)
        self.assertEqual(rotation_policy.load(at=at).promotion.slots[self.rock.pk], [1, 1])                     # it aired before the hold

    def test_an_item_that_a_deck_has_loaded_before_the_hold_still_airs(self):
        LogItem.objects.filter(pk=self.item.pk).update(playback_claimed_at=self.now, scheduled_time=self.now)
        self.hold(self.held)
        self.assertEqual(self.due(self.rock), set())

    def test_ready_to_air_switched_off_does_not_stop_an_approved_item(self):
        Track.objects.filter(pk=self.held.pk).update(ready2air=False)
        self.assertEqual(self.due(self.rock), set())

    def test_what_the_schedule_took_back_is_not_reserved(self):
        PlaylistLog.objects.filter(pk=self.item.playlist_log_id).update(status="draft")
        self.assertTrue(self.due(self.rock))
        PlaylistLog.objects.filter(pk=self.item.playlist_log_id).update(status="approved")
        self.assertFalse(self.due(self.rock))
        LogItem.objects.filter(pk=self.item.pk).update(track=self.old[0])               # swapped
        self.assertTrue(self.due(self.rock))
        LogItem.objects.filter(pk=self.item.pk).update(track=self.held)
        self.item.delete()                                                              # taken out of the log
        self.assertTrue(self.due(self.rock))


class LandingTests(Promoted):
    def test_a_pair_cannot_take_more_than_the_share(self):
        new = [self.fresh() for _ in range(6)]
        for hour in range(3):
            self.scheduled(self.old[0], when=self.now - DAY, played=True, hour=hour)
        for mode in ("weighted", "targeted"):
            policy = self.policy(promotion=mode, max_share=25)                          # one in the next four slots
            self.assertTrue(policy.boosted(self.rock))
            with self.preferences() as seen:
                picks, _ = log_builder.fill_remaining_hour([], 3200, self.hour, active_holiday_codes=[], daily_shares={},
                                                           policy=policy, target_duration_seconds=3600)
                log_builder.fill_remaining_hour([], 3200 - 300, self.hour, active_holiday_codes=[], daily_shares={}, policy=policy)
            self.assertTrue(picks)
            self.assertEqual([ids for kind, ids in seen if kind == "fit" and ids & {t.pk for t in new}], [], mode)

    def test_the_end_of_the_hour_is_chosen_by_length_alone(self):
        for n, track in enumerate(self.old):
            Track.objects.filter(pk=track.pk).update(duration_seconds=150 + 4.5 * n)
        for _ in range(10):
            self.fresh(duration_seconds=241)
        for mode in ("disabled", "weighted", "targeted"):
            self.policy(promotion=mode, max_share=100)
            with self.preferences() as seen:
                ctx = self.plan(*[self.rock] * 25)
            self.assertFalse([ids for kind, ids in seen if kind == "fit" and ids], mode)
            self.assertLessEqual(abs(3600 - ctx.accumulated_seconds), log_builder.DURATION_FIT_MARGIN, mode)


class SeparationTests(Promoted):
    ordinary = 0

    def small(self, *, new=1, old=2, **values):
        new = [self.fresh(last_played_at=self.now - DAY, **values) for _ in range(new)]
        return new, [self.track(last_played_at=self.now - DAY, **values) for _ in range(old)]

    def pick(self, mode, *, artist=0, title=0, recent=(), hard=(), remaining=3000):
        policy = self.policy(promotion=mode, max_share=100)
        for track in recent:
            self.scheduled(track, when=self.hour - timedelta(hours=1), played=True, hour=self.hour.hour)
        ids, keys = log_builder.get_recent_exclusions(self.hour, artist, title, list(hard), set())
        with self.preferences() as seen:
            track = log_builder.pick_track(self.rock, ids, keys, artist, title, self.hour, remaining_seconds=remaining,
                                           hard_exclude_track_ids={t.pk for t in hard}, policy=policy)
        return track, [ids for _, ids in seen]

    def test_a_fully_eligible_new_track_is_preferred(self):
        for mode in ("weighted", "targeted", "hybrid"):
            (new,), _ = self.small()
            track, seen = self.pick(mode)
            self.assertIsNotNone(track)
            self.assertIn(new.pk, seen[0])

    def test_nothing_is_preferred_once_separation_was_loosened(self):
        for rule in ("artist", "title"):
            for mode in ("weighted", "targeted", "hybrid"):
                with self.subTest(rule=rule, mode=mode):
                    Track.objects.all().delete()
                    LogItem.objects.all().delete()
                    new, old = self.small()
                    track, seen = self.pick(mode, **{rule: 2}, recent=[*new, *old])
                    self.assertIsNotNone(track)                                         # the slot is filled as before
                    self.assertGreater(len(seen), 1)
                    self.assertEqual([ids for ids in seen[1:] if ids], [])

    def test_a_repeat_within_the_hour_is_not_preferred(self):
        for mode in ("weighted", "targeted", "hybrid"):
            (new,), old = self.small()
            track, seen = self.pick(mode, hard=Track.objects.filter(category=self.rock))
            self.assertIsNotNone(track)
            self.assertEqual([ids for ids in seen[1:] if ids], [])
            Track.objects.all().delete()

    def test_a_category_of_one_or_two_tracks_still_fills_every_slot(self):
        for mode in ("disabled", "weighted", "targeted", "hybrid"):
            Track.objects.all().delete()
            self.small(new=1, old=1)
            self.policy(promotion=mode, max_share=100)
            self.assertEqual(self.plan(*[self.rock] * 18).diagnostics.pool_exhausted_picks, 0, mode)

    def test_targeted_exposure_waits_for_separation(self):
        (new,), _ = self.small(old=20)
        RecencyConfig.objects.update(artist_separation=6)
        other = self.track(self.jazz, artist=new.artist)
        self.scheduled(other, when=self.hour - timedelta(hours=1), played=True, hour=self.hour.hour - 1 if self.hour.hour else 23)
        self.policy(promotion="targeted", max_share=100)
        ctx = self.plan()
        self.assertEqual(ctx.diagnostics.promoted_picks, 0)
        self.assertNotIn(new.pk, [p["track"].pk for p in ctx.picks[:15]])


class OneEntitlementTests(Promoted):
    ordinary = 0

    def setUp(self):
        super().setUp()
        self.user = User.objects.create(username="rp")
        self.artist = Artist.objects.create(name="RP Band")

    def copy(self, title="Song", **values):
        track = self.track(title=title, artist=self.artist, **values)
        new_music.sweep()
        return track

    def since(self, days):
        NewMusicTrack.objects.update(started_at=self.now - timedelta(days=days))

    def test_copies_approved_together_have_one_promotion_between_them(self):
        one, two = self.track(title="Song", artist=self.artist), self.track(title=" SONG", artist=self.artist)
        new_music.sweep()
        for find in (self.boosted, self.due):
            self.assertEqual(find(self.rock), {one.pk})
        self.airs(two)                                                                  # a play of either is a play of both
        self.assertEqual(self.due(self.rock), set())
        Track.objects.filter(pk=one.pk).update(ready2air=False)                         # the other one takes over what is left
        self.assertEqual(self.boosted(self.rock), {two.pk})

    def test_a_copy_that_comes_later_shares_what_is_left(self):
        one = self.copy()
        self.since(20)
        self.airs(one, self.now - 2 * DAY)
        two = self.copy()
        self.assertEqual(NewMusicTrack.objects.get(track=two).started_at, self.now - 20 * DAY)
        self.assertEqual(len(self.boosted(self.rock)), 1)
        self.assertEqual(self.due(self.rock, target_spins=2), {one.pk})
        self.airs(two, self.now - DAY)
        self.assertEqual(self.due(self.rock, target_spins=2), set())

    def test_deleted_and_imported_again_also_under_the_name_it_had_last(self):
        for rename in (None, "Song (Remastered)"):
            with self.subTest(rename=rename):
                Track.objects.all().delete()
                NewMusicTrack.objects.all().delete()
                PlayEvent.objects.all().delete()
                track = self.copy()
                self.since(20)
                for days in (3, 4, 5):
                    self.airs(track, self.now - timedelta(days=days))
                if rename:
                    Track.objects.filter(pk=track.pk).update(title=rename)
                Track.objects.get(pk=track.pk).delete()
                again = self.copy(title=rename or "Song")
                self.assertEqual(NewMusicTrack.objects.get(track=again).origin, "continued")
                self.assertEqual(self.due(self.rock), set())                            # it had its three plays
                self.assertEqual(self.due(self.rock, target_spins=9), {again.pk})

    def test_a_copy_of_a_renamed_track_is_recognized_by_its_present_name(self):
        track = self.copy()
        Track.objects.filter(pk=track.pk).update(title="Renamed")
        self.copy(title="Renamed")
        self.assertEqual(len(self.boosted(self.rock)), 1)

    def split(self, original, keep, play=2):
        """What track_split does with the Tracks of its parts."""
        self.since(20)
        for n in range(play):
            self.airs(original, self.now - timedelta(days=n + 1))
        parts = [original if keep == "a" else self.track(title="Part A", artist=self.artist), self.track(title="Part B", artist=self.artist)]
        new_music.follow(original.pk, [part.pk for part in parts])
        if keep != "a":
            Track.objects.filter(pk=original.pk).update(ready2air=False)
        new_music.sweep()
        return parts

    def test_a_split_has_one_promotion_and_keeps_its_plays(self):
        for keep in ("a", "new"):
            with self.subTest(keep=keep):
                Track.objects.all().delete()
                NewMusicTrack.objects.all().delete()
                PlayEvent.objects.all().delete()
                original = self.copy()
                first, second = self.split(original, keep)
                self.assertEqual(self.boosted(self.rock), {first.pk})
                self.assertEqual(self.due(self.rock, target_spins=2), set())            # two plays before the split
                if keep == "new":
                    Track.objects.get(pk=original.pk).delete()
                    self.assertEqual(self.due(self.rock, target_spins=2), set())
                self.airs(second)
                self.assertEqual(self.due(self.rock, target_spins=3), set())

    def test_a_conversion_to_a_new_track_keeps_its_plays(self):
        original = self.copy()
        self.since(20)
        self.airs(original, self.now - DAY)
        converted = self.track(title="Found Title", artist=self.artist)
        new_music.follow(original.pk, [converted.pk])
        Track.objects.filter(pk=original.pk).update(ready2air=False)
        self.assertEqual(self.boosted(self.rock), {converted.pk})
        self.assertEqual(self.due(self.rock, target_spins=1), set())
        Track.objects.get(pk=original.pk).delete()
        self.assertEqual(self.due(self.rock, target_spins=1), set())

    def test_the_parts_of_an_approved_original_without_a_record_are_not_lost(self):
        original, part = self.track(title="Unswept", artist=self.artist), self.track(title="Part", artist=self.artist)
        new_music.follow(original.pk, [original.pk, part.pk])
        new_music.sweep()
        self.assertEqual(self.boosted(self.rock), {original.pk})

    def test_an_ended_promotion_stays_ended_for_every_copy(self):
        one, two = self.copy(), self.copy()
        new_music.end([two.pk], user=self.user)
        self.assertEqual(self.boosted(self.rock), set())
        Track.objects.get(pk=one.pk).delete()
        self.copy()
        self.assertEqual(self.boosted(self.rock), set())

    def test_an_operator_can_enroll_again_and_gets_one_promotion_for_a_recording(self):
        one, two = self.copy(), self.copy()
        self.airs(one)
        new_music.end([one.pk], user=self.user)
        new_music.enroll([two.pk], user=self.user)
        self.assertEqual((self.boosted(self.rock), self.due(self.rock)), ({two.pk}, {two.pk}))
        new_music.enroll([one.pk, two.pk], user=self.user)
        self.assertEqual(len(self.boosted(self.rock)), 1)

    def test_enrolling_one_part_leaves_the_credit_of_the_other(self):
        original = self.copy()
        first, second = self.split(original, "a")
        new_music.enroll([first.pk], user=self.user)
        self.assertEqual(self.due(self.rock, target_spins=2), {first.pk})               # a new start for this one only
        self.assertEqual(self.boosted(self.rock), {first.pk, second.pk})

    def test_changes_to_a_track_do_not_start_it_again(self):
        track = self.copy()
        self.since(31)
        for values in ({"ready2air": False}, {"ready2air": True, "title": "Other"}, {"filepath": "/srv/isadoraair/music/rp-new.flac"}):
            with self.captureOnCommitCallbacks(execute=True):
                Track.objects.filter(pk=track.pk).update(**values)
        new_music.sweep()
        self.assertEqual(self.boosted(self.rock), set())


class ReportedAsDecidedTests(Promoted):
    """The report, its CSV and the diagnostics say what the scheduler does."""
    ordinary = 0

    def row(self, track, **filters):
        return {row["id"]: row for row in new_music_report.page(new_music_report.clean(filters), 1)["items"]}.get(track.pk)

    def assert_agrees(self, *tracks):
        policy = rotation_policy.load()
        for track in tracks:
            row = self.row(track)
            for category in (self.rock, self.jazz):
                self.assertEqual(category.name in row["preferred_in"], track.pk in policy.boosted(category), (track.title, category.name, row))
            self.assertEqual(row["factors"]["new_music"], 6 if row["preferred_in"] else 1)

    def test_every_reason_for_no_preference(self):
        plain, both, off, held, done = (self.fresh(days=3, also=also) for also in ((), (self.jazz,), (), (), ()))
        copy = self.track(title=plain.title, artist=plain.artist)
        new_music.sweep()
        Track.objects.filter(pk=off.pk).update(ready2air=False)
        MediaReview.objects.create(track=held, current=True, decision=MediaReview.Decision.HELD, created_at=self.now,
                                   ready_before=True, ready_after=True)
        for n in range(3):
            self.airs(done, self.now - DAY * n / 2)
        everyone = (plain, both, off, held, done, copy)
        for mode in ("disabled", "weighted", "hybrid", "targeted"):
            self.policy(promotion=mode, max_share=100)
            self.assert_agrees(*everyone)
        self.assertEqual(self.row(both)["preferred_in"], ["RP Rock", "RP Jazz"])
        self.assertEqual((self.row(done)["preferred_in"], self.row(done)["state"]), ([], "achieved"))
        self.assertIn("A copy or another part of it is promoted in its place; their plays count together", self.row(copy)["limits"])
        self.rule(self.jazz, excluded=True)
        self.assert_agrees(*everyone)
        self.assertEqual(self.row(both)["preferred_in"], ["RP Rock"])
        for n in range(4):
            self.scheduled(plain, when=self.now - DAY, played=True, hour=n)
        self.policy(promotion="weighted", max_share=20)
        self.assert_agrees(*everyone)
        self.assertEqual(self.row(both)["preferred_in"], [])
        self.assertIn("New music has its share of RP Rock for now (4 of 4 slots in 7 days)", self.row(both)["limits"])
        LogItem.objects.all().delete()
        self.assert_agrees(*everyone)
        self.assertIn("Too few slots of RP Rock for the share of new music to make one (0 in 7 days)", self.row(both)["limits"])

    def test_plays_upcoming_and_deadlines_are_kept_apart(self):
        track = self.fresh(days=5)
        self.airs(track, self.now - DAY)
        self.scheduled(track, when=self.now + DAY)
        self.scheduled(track, when=self.now + 40 * DAY)
        row = self.row(track)
        self.assertEqual((row["spins"], row["upcoming"], row["in_time"], row["target"]), (1, 2, 1, 3))
        self.assertEqual(row["debut_due"], (self.now + 2 * DAY).isoformat())
        self.assertEqual(row["target_due"], (self.now + 25 * DAY).isoformat())
        header, line = list(csv.reader(io.StringIO("".join(list(new_music_report.export(new_music_report.clean({})))[1:]))))
        found = dict(zip(header, line))
        self.assertEqual([found[name] for name in ("Plays in the target period", "Upcoming", "Upcoming within the target period", "Target")],
                         ["1", "2", "1", "3"])
        counted = self.policy(promotion="targeted").promotion.tracks[track.pk]
        self.assertEqual((counted.spins, counted.credited(rotation_policy.Rule())), (1, 2))

    def test_the_diagnostics_tell_a_preference_from_being_new(self):
        new = [self.fresh() for _ in range(30)]
        for mode, share, field in (("targeted", 100, "promoted_picks"), ("weighted", 100, "preferred_picks"), ("weighted", 1, "ordinary_new_picks")):
            self.policy(promotion=mode, max_share=share)
            ctx = self.plan()
            self.assertGreater(ctx.diagnostics.as_detail()[field], 0, (mode, share))
            told = [log_builder._selection_for_api(ctx.policy, pick) for pick in ctx.picks]
            self.assertTrue(all(pick["new_music"] for pick in told))
            self.assertEqual(told[0]["preference"], "" if share == 1 else mode)
            self.assertEqual(told[-1]["preference"], "")                                # the end of the hour
        self.assertTrue(new)


class SafeFactorsTests(Promoted):
    ordinary = 3

    def test_a_wrong_value_in_the_database_counts_as_its_default(self):
        for value in (0, -3, float("nan"), float("inf"), float("-inf")):
            RotationPolicy.objects.update(**{f"weight_{n}": value for n in range(6)}, never_played_factor=value, dormant_factor=value,
                                          new_music_factor=value)
            self.assertEqual(rotation_policy.load(), rotation_policy.DEFAULT)
            self.assertIsNotNone(log_builder.pick_track(self.rock, set(), set(), 0, 0, self.hour))

    def test_spoken_and_imaging_tracks_have_the_same_scale_and_no_promotion(self):
        for weight in (2, 5):
            self.fresh(self.news, rotation_weight=weight, last_played_at=self.now - DAY)
        policy = self.policy(promotion="weighted", max_share=100)
        self.assertEqual(policy.boosted(self.news), frozenset())
        wins = sum(log_builder.pick_track(self.news, set(), set(), 0, 0, self.hour, policy=policy).rotation_weight == 5 for _ in range(300))
        self.assertTrue(225 < wins < 285, wins)                                         # 6 of 7


class ConcurrentApprovalTests(TransactionTestCase):
    def test_a_log_build_does_not_wait_without_end_for_the_lock(self):
        RotationPolicy.objects.update_or_create(pk=1, defaults={"baseline_at": timezone.now() - DAY})
        track = Track.objects.create(filepath="/srv/isadoraair/music/wait.flac", filename="wait.flac", title="Wait", duration_seconds=200,
                                     artist=Artist.objects.create(name="RP Wait"), ready2air=False)
        Track.objects.filter(pk=track.pk).update(ready2air=True)
        NewMusicTrack.objects.all().delete()
        held, done = threading.Event(), threading.Event()

        def hold():
            try:
                with transaction.atomic():
                    new_music._lock()
                    held.set()
                    done.wait(timeout=30)
            finally:
                connection.close()
        thread = threading.Thread(target=hold)
        thread.start()
        try:
            self.assertTrue(held.wait(timeout=10))
            with patch.object(new_music, "PATIENCE", 1), self.assertLogs("library.services.new_music", "ERROR"):
                self.assertEqual(new_music.sweep_quietly(), 0)
        finally:
            done.set()
            thread.join()
        self.assertEqual(new_music.sweep(), 1)

    def test_two_copies_approved_at_the_same_moment_have_one_promotion(self):
        RotationPolicy.objects.update_or_create(pk=1, defaults={"baseline_at": timezone.now() - DAY, "promotion": "weighted", "max_share": 100})
        music = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})[0]
        rock = Category.objects.create(code="RPCON", name="RP Con", kind=music)
        artist = Artist.objects.create(name="RP Con")
        tracks = [Track.objects.create(filepath=f"/srv/isadoraair/music/con{n}.flac", filename=f"con{n}.flac", title="Same", artist=artist,
                                       category=rock, duration_seconds=200) for n in range(4)]
        ready, real, errors = threading.Barrier(4, timeout=10), new_music._records, []

        def slowly(*args, **kw):                                                        # both look before either has written
            found = real(*args, **kw)
            with contextlib.suppress(threading.BrokenBarrierError):
                ready.wait(timeout=1)
            return found

        def approve(pk):
            try:
                with transaction.atomic():
                    Track.objects.filter(pk=pk).update(ready2air=True)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connection.close()
        with patch.object(new_music, "_records", slowly):
            threads = [threading.Thread(target=approve, args=(t.pk,)) for t in tracks]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        new_music.sweep()
        self.assertEqual(errors, [])
        self.assertEqual(NewMusicTrack.objects.count(), 4)
        self.assertEqual(len(rotation_policy.load().boosted(rock)), 1)
