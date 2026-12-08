"""2.1-B Release D (D6): FX Cart Admin "Browse Server" picker and Filepath boundary.

Every root is a disposable temporary directory (FX_CART_BROWSE_ROOTS), so no
station media folder is listed, read or written.
"""
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from library.models import FXCart


def tree(path):
    """Every entry's identity under ``path`` (names, sizes, mtimes, link targets)."""
    found = {}
    for directory, dirs, files in os.walk(path):
        for name in dirs + files:
            full = os.path.join(directory, name)
            info = os.lstat(full)
            found[os.path.relpath(full, path)] = (info.st_size, info.st_mtime_ns, info.st_mode,
                                                  os.readlink(full) if os.path.islink(full) else None)
    return found


@override_settings(SECURE_SSL_REDIRECT=False)
class FXCartBrowserTests(TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="fx-browse-")))
        self.base = base
        self.carts, self.music, self.outside = base / "carts", base / "music", base / "outside"
        for directory in (self.carts / "sub", self.music / "Rock", self.outside):
            directory.mkdir(parents=True)
        for path in (self.carts / "laugh.wav", self.carts / "sub" / "drum.mp3", self.carts / ".hidden.wav",
                     self.carts / "notes.txt", self.music / "Rock" / "song.flac", self.outside / "secret.wav"):
            path.write_bytes(b"RIFF fixture")
        (self.carts / "folder.wav").mkdir()                       # a directory named like audio
        (self.carts / "escape").symlink_to(self.outside, target_is_directory=True)
        (self.carts / "link.wav").symlink_to(self.outside / "secret.wav")
        (self.carts / "inside.wav").symlink_to(self.carts / "laugh.wav")
        self.enterContext(override_settings(FX_CART_BROWSE_ROOTS=[("carts", "FX Carts", str(self.carts)),
                                                                  ("library", "Music Library", str(self.music))]))
        # Corrections D6.2: the upload folder is always in the permitted scope; keep it inside the fixture.
        self.enterContext(patch("library.views.FX_CART_UPLOAD_DIR", self.carts))
        self.admin = User.objects.create_superuser("fx-admin", "fx@example.invalid", "password")
        self.client.force_login(self.admin)
        self.url = reverse("admin:library_fxcart_browse")

    def browse(self, **params):
        return self.client.get(self.url, params)

    # ----------------------------------------------------------- listing
    def test_new_cart_starts_in_the_carts_folder_with_supported_audio_only(self):
        before = tree(self.base)
        data = self.browse().json()
        self.assertEqual((data["root"], data["path"], data["parent"]), ("carts", "", None))
        self.assertEqual(data["dirs"], ["folder.wav", "sub"])        # no symlink out of the root
        self.assertEqual([f["name"] for f in data["files"]], ["inside.wav", "laugh.wav"])
        self.assertEqual([r["key"] for r in data["roots"]], ["carts", "library"])
        self.assertEqual(data["notice"], "")
        self.assertEqual(tree(self.base), before)                   # browsing changes nothing

    def test_existing_cart_starts_in_its_files_folder(self):
        data = self.browse(current=str(self.carts / "sub" / "drum.mp3")).json()
        self.assertEqual((data["root"], data["path"], data["parent"]), ("carts", "sub", ""))
        self.assertEqual([f["path"] for f in data["files"]], [str(self.carts / "sub" / "drum.mp3")])
        data = self.browse(current=str(self.music / "Rock" / "song.flac")).json()
        self.assertEqual((data["root"], data["path"]), ("library", "Rock"))

    def test_unavailable_or_unauthorized_start_falls_back_safely(self):
        data = self.browse(current="/etc/passwd").json()
        self.assertEqual((data["root"], data["path"]), ("carts", ""))
        self.assertIn("not inside a permitted media folder", data["notice"])
        data = self.browse(current=str(self.carts / "gone" / "x.wav")).json()
        self.assertEqual((data["root"], data["path"]), ("carts", ""))
        data = self.browse(current=str(self.carts / "escape" / "secret.wav")).json()
        self.assertEqual((data["root"], data["path"]), ("carts", ""))  # resolves outside: never listed

    def test_navigation_and_filtering(self):
        data = self.browse(root="library", path="Rock").json()
        self.assertEqual([f["name"] for f in data["files"]], ["song.flac"])
        self.assertEqual(data["parent"], "")
        data = self.browse(root="carts", path="", q="LAU").json()
        self.assertEqual(([f["name"] for f in data["files"]], data["dirs"]), (["laugh.wav"], []))
        self.assertIn(".flac", data["extensions"])

    def test_traversal_absolute_paths_and_symlink_escapes_are_refused(self):
        for params in ({"root": "carts", "path": ".."}, {"root": "carts", "path": "sub/../../outside"},
                       {"root": "carts", "path": "/etc"}, {"root": "carts", "path": "escape"},
                       {"root": "carts", "path": "a\x00b"}, {"root": "etc", "path": ""},
                       {"root": "carts", "path": "x" * 2000}):
            with self.subTest(params=params):
                response = self.browse(**params)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertNotIn("secret.wav", response.content.decode())

    def test_missing_directory_and_files_are_not_folders(self):
        self.assertEqual(self.browse(root="carts", path="nope").status_code, 404)
        self.assertEqual(self.browse(root="carts", path="laugh.wav").status_code, 404)
        unreadable = self.carts / "locked"
        unreadable.mkdir()
        unreadable.chmod(0)
        self.addCleanup(unreadable.chmod, 0o700)
        if os.geteuid() != 0:
            self.assertEqual(self.browse(root="carts", path="locked").status_code, 404)

    def test_permissions(self):
        self.assertEqual(self.client.post(self.url).status_code, 405)
        staff = User.objects.create_user("fx-staff", password="x", is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.browse().status_code, 403)              # staff without FX Cart permission
        staff.user_permissions.add(Permission.objects.get(codename="view_fxcart"))
        self.assertEqual(self.browse().status_code, 403)              # viewing is not choosing
        staff.user_permissions.add(Permission.objects.get(codename="change_fxcart"))
        staff = User.objects.get(pk=staff.pk)
        self.client.force_login(staff)
        self.assertEqual(self.browse().status_code, 200)
        user = User.objects.create_user("fx-user", password="x")
        self.client.force_login(user)
        response = self.browse()
        self.assertEqual(response.status_code, 302)                   # redirected away (login or landing), no listing
        self.assertNotIn(b"laugh.wav", response.content)
        self.client.logout()
        self.assertEqual(self.browse().status_code, 302)

    # ------------------------------------------------------------ saving
    def form(self, filepath, **extra):
        data = {"name": "Laugh", "filepath": filepath, "sort_order": 0, "enabled": "on", "retrigger_mode": "restart",
                "keyboard_shortcut": "", "gain_db": 0, "idle_color": "rgba(55, 65, 81, 1.00)",
                "playing_color": "rgba(59, 130, 246, 1.00)"}
        data.update(extra)
        return data

    def test_save_accepts_a_chosen_or_typed_audio_file_in_a_permitted_folder(self):
        for path in (self.carts / "laugh.wav", self.music / "Rock" / "song.flac", self.carts / "inside.wav"):
            with self.subTest(path=path):
                response = self.client.post(reverse("admin:library_fxcart_add"), self.form(str(path)))
                self.assertEqual(response.status_code, 302, response.content.decode()[:2000])
                # Corrections D6.1: the validated canonical target is saved (inside.wav is an alias of laugh.wav).
                self.assertTrue(FXCart.objects.filter(filepath=os.path.realpath(path)).exists())

    def test_save_refuses_paths_outside_folders_directories_and_unsupported_files(self):
        before = tree(self.base)
        cases = {str(self.outside / "secret.wav"): "permitted media folder",
                 str(self.carts / "link.wav"): "permitted media folder",
                 str(self.carts / "escape" / "secret.wav"): "permitted media folder",
                 str(self.carts / ".." / "outside" / "secret.wav"): "permitted media folder",
                 str(self.carts / "folder.wav"): "is a folder",
                 str(self.carts / "sub"): "is a folder",
                 str(self.carts / "notes.txt"): "not a supported audio format",
                 str(self.carts / "missing.wav"): "No audio file exists",
                 "carts/laugh.wav": "absolute path"}
        for path, message in cases.items():
            with self.subTest(path=path):
                response = self.client.post(reverse("admin:library_fxcart_add"), self.form(path))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, message)
        self.assertFalse(FXCart.objects.exists())
        self.assertEqual(tree(self.base), before)

    def test_unchanged_legacy_path_still_saves_and_changing_it_is_validated(self):
        cart = FXCart.objects.create(name="Old", filepath="/opt/legacy/old.wav")
        change = reverse("admin:library_fxcart_change", args=[cart.pk])
        response = self.client.post(change, self.form("/opt/legacy/old.wav", name="Renamed"))
        self.assertEqual(response.status_code, 302)
        cart.refresh_from_db()
        self.assertEqual((cart.name, cart.filepath), ("Renamed", "/opt/legacy/old.wav"))
        response = self.client.post(change, self.form(str(self.outside / "secret.wav")))
        self.assertContains(response, "permitted media folder")
        response = self.client.post(change, self.form(str(self.carts / "laugh.wav")))
        self.assertEqual(response.status_code, 302)
        cart.refresh_from_db()
        self.assertEqual(cart.filepath, str(self.carts / "laugh.wav"))

    def test_add_and_change_pages_offer_browse_server_beside_the_upload_widget(self):
        cart = FXCart.objects.create(name="Laugh", filepath=str(self.carts / "laugh.wav"))
        for url in (reverse("admin:library_fxcart_add"), reverse("admin:library_fxcart_change", args=[cart.pk])):
            with self.subTest(url=url):
                content = self.client.get(url).content.decode()
                self.assertIn('id="fxBrowsePanel"', content)
                self.assertIn(f'data-browse-url="{self.url}"', content)
                self.assertIn('id="fxUploadPanel"', content)            # drag-and-drop upload preserved
                self.assertLess(content.index('id="id_filepath"'), content.index("button.textContent = 'Browse Server'"))

    def test_uploaded_file_lands_in_the_carts_folder_and_saves(self):
        with patch("library.views.FX_CART_UPLOAD_DIR", self.carts):
            response = self.client.post("/api/fx/cart-upload/",
                                        {"file": SimpleUploadedFile("boom.wav", b"RIFF upload", "audio/wav")})
        self.assertEqual(response.status_code, 200)
        uploaded = response.json()["filepath"]
        self.assertEqual(uploaded, str(self.carts / "boom.wav"))
        response = self.client.post(reverse("admin:library_fxcart_add"), self.form(uploaded))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(FXCart.objects.get().filepath, uploaded)
