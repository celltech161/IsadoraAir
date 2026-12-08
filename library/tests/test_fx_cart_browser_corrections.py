"""2.1-B Release D corrections D6.1/D6.2: canonical FX Cart targets, bounded listings, upload scope.

Every root is a disposable temporary directory; no station media folder is listed, read or written.
"""
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from library.models import FXCart
from library.services import fx_cart_browser as browser


@override_settings(SECURE_SSL_REDIRECT=False)
class FXCartCorrectionTests(TestCase):
    def setUp(self):
        base = Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory(prefix="fx-corr-"))))
        self.base = base
        self.carts, self.music, self.outside = base / "carts", base / "music", base / "outside"
        for directory in (self.carts / "sub", self.music / "Rock", self.outside):
            directory.mkdir(parents=True)
        for path in (self.carts / "laugh.wav", self.carts / "notes.txt", self.carts / "loop.mp3",
                     self.music / "Rock" / "song.flac", self.outside / "secret.wav"):
            path.write_bytes(b"RIFF fixture")
        self.roots = [("carts", "FX Carts", str(self.carts)), ("library", "Music Library", str(self.music))]
        self.enterContext(override_settings(FX_CART_BROWSE_ROOTS=self.roots))
        self.enterContext(patch("library.views.FX_CART_UPLOAD_DIR", self.carts))
        self.admin = User.objects.create_superuser("fx-corr", "fx@example.invalid", "password")
        self.client.force_login(self.admin)
        self.url = reverse("admin:library_fxcart_browse")

    def browse(self, **params):
        return self.client.get(self.url, params)

    def form(self, filepath, **extra):
        data = {"name": "Cart", "filepath": filepath, "sort_order": 0, "enabled": "on", "retrigger_mode": "restart",
                "keyboard_shortcut": "", "gain_db": 0, "idle_color": "rgba(55, 65, 81, 1.00)",
                "playing_color": "rgba(59, 130, 246, 1.00)"}
        data.update(extra)
        return data

    def add(self, filepath):
        return self.client.post(reverse("admin:library_fxcart_add"), self.form(filepath))

    def link(self, name, target):
        alias = self.carts / name
        alias.symlink_to(target)
        return alias

    # ------------------------------------------------------------ D6.1 canonical target
    def test_overlong_canonical_file_and_short_alias_are_never_offered(self):
        folder = self.carts / ("a" * 170) / ("b" * 170) / ("c" * 170)
        folder.mkdir(parents=True)
        long_path = folder / "cart.wav"
        long_path.write_bytes(b"RIFF fixture")
        alias = self.link("quick.wav", long_path)
        self.assertGreater(len(str(long_path)), FXCart._meta.get_field("filepath").max_length)
        self.assertEqual(self.browse(root="carts", path=folder.relative_to(self.carts).as_posix()).json()["files"], [])
        self.assertNotIn(alias.name, [f["name"] for f in self.browse(root="carts").json()["files"]])
        self.assertContains(self.add(str(long_path)), "at most 512 characters")
        self.assertContains(self.add(str(alias)), "Enter a valid file path.")
        self.assertFalse(FXCart.objects.exists())

    def test_alias_is_saved_as_its_canonical_target(self):
        alias = self.link("shortcut.wav", self.carts / "laugh.wav")
        self.assertEqual(self.add(str(alias)).status_code, 302)
        self.assertEqual(FXCart.objects.get().filepath, str(self.carts / "laugh.wav"))

    def test_alias_with_a_different_extension_follows_the_targets_eligibility(self):
        audio_named = self.link("fake.wav", self.carts / "notes.txt")      # audio-named alias of a text file
        response = self.add(str(audio_named))
        self.assertContains(response, "not a supported audio format")
        oddly_named = self.link("cart.lnk", self.carts / "loop.mp3")       # oddly named alias of real audio
        self.assertEqual(self.add(str(oddly_named)).status_code, 302)
        self.assertEqual(FXCart.objects.get().filepath, str(self.carts / "loop.mp3"))
        listed = {f["name"]: f["path"] for f in self.browse(root="carts").json()["files"]}
        self.assertNotIn("fake.wav", listed)                               # never offered: save would refuse it
        self.assertEqual(listed["cart.lnk"], str(self.carts / "loop.mp3"))  # offered as what save stores

    def test_alias_outside_the_permitted_roots_is_refused_and_never_listed(self):
        alias = self.link("away.wav", self.outside / "secret.wav")
        self.assertContains(self.add(str(alias)), "permitted media folder")
        self.assertNotIn("away.wav", [f["name"] for f in self.browse(root="carts").json()["files"]])
        self.assertFalse(FXCart.objects.exists())

    def test_retargeting_an_alias_before_save_is_validated_at_save(self):
        alias = self.link("swap.wav", self.carts / "laugh.wav")
        chosen = {f["name"]: f["path"] for f in self.browse(root="carts").json()["files"]}["swap.wav"]
        self.assertEqual(chosen, str(self.carts / "laugh.wav"))            # the picker fills the canonical target
        alias.unlink()
        alias.symlink_to(self.outside / "secret.wav")
        self.assertContains(self.add(str(alias)), "permitted media folder")  # typed alias: re-resolved at save
        self.assertEqual(self.add(chosen).status_code, 302)                  # the chosen canonical path is unchanged
        self.assertEqual(FXCart.objects.get().filepath, str(self.carts / "laugh.wav"))

    def test_retargeting_the_original_alias_after_save_cannot_move_the_cart(self):
        alias = self.link("later.wav", self.carts / "laugh.wav")
        self.assertEqual(self.add(str(alias)).status_code, 302)
        alias.unlink()
        alias.symlink_to(self.outside / "secret.wav")
        cart = FXCart.objects.get()
        self.assertEqual(cart.filepath, str(self.carts / "laugh.wav"))
        self.assertFalse(os.path.islink(cart.filepath))
        # Saving the form again with the unchanged stored value keeps it; nothing follows the moved alias.
        change = reverse("admin:library_fxcart_change", args=[cart.pk])
        self.assertEqual(self.client.post(change, self.form(cart.filepath, name="Renamed")).status_code, 302)
        cart.refresh_from_db()
        self.assertEqual((cart.name, cart.filepath), ("Renamed", str(self.carts / "laugh.wav")))

    def test_root_and_parent_symlinks_resolve_to_their_current_targets(self):
        real = self.base / "real-carts"
        (real / "deep").mkdir(parents=True)
        (real / "deep" / "boom.wav").write_bytes(b"RIFF fixture")
        linked_root = self.base / "carts-link"
        linked_root.symlink_to(real, target_is_directory=True)
        (self.carts / "parent").symlink_to(real / "deep", target_is_directory=True)
        with override_settings(FX_CART_BROWSE_ROOTS=[("carts", "FX Carts", str(linked_root))]):
            data = self.browse(root="carts", path="deep").json()
            self.assertEqual(data["files"], [{"name": "boom.wav", "path": str(real / "deep" / "boom.wav"),
                                              "size": 12}])
            self.assertEqual(self.add(str(linked_root / "deep" / "boom.wav")).status_code, 302)
            self.assertEqual(FXCart.objects.get().filepath, str(real / "deep" / "boom.wav"))
            # Retargeting the root itself: the saved canonical cart keeps its target; new saves use the new root.
            linked_root.unlink()
            linked_root.symlink_to(self.music, target_is_directory=True)
            self.assertEqual(self.add(str(linked_root / "Rock" / "song.flac")).status_code, 302)
            self.assertEqual(sorted(FXCart.objects.values_list("filepath", flat=True)),
                             sorted([str(real / "deep" / "boom.wav"), str(self.music / "Rock" / "song.flac")]))
            self.assertContains(self.add(str(real / "deep" / "boom.wav")), "permitted media folder")
        # A parent link inside a root that leads out of every root is refused.
        self.assertContains(self.add(str(self.carts / "parent" / "boom.wav")), "permitted media folder")

    def test_legitimate_existing_paths_and_unchanged_legacy_paths(self):
        self.assertEqual(self.add(str(self.music / "Rock" / "song.flac")).status_code, 302)
        legacy = FXCart.objects.create(name="Legacy", filepath="/opt/legacy/old.wav")
        change = reverse("admin:library_fxcart_change", args=[legacy.pk])
        self.assertEqual(self.client.post(change, self.form("/opt/legacy/old.wav", name="Still")).status_code, 302)
        legacy.refresh_from_db()
        self.assertEqual((legacy.name, legacy.filepath), ("Still", "/opt/legacy/old.wav"))

    def test_listing_and_save_share_one_eligibility_policy(self):
        (self.carts / "folder.flac").mkdir()
        fifo = self.carts / "pipe.wav"
        os.mkfifo(fifo)
        self.link("dangling.wav", self.carts / "gone.wav")
        data = self.browse(root="carts").json()
        offered = [f["path"] for f in data["files"]]
        for path in offered:
            with self.subTest(path=path):
                self.assertEqual(browser.validate_cart_path(path), path)
        for refused in (fifo, self.carts / "dangling.wav", self.carts / "folder.flac", self.carts / "notes.txt"):
            with self.subTest(refused=refused):
                self.assertNotIn(str(refused), offered)
                with self.assertRaises(browser.BrowseError):
                    browser.validate_cart_path(str(refused))

    # ------------------------------------------------------------ D6.2 bounded enumeration
    def crowd(self, count, *, prefix="x", suffix=".txt"):
        crowd = self.carts / "crowd"
        crowd.mkdir(exist_ok=True)
        for n in range(count):
            (crowd / f"{prefix}{n:05d}{suffix}").write_bytes(b"")
        return crowd

    def test_large_folder_of_nonmatches_is_bounded_and_reported(self):
        self.crowd(browser.MAX_VISITED + 500)
        with patch.object(browser.os.path, "realpath", wraps=os.path.realpath) as resolve:
            data = self.browse(root="carts", path="crowd", q="nothing-matches").json()
        self.assertEqual(data["files"], [])
        self.assertEqual(data["visited"], browser.MAX_VISITED)
        self.assertFalse(data["complete"])
        self.assertTrue(data["truncated"])
        self.assertIn("other matching files may exist", data["truncation_notice"])
        self.assertLess(resolve.call_count, 10)                   # name filtering needs no path resolution

    def test_resolution_work_is_bounded_without_a_filter(self):
        self.crowd(browser.MAX_VISITED + 500, suffix=".wav")
        with patch.object(browser.os.path, "realpath", wraps=os.path.realpath) as resolve:
            data = self.browse(root="carts", path="crowd").json()
        self.assertTrue(data["truncated"])
        self.assertLessEqual(len(data["files"]), browser.MAX_ENTRIES)
        self.assertLessEqual(resolve.call_count, browser.MAX_ENTRIES + 10)
        self.assertIn("first", data["truncation_notice"])

    def test_late_match_beyond_the_bounded_scan_is_not_claimed_absent(self):
        crowd = self.crowd(browser.MAX_VISITED + 200)
        (crowd / "zz-late-target.wav").write_bytes(b"RIFF fixture")
        data = self.browse(root="carts", path="crowd", q="late-target").json()
        if data["complete"]:                                       # directory order put it inside the scan
            self.assertEqual([f["name"] for f in data["files"]], ["zz-late-target.wav"])
        else:
            self.assertTrue(data["truncated"])
            self.assertIn("other matching files may exist", data["truncation_notice"])
        # Typing the path still works whatever the folder size.
        self.assertEqual(self.add(str(crowd / "zz-late-target.wav")).status_code, 302)

    def test_ordinary_navigation_and_filtering_are_complete(self):
        data = self.browse(root="carts", q="lau").json()
        self.assertEqual(([f["name"] for f in data["files"]], data["complete"], data["truncated"]),
                         (["laugh.wav"], True, False))
        self.assertEqual(data["truncation_notice"], "")
        data = self.browse(root="library", path="Rock").json()
        self.assertEqual([f["name"] for f in data["files"]], ["song.flac"])

    def test_missing_or_unreadable_root_falls_back_or_reports(self):
        missing = [("gone", "Gone", str(self.base / "gone"))] + self.roots
        with override_settings(FX_CART_BROWSE_ROOTS=missing):
            self.assertEqual(self.browse(root="gone").status_code, 404)
            self.assertEqual(self.browse().json()["root"], "carts")
        locked = self.base / "locked"
        locked.mkdir()
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        if os.geteuid() != 0:
            with override_settings(FX_CART_BROWSE_ROOTS=[("locked", "Locked", str(locked))] + self.roots):
                self.assertEqual(self.browse(root="locked").status_code, 404)

    def test_station_specific_roots_override_the_defaults(self):
        with override_settings(FX_CART_BROWSE_ROOTS=[("station", "Station Carts", str(self.music))]):
            keys = [r["key"] for r in self.browse().json()["roots"]]
            self.assertEqual(keys, ["station", "uploads"])          # the upload folder is always included
            self.assertEqual(self.add(str(self.music / "Rock" / "song.flac")).status_code, 302)

    # ------------------------------------------------------------ D6.2 upload scope
    def test_upload_outside_the_configured_roots_still_saves(self):
        uploads = self.base / "uploads"
        with patch("library.views.FX_CART_UPLOAD_DIR", uploads), \
                override_settings(FX_CART_BROWSE_ROOTS=[("library", "Music Library", str(self.music))]):
            response = self.client.post("/api/fx/cart-upload/",
                                        {"file": SimpleUploadedFile("boom.wav", b"RIFF upload", "audio/wav")})
            self.assertEqual(response.status_code, 200)
            uploaded = response.json()["filepath"]
            self.assertEqual(uploaded, str(uploads / "boom.wav"))
            self.assertEqual(self.add(uploaded).status_code, 302)
            self.assertEqual(FXCart.objects.get().filepath, uploaded)
            data = self.browse(root="uploads").json()
            self.assertEqual([f["path"] for f in data["files"]], [uploaded])

    def test_upload_inside_a_configured_root_adds_no_extra_root(self):
        keys = [r["key"] for r in self.browse().json()["roots"]]
        self.assertEqual(keys, ["carts", "library"])
