"""D2: uploading a music bed from Weather Configuration."""
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.contrib.auth.models import Permission, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from library.models import Track
from weather import music_bed_files
from weather.diagnostics import get_weather_diagnostics
from weather.forms import WeatherConfigForm
from weather.models import WeatherConfig

FFMPEG = shutil.which("ffmpeg")


def tone(path, seconds):
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                    str(path)], check=True, timeout=60)
    return Path(path).read_bytes()


class BedTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.root = Path(tempfile.mkdtemp(prefix="bed-upload-"))
        cls.addClassCleanup(shutil.rmtree, cls.root, True)
        cls.beds = cls.root / "carts" / "weather-beds"
        cls.good = tone(cls.root / "good.flac", 12)
        cls.short = tone(cls.root / "short.flac", 4)
        cls.override = override_settings(
            WEATHER_MUSIC_BED_DIR=str(cls.beds), SECURE_SSL_REDIRECT=False,
            FX_CART_BROWSE_ROOTS=[("carts", "FX Carts", str(cls.root / "carts"))])
        cls.override.enable()
        cls.addClassCleanup(cls.override.disable)

    def setUp(self):
        shutil.rmtree(self.beds, ignore_errors=True)
        self.staff = User.objects.create_superuser("bed-admin", "bed@example.invalid", "pw")
        self.client.force_login(self.staff)
        self.config = WeatherConfig.load()
        self.url = reverse("admin:weather_weatherconfig_music_bed_upload")

    def post(self, content=None, name="Theme Music.flac", client=None, **extra):
        data = {"file": SimpleUploadedFile(name, self.good if content is None else content)}
        return (client or self.client).post(self.url, data, **extra)

    def listing(self):
        return sorted(p.name for p in self.beds.iterdir()) if self.beds.exists() else []

    def test_a_valid_upload_is_stored_checked_and_reported(self):
        before = Track.objects.count()
        response = self.post()
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["path"], str(self.beds / "Theme_Music.flac"))
        self.assertEqual(body["name"], "Theme_Music.flac")
        self.assertEqual(body["size_bytes"], len(self.good))
        self.assertAlmostEqual(body["duration_seconds"], 12, delta=0.5)
        self.assertEqual(Path(body["path"]).read_bytes(), self.good)
        self.assertEqual(oct(Path(body["path"]).stat().st_mode & 0o777), "0o644")
        self.assertEqual(self.listing(), ["Theme_Music.flac"])                    # no temporary file is left
        self.assertEqual(Track.objects.count(), before)                         # never a library Track

    def test_an_upload_changes_no_setting_and_keeps_an_existing_choice(self):
        WeatherConfig.objects.filter(pk=1).update(forecast_music_bed_path="/srv/isadoraair/carts/old.flac",
                                                  forecast_music_bed_enabled=True, forecast_music_bed_gain_db=-9.0)
        self.assertEqual(self.post().status_code, 200)
        config = WeatherConfig.objects.get(pk=1)
        self.assertEqual((config.forecast_music_bed_path, config.forecast_music_bed_enabled,
                          config.forecast_music_bed_gain_db), ("/srv/isadoraair/carts/old.flac", True, -9.0))

    def test_a_name_in_use_is_never_overwritten(self):
        first = self.post(name="bed.flac").json()
        other = tone(self.root / "second-source.flac", 11)
        second = self.post(content=other, name="bed.flac").json()
        self.assertEqual((first["name"], second["name"]), ("bed.flac", "bed (1).flac"))
        self.assertEqual(Path(first["path"]).read_bytes(), self.good)
        self.assertEqual(Path(second["path"]).read_bytes(), other)

    def test_filenames_are_made_safe_and_stay_inside_the_folder(self):
        for sent in ("../../../etc/passwd.flac", "..\\..\\evil.flac", ".hidden.flac", "a b;c$(x)é.flac",
                     "x" * 400 + ".flac"):
            with self.subTest(sent=sent[:30]):
                body = self.post(name=sent).json()
                stored = Path(body["path"])
                self.assertEqual(stored.parent, self.beds)
                self.assertFalse(stored.name.startswith("."))
                self.assertLessEqual(len(stored.name), music_bed_files.MAX_NAME)
                self.assertRegex(stored.name, r"^[\w.() -]+$")
        self.assertEqual(sorted(p.name for p in self.root.iterdir() if p.is_file() and p.name.startswith(("x", "evil", "passwd", "a_", ".hidden"))), [])                           # nothing escaped to the parent

    def test_files_that_cannot_be_a_bed_are_refused_and_leave_nothing(self):
        cases = [
            ("not audio", dict(content=b"hello, this is text", name="song.mp3"), "cannot be read as audio"),
            ("wrong type", dict(name="notes.txt"), "not supported"),
            ("no extension", dict(name="song"), "not supported"),
            ("too short", dict(content=self.short), "at least 10 seconds"),
            ("empty", dict(content=b""), "empty"),
        ]
        for label, kwargs, expected in cases:
            with self.subTest(label):
                response = self.post(**kwargs)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn(expected, response.json()["error"])
                self.assertEqual(self.listing(), [])

    def test_the_size_limit_is_enforced(self):
        with override_settings(WEATHER_MUSIC_BED_MAX_BYTES=1000):
            response = self.post()
        self.assertEqual(response.status_code, 413)
        self.assertIn("limit", response.json()["error"])
        self.assertEqual(self.listing(), [])

    def test_only_users_who_may_change_weather_configuration_can_upload(self):
        self.client.logout()
        self.assertEqual(self.post().status_code, 302)                           # to the admin login
        plain = User.objects.create_user("bed-staff", "s@example.invalid", "pw", is_staff=True)
        self.client.force_login(plain)
        response = self.post()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.listing(), [])
        plain.user_permissions.add(Permission.objects.get(codename="change_weatherconfig"))
        self.client.force_login(User.objects.get(pk=plain.pk))
        self.assertEqual(self.post().status_code, 200)

    def test_csrf_and_method_are_enforced(self):
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.staff)
        self.assertEqual(self.post(client=strict).status_code, 403)
        self.assertEqual(self.listing(), [])
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertEqual(self.client.post(self.url, {}).status_code, 400)        # no file

    def test_the_uploaded_path_is_accepted_by_the_form_that_saves_it(self):
        path = self.post().json()["path"]
        form = WeatherConfigForm(data={"forecast_music_bed_path": path}, instance=self.config)
        form.is_valid()
        self.assertNotIn("forecast_music_bed_path", form.errors)
        self.assertEqual(form.cleaned_data["forecast_music_bed_path"], path)
        outside = WeatherConfigForm(data={"forecast_music_bed_path": str(self.root / "good.flac")},
                                    instance=self.config)
        outside.is_valid()
        self.assertIn("forecast_music_bed_path", outside.errors)                 # the existing boundary is unchanged

    def test_a_bed_removed_after_it_was_chosen_is_reported_not_silent(self):
        path = self.post().json()["path"]
        WeatherConfig.objects.filter(pk=1).update(forecast_music_bed_enabled=True, forecast_music_bed_path=path,
                                                  conditions_product_enabled=True)
        self.assertEqual(get_weather_diagnostics().get("forecast_music_bed:1day").state, "ready")
        Path(path).unlink()
        fact = get_weather_diagnostics().get("forecast_music_bed:1day")
        self.assertEqual(fact.state, "degraded")
        self.assertIn("voice only", fact.summary)

    def test_a_failed_store_cleans_up_after_itself(self):
        with self.assertRaises(music_bed_files.Refused):
            music_bed_files.store(SimpleUploadedFile("x.flac", b"\x00" * 5000), directory=self.beds)
        self.assertEqual(self.listing(), [])

    def test_the_page_offers_upload_beside_browse_and_keeps_every_existing_control(self):
        page = self.client.get(reverse("admin:weather_weatherconfig_change", args=[self.config.pk])).content.decode()
        for expected in ('id="wxBedUpload"', self.url, "Upload file…", 'id="fxBrowsePanel"', "Regenerate Short Forecast",
                         "Regenerate Three-Day Forecast", 'name="forecast_music_bed_enabled"',
                         'name="forecast_music_bed_path"', 'name="forecast_music_bed_gain_db"'):
            self.assertIn(expected, page)
