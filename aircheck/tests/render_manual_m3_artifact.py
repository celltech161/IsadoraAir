"""Render real M3 pages in isolation for a network-stubbed browser artifact replay."""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse


@override_settings(SECURE_SSL_REDIRECT=False)
class RenderOperatorPages(TestCase):
    def test_render(self):
        self.client.force_login(get_user_model().objects.create_superuser("m3_fixture", "fixture@example.invalid", "fixture"))
        pages = (('console', '/'), ('monitoring', '/monitoring/'),
                 ('configuration', reverse('admin:aircheck_manualaircheckconfig_add')))
        for name, path in pages:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            print(f'\n=====BEGIN-{name}=====\n{response.content.decode()}\n=====END-{name}=====')
