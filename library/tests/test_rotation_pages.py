"""Roadmap 2.8-A: the Library's weights, the two reports, and the Admin page."""
import json
from datetime import date, datetime, time, timedelta

from django.contrib.auth.models import Permission, User
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from library.models import (Category, MediaReview, NewMusicTrack, RotationPolicy, RotationPolicyCategory, Rotation, RotationSlot,
                            Track)
from library.services import category_health, log_builder, new_music, new_music_report, rotation_policy
from library.tests.test_rotation_policy import NOW, Station
from monitoring.models import SystemEvent


@override_settings(SECURE_SSL_REDIRECT=False)
class Pages(Station):
    def setUp(self):
        self.admin = User.objects.create_superuser("rpadmin", password="x")
        self.client.force_login(self.admin)

    def get(self, url, **params):
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response.json()

    def post(self, url, client=None, **body):
        return (client or self.client).post(url, json.dumps(body), content_type="application/json")


class LibraryWeightTests(Pages):
    def setUp(self):
        super().setUp()
        self.tracks = {w: [self.track(rotation_weight=w, title=f"W{w} {i}", ready=i % 2 == 0) for i in range(4)] for w in range(6)}

    def listed(self, **params):
        return [item["id"] for item in self.get("/api/tracks/", category=self.rock.pk, **params)["items"]]

    def ids(self, *weights):
        return {t.pk for w in weights for t in self.tracks[w]}

    def test_one_or_several_weights_and_zero(self):
        self.assertEqual(set(self.listed(weight="0")), self.ids(0))
        self.assertEqual(set(self.listed(weight="0,5")), self.ids(0, 5))
        self.assertEqual(len(self.listed()), 24)
        self.assertEqual(self.get("/api/tracks/", weight="0")["items"][0]["rotation_weight"], 0)

    def test_it_combines_with_the_other_filters(self):
        self.assertEqual(set(self.listed(weight="3,4", ready2air="true", q="W4")), {t.pk for t in self.tracks[4] if t.ready2air})

    def test_sorting_covers_every_page_and_shows_each_track_once(self):
        for direction in ("asc", "desc"):
            pages = [self.listed(sort="weight", dir=direction, per_page=5, page=n) for n in range(1, 6)]
            flat = [pk for page in pages for pk in page]
            weights = [Track.objects.get(pk=pk).rotation_weight for pk in flat]
            self.assertEqual(weights, sorted(weights, reverse=direction == "desc"))
            self.assertEqual(len(set(flat)), 24)

    def test_a_wrong_weight_is_refused(self):
        for value in ("6", "-1", "a", "1,,2", "²"):
            for url in ("/api/tracks/", "/api/tracks/export/"):
                self.assertEqual(self.client.get(url, {"weight": value}).status_code, 400, value)

    def test_the_export_has_the_same_tracks(self):
        response = self.client.get("/api/tracks/export/", {"weight": "5", "category": self.rock.pk})
        self.assertEqual(b"".join(response.streaming_content).count(b"W5"), 4)

    def test_bulk_edit_of_every_track_of_the_filter_changes_the_weight_only(self):
        item = self.scheduled(self.tracks[0][0])
        before = {row["id"]: row for row in Track.objects.values()}
        selection = {"mode": "filter", "filter": {"category": str(self.rock.pk), "weight": "0,1"}, "exclude_ids": [self.tracks[1][0].pk]}
        changes = {"rotation_weight": {"op": "set", "value": 4}}
        preview = self.post("/api/tracks/bulk/preview/", selection=selection, changes=changes)
        self.assertEqual((preview.status_code, preview.json()["tracks_changing"]), (200, 7))
        self.assertIn("weight 0 or 1", preview.json()["selection"]["description"])
        done = self.post("/api/tracks/bulk/apply/", selection=selection, changes=changes, token=preview.json()["token"])
        self.assertEqual(done.json()["updated"], 7, done.content)
        changed = {name for row in Track.objects.values() for name in row if row[name] != before[row["id"]][name]}
        self.assertLessEqual(changed, {"rotation_weight", "updated_at"})
        item.refresh_from_db()
        self.assertEqual(item.track_id, self.tracks[0][0].pk)
        for value in (6, -1, "x"):
            self.assertEqual(self.post("/api/tracks/bulk/preview/", selection=selection,
                                       changes={"rotation_weight": {"op": "set", "value": value}}).status_code, 400)

    def test_a_bad_weight_in_a_selection_never_means_every_track(self):
        answer = self.post("/api/tracks/bulk/preview/", selection={"mode": "filter", "filter": {"weight": "9"}},
                           changes={"rotation_weight": {"op": "set", "value": 4}})
        self.assertEqual(answer.status_code, 400)

    def added(self):
        """The Tracks with weight 0 to 5, each on its own day in station time, the first a minute after midnight, the last before it."""
        days, zone = {}, timezone.get_current_timezone()
        for w, tracks in self.tracks.items():
            days[w] = date(2026, 10, 30) + timedelta(days=w)                            # the clocks go back on November 1
            for track, clock in zip(tracks, (time(0, 1), time(23, 59), time(12), time(1, 30))):
                Track.objects.filter(pk=track.pk).update(created_at=datetime.combine(days[w], clock, zone))
        return days

    def test_the_days_on_which_tracks_were_added_are_whole_days_and_inclusive(self):
        days = self.added()
        for first, last, weights in ((1, 3, (1, 2, 3)), (2, 2, (2,)), (4, None, (4, 5)), (None, 1, (0, 1))):
            params = {name: str(days[w]) for name, w in (("added_from", first), ("added_to", last)) if w is not None}
            self.assertEqual(set(self.listed(**params)), self.ids(*weights), params)
        item = self.get("/api/tracks/", added_from=str(days[5]), sort="added", dir="asc")["items"][0]
        self.assertEqual(item["added"], str(days[5]))
        both = self.listed(added_from=str(days[2]), added_to=str(days[4]), weight="3,5", ready2air="true")
        self.assertEqual(set(both), {t.pk for t in self.tracks[3] if t.ready2air})

    def test_sorting_by_the_day_added_covers_every_page_once(self):
        self.added()
        Track.objects.filter(pk__in=self.ids(2, 3)).update(created_at=NOW)              # one import can give many the same moment
        for direction in ("asc", "desc"):
            flat = [pk for n in range(1, 6) for pk in self.listed(sort="added", dir=direction, per_page=5, page=n)]
            moments = [Track.objects.get(pk=pk).created_at for pk in flat]
            self.assertEqual(moments, sorted(moments, reverse=direction == "desc"))
            self.assertEqual(len(set(flat)), 24)

    def test_a_wrong_day_is_refused_everywhere_and_never_means_every_track(self):
        for first, last in (("x", ""), ("2026-02-30", ""), ("", "20261101"), ("0002-01-01", ""), ("2026-11-02", "2026-11-01")):
            days = {"added_from": first, "added_to": last}
            for url in ("/api/tracks/", "/api/tracks/export/"):
                self.assertEqual(self.client.get(url, days).status_code, 400, days)
            self.assertEqual(self.post("/api/tracks/autofill-related-artists/", **days).status_code, 400, days)
            self.assertEqual(self.post("/api/tracks/bulk/preview/", selection={"mode": "filter", "filter": days},
                                       changes={"rotation_weight": {"op": "set", "value": 4}}).status_code, 400, days)

    def test_export_and_bulk_edit_take_the_tracks_of_those_days(self):
        days = self.added()
        chosen = {"added_from": str(days[5]), "added_to": str(days[5])}
        text = b"".join(self.client.get("/api/tracks/export/", {**chosen, "sort": "added", "dir": "desc"}).streaming_content).decode()
        self.assertEqual([line.split(",")[1] for line in text.splitlines()[1:]], ["W5 1", "W5 2", "W5 3", "W5 0"])
        selection = {"mode": "filter", "filter": chosen, "exclude_ids": []}
        changes = {"rotation_weight": {"op": "set", "value": 1}}
        preview = self.post("/api/tracks/bulk/preview/", selection=selection, changes=changes).json()
        self.assertIn(f"added from {days[5]} to {days[5]}", preview["selection"]["description"])
        self.assertEqual(self.post("/api/tracks/bulk/apply/", selection=selection, changes=changes, token=preview["token"]).json()["updated"], 4)
        self.assertEqual(set(Track.objects.filter(rotation_weight=1).values_list("pk", flat=True)), self.ids(1, 5))

    def test_an_account_without_the_right_cannot_change_weights_or_newness(self):
        other = Client()
        other.force_login(User.objects.create_user("rpplain", password="x"))
        ids = [self.tracks[0][0].pk]
        self.assertEqual(self.post("/api/tracks/new-music/", other, action="enroll", ids=ids).status_code, 403)
        self.assertEqual(self.post("/api/tracks/bulk/preview/", other, selection={"mode": "ids", "ids": ids},
                                   changes={"rotation_weight": {"op": "set", "value": 1}}).status_code, 403)


