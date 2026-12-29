"""Where a finished split leads: which addresses are taken as the way back, and what the page there says."""
from urllib.parse import quote

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from library.models import Artist, Category, CategoryKind, MediaRemediation, Track
from library.views_split import origin


class OriginTests(TestCase):
    def test_only_the_four_pages_of_this_site(self):
        for url, wanted in {
            "/reports/uploads/?q=a+b&page=3&sort=-title": "/reports/uploads/?q=a+b&page=3&sort=-title",
            "/reports/uploads/?date_from=&date_to=": "/reports/uploads/?date_from=&date_to=",
            "/reports/?scan=kept#hidden": "/reports/?scan=kept#hidden",
            "/library/reconciliation/#media-review": "/library/reconciliation/#media-review",
            "/track/7/": "/track/7/",
            "/track/7/?split_done=3&x=1": "/track/7/?x=1",                     # an earlier notice is not carried along
            "/reports/#a b": "/reports/", "/reports/#<script>": "/reports/",
            "/reports/uploads/?next=//evil.example": "/reports/uploads/?next=%2F%2Fevil.example",
        }.items():
            with self.subTest(url=url):
                self.assertEqual(origin(url)[0], wanted)

    def test_everything_else_is_refused(self):
        for url in (None, "", "https://evil.example/", "//evil.example/track/7/", "///evil.example/", "/\\evil.example/", "\\\\evil.example",
                    "javascript:alert(1)", "http:/reports/", "reports/", "/admin/", "/logout/", "/api/tracks/7/split/", "/track/7/split/",
                    "/track/7", "/no/such/page/", "/reports/\r\nSet-Cookie:a=b", " /reports/", "/reports/" + "?a=" + "b" * 2000,
                    "/reports/../admin/", "http://[bad/", "/%2Fevil.example/"):
            with self.subTest(url=url):
                self.assertEqual(origin(url), ("", ""))


@override_settings(SECURE_SSL_REDIRECT=False)
class DoneTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser("operator", "o@example.invalid", "pw"))
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        artist, category = Artist.objects.create(name="<b>Band</b>"), Category.objects.create(code="SP", name="Split", kind=kind)
        self.track, self.first, self.second = (Track.objects.create(filepath=f"/x/{n}.flac", filename=f"{n}.flac", title=n, artist=artist,
                                                                    category=category, format="flac") for n in ("old", "one", "two"))

    def split(self, keep="a", state="completed"):
        tracks = {"a": self.track.pk if keep == "a" else self.first.pk, "b": self.track.pk if keep == "b" else self.second.pk}
        return MediaRemediation.objects.create(track_id=self.track.pk, created_at=timezone.now(), kind="split", folder=f"{keep}-{state}", state=state, report={},
                                               result={"keep": keep, "tracks": tracks} if state == "completed" else {})

    def done(self, op, back=None):
        return self.client.get(f"/track/{self.track.pk}/split/{op.pk}/done/" + (f"?return={quote(back, safe='')}" if back else ""))

    def test_each_choice_of_track(self):
        for keep, shown in (("a", self.track), ("b", self.track), ("new", self.first)):
            op = self.split(keep)
            for back in (None, f"/track/{self.track.pk}/", "https://evil.example/", "/admin/"):
                with self.subTest(keep=keep, back=back):
                    self.assertRedirects(self.done(op, back), f"/track/{shown.pk}/?split_done={op.pk}")

    def test_the_report_keeps_its_filters_and_the_mark_goes_before_the_fragment(self):
        op = self.split()
        self.assertEqual(self.done(op, "/reports/uploads/?q=x&page=2").url, f"/reports/uploads/?q=x&page=2&split_done={op.pk}")
        self.assertEqual(self.done(op, "/reports/?scan=kept#hidden").url, f"/reports/?scan=kept&split_done={op.pk}#hidden")
        self.assertEqual(self.done(op, "/library/reconciliation/#media-review").url,
                         f"/library/reconciliation/?split_done={op.pk}#media-review")

    def test_nothing_is_said_to_be_done_before_it_is(self):
        for state in ("pending", "preparing", "ready", "approved", "applying", "failed", "cancelled"):
            op = self.split(state=state)
            with self.subTest(state=state):
                self.assertEqual(self.done(op, "/reports/uploads/?q=x").url, f"/track/{self.track.pk}/split/?return=%2Freports%2Fuploads%2F%3Fq%3Dx")
                self.assertNotContains(self.client.get(f"/track/{self.track.pk}/?split_done={op.pk}"), "splitNotice")
            op.delete()

    def test_opening_it_again_changes_nothing(self):
        op = self.split()
        before = list(MediaRemediation.objects.values()), list(Track.objects.values())
        for _ in range(3):
            self.client.get(self.done(op).url)
        self.assertEqual((list(MediaRemediation.objects.values()), list(Track.objects.values())), before)
        self.assertEqual(self.client.post(f"/track/{self.track.pk}/split/{op.pk}/done/").status_code, 405)

    def test_the_notice_on_every_page(self):
        op = self.split("new")
        for page in ("/reports/uploads/", "/reports/", "/library/reconciliation/", f"/track/{self.first.pk}/"):
            with self.subTest(page=page):
                answer = self.client.get(f"{page}?split_done={op.pk}")
                self.assertContains(answer, "Split completed.")
                self.assertContains(answer, f'href="/track/{self.first.pk}/">Track {self.first.pk}, &lt;b&gt;Band&lt;/b&gt;')
                self.assertContains(answer, f'href="/track/{self.second.pk}/">Track {self.second.pk}')
                for other in ("", "?split_done=", "?split_done=999999", "?split_done=x", "?split_done=" + "9" * 40):
                    self.assertNotContains(self.client.get(page + other), 'id="splitNotice"')

    def test_a_track_deleted_since(self):
        op = self.split("new")
        self.first.delete()
        self.assertRedirects(self.done(op), f"/track/{self.second.pk}/?split_done={op.pk}")
        self.assertContains(self.client.get(f"/reports/?split_done={op.pk}"), f"Track {op.result['tracks']['a']}, deleted since")

    def test_of_another_track_or_kind(self):
        op = self.split()
        self.assertEqual(self.client.get(f"/track/{self.first.pk}/split/{op.pk}/done/").status_code, 404)

    def test_the_page_offers_the_checked_way_back_only(self):
        path = f"/track/{self.track.pk}/split/"
        self.assertContains(self.client.get(path + "?return=/reports/uploads/%3Fq%3Dx"), 'href="/reports/uploads/?q=x">&larr; Media Upload History')
        answer = self.client.get(path + "?return=https://evil.example/")
        self.assertNotContains(answer, "evil.example")
        self.assertContains(answer, f'href="/track/{self.track.pk}/">&larr; Track Detail')

    def test_without_the_permission(self):
        op = self.split()
        self.client.force_login(User.objects.create_user("reader", password="pw"))
        self.assertNotEqual(self.done(op).get("Location", ""), f"/track/{self.track.pk}/?split_done={op.pk}")
