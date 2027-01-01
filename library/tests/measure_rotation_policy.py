"""QA helper (not collected by default test discovery): build a day of hours with the real scheduler on a library of a station's
size, under each selection policy, and time the Library's list, Category Health and New Music Performance on it.

    run_with_validation_service.sh <python> manage.py test library.tests.measure_rotation_policy
"""
import contextlib
import json
import random
import statistics
import time
import tracemalloc
from datetime import timedelta

from django.contrib.auth.models import User
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from library.models import Artist, Category, CategoryKind, Rotation, RotationSlot, Track
from library.services import log_builder

try:
    from library.models import NewMusicTrack, RotationPolicy
    from library.services import category_health, new_music_report, rotation_policy
except ImportError:                                     # the release before
    RotationPolicy = None


@contextlib.contextmanager
def counted():
    """Number of queries, without the limit of Django's own query log."""
    found = []

    def count(execute, *args):
        found.append(1)
        return execute(*args)
    with connection.execute_wrapper(count):
        yield found


@override_settings(SECURE_SSL_REDIRECT=False)
class Measure(TransactionTestCase):
    def library(self, tracks, artists, new):
        rng = random.Random(7)
        music = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})[0]
        image = CategoryKind.objects.get_or_create(code="imaging", defaults={"name": "Imaging"})[0]
        cats = [Category.objects.create(code=f"M{i}", name=f"M{i}", kind=music) for i in range(4)]
        drops = Category.objects.create(code="MI", name="MI", kind=image)
        people = Artist.objects.bulk_create(Artist(name=f"Artist {i}") for i in range(artists))
        now = timezone.now()
        for start in range(0, tracks, 1000):            # in parts: each new path takes a lock until its transaction ends
            Track.objects.bulk_create(Track(
                filepath=f"/srv/isadoraair/music/m{i}.flac", filename=f"m{i}.flac", title=f"Title {i}", artist=rng.choice(people),
                category=cats[i % 4], ready2air=True, duration_seconds=rng.uniform(150, 330),
                rotation_weight=rng.choice((0, 1, 2, 3, 3, 3, 4, 5)),
                last_played_at=None if i < new or rng.random() < .3 else now - timedelta(days=rng.uniform(.3, 200)))
                for i in range(start, min(start + 1000, tracks)))
        Track.objects.bulk_create(Track(filepath=f"/srv/isadoraair/music/i{i}.flac", filename=f"i{i}.flac", title=f"Drop {i}",
                                        artist=people[0], category=drops, ready2air=True, duration_seconds=8) for i in range(30))
        rotation = Rotation.objects.create(name="M")
        RotationSlot.objects.bulk_create(RotationSlot(rotation=rotation, position=i, category=drops if i % 5 == 4 else cats[i % 4])
                                         for i in range(40))
        if RotationPolicy:
            RotationPolicy.objects.update_or_create(pk=1, defaults={"baseline_at": timezone.now()})
            NewMusicTrack.objects.bulk_create(NewMusicTrack(
                track=t, identities=[f"m{t.pk}"], title=t.title, artist=t.artist.name, origin="approved",
                started_at=now - timedelta(days=rng.uniform(0, 6))) for t in Track.objects.filter(title__in=[f"Title {i}" for i in range(new)]).select_related("artist"))
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE")
        return rotation

    def day(self, name, rotation, hours, set_up=lambda: None):
        set_up()
        log_builder.PlaylistLog.objects.all().delete()
        day, times, queries, off, music, lost, new = timezone.localdate() + timedelta(days=1), [], [], [], [], 0, 0
        fresh = set(NewMusicTrack.objects.exclude(origin="known").values_list("track_id", flat=True)) if RotationPolicy else set()
        for hour in range(hours + 1):
            plan = [log_builder._plan_for_rotation(rotation)]
            if hour == hours:                                     # memory alone: tracing it makes everything slower
                tracemalloc.start()
                log_builder._plan_hour(day, hour, plan, 3600)
                break
            began, cpu = time.perf_counter(), time.process_time()
            with counted() as found:
                log, error = log_builder._build_hour_from_plans(day, hour, plan, 3600, None)
            assert log, error
            times.append((time.perf_counter() - began, time.process_time() - cpu))
            queries.append(len(found))
            log_builder.PlaylistLog.objects.filter(pk=log.pk).update(status="approved")
            items = list(log.items.select_related("track__artist").order_by("scheduled_time"))
            off.append(abs(sum(log_builder.effective_airtime_seconds(i.track) for i in items if i.track) - 3600))
            lost += sum(i.track is None for i in items)
            music += [(i.scheduled_time, i.track.artist_id, i.track_id) for i in items if i.track and i.category.code != "MI"]
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        seen, close = {}, 0
        for when, artist, track in music:
            close += artist in seen and when - seen[artist] < timedelta(hours=3)
            seen[artist] = when
            new += track in fresh
        print("MEASURE", json.dumps({"policy": name, "ms_median": round(1000 * statistics.median(t[0] for t in times)),
              "ms_max": round(1000 * max(t[0] for t in times)), "cpu_ms_median": round(1000 * statistics.median(t[1] for t in times)),
              "queries_median": statistics.median(queries), "queries_max": max(queries), "peak_MB": round(peak / 1e6, 1),
              "landing_error_s_median": round(statistics.median(off), 1), "landing_error_s_max": round(max(off), 1),
              "music": len(music), "different": len({m[2] for m in music}), "new": new, "artist_under_3h": close, "empty": lost}), flush=True)

    def policies(self, rotation, hours, some=False):
        if RotationPolicy is None:
            return self.day("r0197", rotation, hours)
        def setting(**values):
            return lambda: RotationPolicy.objects.update_or_create(pk=1, defaults=values)
        legacy = {f"weight_{i}": v for i, v in enumerate(rotation_policy.LEGACY_MULTIPLIERS)}
        default = {f"weight_{i}": v for i, v in enumerate(rotation_policy.DEFAULT_MULTIPLIERS)}
        self.day("legacy preset", rotation, hours, setting(**legacy, never_played_factor=2, dormant_factor=2))
        if not some:
            self.day("new scale", rotation, hours, setting(**default, never_played_factor=2, dormant_factor=2))
        self.day("new scale, never played 3x", rotation, hours, setting(never_played_factor=3))
        if not some:
            self.day("weighted", rotation, hours, setting(promotion="weighted"))
        self.day("targeted", rotation, hours, setting(promotion="targeted"))

    def test_small(self):
        self.policies(self.library(160, 60, 12), 12)

    def test_station(self):
        self.policies(self.library(50000, 9000, 250), 4, some=True)
        self.client.force_login(User.objects.create_superuser("m", password="x"))

        def timed(name, call):
            spans = []
            for _ in range(3):
                began = time.perf_counter()
                with counted() as found:
                    call()
                spans.append(1000 * (time.perf_counter() - began))
            print("MEASURE", json.dumps({"page": name, "ms_median": round(statistics.median(spans)), "ms_max": round(max(spans)),
                                         "queries": len(found)}), flush=True)
        listed = lambda **params: lambda: self.client.get("/api/tracks/", {"per_page": 50, **params}).json()["items"][0]
        timed("list by title", listed(sort="title"))
        timed("list by title, page 1000", listed(sort="title", page=1000))
        if RotationPolicy:
            timed("list by weight", listed(sort="weight", dir="desc"))
            timed("list by weight, page 1000", listed(sort="weight", dir="desc", page=1000))
            timed("list, weights 0 and 5", listed(weight="0,5"))
            day = timezone.localdate()
            for n in range(40):                             # imported over 40 days
                Track.objects.filter(title__endswith=f"{n:02d}").update(created_at=timezone.now() - timedelta(days=n))
            timed("list by day added", listed(sort="added", dir="desc"))
            timed("list by day added, page 1000", listed(sort="added", dir="desc", page=1000))
            timed("list, added in one week", listed(added_from=str(day - timedelta(days=14)), added_to=str(day - timedelta(days=7))))
            timed("Category Health", lambda: category_health.report())
            timed("New Music Performance", lambda: new_music_report.page(new_music_report.clean({}), 1))