class NewMusicReportTests(Pages):
    def rows(self, **params):
        return {item["id"]: item for item in self.get(reverse("library:api-new-music"), **params)["items"]}

    def test_every_state_with_its_reason(self):
        waiting, behind, on, reached, over, off, held, known = (self.track() for _ in range(8))
        for track, days in ((waiting, 2), (behind, 20), (on, 2), (reached, 5), (over, 40), (off, 3), (held, 3)):
            self.new(track, days)
        NewMusicTrack.objects.filter(pk=self.new(known).pk).update(origin="known")
        self.airs(behind, NOW - timedelta(days=19))
        self.airs(on, NOW - timedelta(days=1))
        for day in (1, 2, 3):
            self.airs(reached, NOW - timedelta(days=day))
        self.scheduled(waiting)
        Track.objects.filter(pk=off.pk).update(ready2air=False)
        MediaReview.objects.create(track=held, current=True, decision=MediaReview.Decision.HELD,
                                   created_at=NOW, ready_before=True, ready_after=True)
        rows = self.rows()
        self.assertEqual({pk: row["state"] for pk, row in rows.items()}, {
            waiting.pk: "awaiting_debut", behind.pk: "behind", on.pk: "on_schedule", reached.pk: "achieved", over.pk: "expired",
            off.pk: "ineligible", held.pk: "ineligible"})
        self.assertEqual((rows[waiting.pk]["spins"], rows[waiting.pk]["upcoming"]), (0, 1))
        self.assertEqual(rows[off.pk]["limits"], ["Not Ready to Air"])
        self.assertEqual(rows[held.pk]["limits"], ["On hold in Media Review"])
        self.assertEqual(rows[behind.pk]["first_play"][:10], (NOW - timedelta(days=19)).date().isoformat())
        self.assertEqual(set(self.rows(state="expired")), {over.pk})

    def test_the_factors_are_those_of_the_draw(self):
        track = self.track(rotation_weight=5)
        self.new(track, 1)
        self.assertEqual(self.rows()[track.pk]["factors"]["new_music"], 1)              # off
        self.policy(promotion="targeted", max_share=100)
        found = self.rows()[track.pk]["factors"]
        self.assertEqual((found["weight"], found["novelty"], found["new_music"]), (6, 3, 6))

    def test_filters_sorting_pages_and_export(self):
        for i in range(55):
            self.new(self.track(self.jazz if i % 2 else self.rock, rotation_weight=i % 6), i % 25)
        first = self.get(reverse("library:api-new-music"), sort="-weight")
        second = self.get(reverse("library:api-new-music"), sort="-weight", page=2)
        self.assertEqual((first["pages"], first["total"], len(second["items"])), (2, 55, 5))
        self.assertEqual(len({i["id"] for i in first["items"] + second["items"]}), 55)
        weights = [i["weight"] for i in first["items"] + second["items"]]
        self.assertEqual(weights, sorted(weights, reverse=True))
        self.assertEqual(len(self.rows(category=self.jazz.pk)), 27)
        for name in new_music_report.SORTS:
            self.get(reverse("library:api-new-music"), sort=name)
        track = Track.objects.filter(new_music__isnull=False).first()
        Track.objects.filter(pk=track.pk).update(title="=cmd()")
        text = b"".join(self.client.get(reverse("library:api-new-music-export"))).decode("utf-8-sig")
        self.assertEqual(text.count("\r\n"), 56)
        self.assertIn("'=cmd()", text)
        for params in ({"sort": "x"}, {"state": "x"}, {"range": "9"}, {"category": "x"}):
            self.assertEqual(self.client.get(reverse("library:api-new-music"), params).status_code, 400)

    def test_the_number_of_queries_does_not_grow_with_the_tracks(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        counts = []
        for _ in range(2):
            for _ in range(10):
                self.new(self.track(), 2)
            with CaptureQueriesContext(connection, ) as queries:
                new_music_report.page(new_music_report.clean({}), 1)
            counts.append(len(queries))
        self.assertEqual(*counts)
        self.assertLess(counts[0], 25)

    def test_enroll_and_end_over_the_web(self):
        track = self.track()
        url = reverse("library:api-new-music-change")
        self.assertEqual(self.post(url, action="enroll", ids=[track.pk]).json()["changed"], 1)
        self.assertEqual(self.rows()[track.pk]["origin"], "enrolled")
        self.assertEqual(self.post(url, action="end", ids=[track.pk]).json()["changed"], 1)
        self.assertEqual(self.rows()[track.pk]["state"], "expired")
        for body in ({}, {"action": "x", "ids": [1]}, {"action": "enroll", "ids": []}, {"action": "enroll", "ids": "1"}):
            self.assertEqual(self.post(url, **body).status_code, 400)

    def test_the_pages_are_for_staff(self):
        other = Client()
        other.force_login(User.objects.create_user("rpother", password="x"))
        for name in ("new-music", "api-new-music", "api-new-music-export", "category-health"):
            self.assertEqual(self.client.get(reverse(f"library:{name}")).status_code, 200, name)
            self.assertIn(other.get(reverse(f"library:{name}")).status_code, (302, 403), name)


class CategoryHealthTests(Pages):
    def rows(self, **kw):
        return {row["code"]: row for row in category_health.report(**kw)["rows"]}

    def test_what_a_category_can_do(self):
        heavy = self.track(rotation_weight=5, last_played_at=NOW)
        light = self.track(rotation_weight=2, last_played_at=NOW)
        self.track(ready=False)
        self.track(blocked_slots=list(range(168)))
        for hour, track in enumerate((heavy, heavy, heavy, light)):
            self.scheduled(track, when=NOW - timedelta(days=2), played=True, hour=hour)
        self.scheduled(light, when=NOW - timedelta(days=2), hour=9)                     # scheduled, never aired
        row = self.rows()["RPROCK"]
        self.assertEqual((row["filed"], row["eligible"], row["off"], row["blocked"], row["plays"], row["unique_aired"]),
                         (4, 2, 1, 1, 4, 2))
        weights = {w["weight"]: w for w in row["weights"]}
        self.assertEqual((weights[5]["observed"], weights[2]["observed"]), (75.0, 25.0))
        self.assertAlmostEqual(weights[5]["theoretical"], 85.7, delta=0.2)              # 6 against 1

    def test_an_empty_category_in_a_rotation_is_named(self):
        rotation = Rotation.objects.create(name="RP")
        for position in range(3):
            RotationSlot.objects.create(rotation=rotation, position=position, category=self.news)
        self.assertIn("3 rotation slot(s) name this category, and nothing can play in them: it has no Tracks.", self.rows()["RPNEWS"]["notes"])

    def test_empty_slots_of_recent_logs_are_counted(self):
        self.track(self.news)
        SystemEvent.objects.create(category="library", title=log_builder.ATTENTION_TITLE, level="warning",
                                   detail={"unfilled_slots": [{"slot": 1, "category": "RP News", "reason": "x"}]})
        SystemEvent.objects.create(category="library", title=log_builder.ATTENTION_TITLE, level="warning", detail={"old": 1})
        self.assertEqual(self.rows()["RPNEWS"]["notes"], ["1 slot(s) stayed empty in the last 7 days."])

    def test_targets_that_cannot_be_reached_are_said(self):
        for _ in range(20):
            self.new(self.track(), 1)
        self.policy(promotion="targeted")
        self.assertIn("New music cannot all reach its target", " ".join(self.rows()["RPROCK"]["notes"]))
        RotationPolicyCategory.objects.create(category=self.rock, excluded=True)
        self.assertTrue(self.rows()["RPROCK"]["new"]["excluded"])


class AdminTests(Pages):
    url = "/admin/library/rotationpolicy/1/change/"

    def form(self, **values):
        policy = RotationPolicy.load_or_default()
        names = [*(f"weight_{n}" for n in range(6)), "never_played_factor", "dormant_factor", "new_music_factor", "promotion",
                 "window_days", "debut_days", "target_spins", "target_days", "max_share"]
        return {**{name: getattr(policy, name) for name in names}, "categories-TOTAL_FORMS": 0, "categories-INITIAL_FORMS": 0, **values}

    def test_a_change_applies_to_the_next_build_and_is_recorded(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url, self.form(weight_5=9, promotion="weighted"))
        self.assertEqual(response.status_code, 302, getattr(response, "context", None) and response.context["errors"])
        self.assertEqual(rotation_policy.load().multipliers[5], 9)
        event = SystemEvent.objects.get(title="Rotation weights and new music changed")
        self.assertEqual(event.detail["changes"]["weight_5"], {"old": 6.0, "new": 9.0})

    def test_wrong_values_are_refused(self):
        for values in ({"weight_5": 1}, {"weight_0": 0}, {"weight_5": "nan"}, {"weight_5": "inf"}, {"weight_5": 1000}, {"max_share": 0},
                       {"debut_days": 31}):
            self.assertEqual(self.client.post(self.url, self.form(**values)).status_code, 200, values)
        self.assertEqual(rotation_policy.load().multipliers, rotation_policy.DEFAULT_MULTIPLIERS)

    def test_the_presets(self):
        RotationPolicy.objects.update(promotion="targeted", weight_5=50)
        self.client.post(self.url, {"_preset": "legacy"})
        policy = rotation_policy.load()
        self.assertEqual((policy.multipliers, policy.never_played, policy.dormant), (rotation_policy.LEGACY_MULTIPLIERS, 2, 2))
        self.assertIsNotNone(policy.promotion)
        self.client.post(self.url, {"_preset": "defaults"})
        self.assertEqual(rotation_policy.load().multipliers, rotation_policy.DEFAULT_MULTIPLIERS)

    def test_an_account_without_the_right_changes_nothing(self):
        user = User.objects.create_user("rpview", password="x", is_staff=True)
        user.user_permissions.add(Permission.objects.get(codename="view_rotationpolicy"))
        self.client.force_login(user)
        for data in (self.form(weight_5=9), {"_preset": "legacy"}):
            self.assertEqual(self.client.post(self.url, data).status_code, 403)
        self.assertEqual(rotation_policy.load().multipliers, rotation_policy.DEFAULT_MULTIPLIERS)

    def test_the_list_opens_the_settings(self):
        self.assertRedirects(self.client.get("/admin/library/rotationpolicy/"), self.url)
        self.assertContains(self.client.get(self.url), "Load the weighting from before r0198")


class PreviewTests(Pages):
    def test_the_preview_shows_what_counted(self):
        track = self.track(rotation_weight=4)
        found = log_builder._selection_for_api(self.policy(), {"track": track, "category": self.rock, "scheduled_time": NOW})
        self.assertEqual((found["weight"], found["novelty"], found["new_music"], found["preference"]), (3, 3, False, ""))

    def test_new_music_module_is_bounded(self):
        with self.assertRaises(new_music.Refused):
            new_music.enroll(range(1, 1000), user=self.admin)
        self.assertEqual(Category.objects.filter(pk=self.rock.pk).count(), 1)
