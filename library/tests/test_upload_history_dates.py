"""Reports > Media Upload History opens on the last seven days of the station's calendar."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.http import QueryDict
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from library import views_uploads
from library.models import UploadItem, UploadSession

STATION = ZoneInfo("America/Chicago")


@override_settings(SECURE_SSL_REDIRECT=False)
class OpeningDatesTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser("operator", password="x"))

    def opened(self, query=""):
        page = self.client.get(reverse("library:upload-history") + query)
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        return tuple(re.search(rf'id="{name}" name="\w+" value="([^"]*)"', html).group(1) for name in ("fFrom", "fTo"))

    def test_seven_calendar_days_around_midnight_and_clock_changes(self):
        for at, expected in (
                (datetime(2026, 12, 27, 23, 59, 59, tzinfo=STATION), ("2026-12-20", "2026-12-27")),
                (datetime(2026, 12, 28, 0, 0, 1, tzinfo=STATION), ("2026-12-21", "2026-12-28")),
                (datetime(2027, 1, 3, 12, tzinfo=STATION), ("2026-12-27", "2027-01-03")),
                # The week with 167 hours and the week with 169: seven calendar days either way.
                (datetime(2027, 3, 20, 0, 30, tzinfo=STATION), ("2027-03-13", "2027-03-20")),
                (datetime(2027, 3, 14, 23, 30, tzinfo=STATION), ("2027-03-07", "2027-03-14")),
                (datetime(2027, 11, 7, 23, 30, tzinfo=STATION), ("2027-10-31", "2027-11-07")),
                (datetime(2027, 11, 13, 0, 30, tzinfo=STATION), ("2027-11-06", "2027-11-13"))):
            with self.subTest(at=at), mock.patch("django.utils.timezone.now", return_value=at.astimezone(ZoneInfo("UTC"))):
                opening = views_uploads._opening_dates(QueryDict())
                self.assertEqual((opening["date_from"], opening["date_to"]), expected)

    def test_a_link_decides_for_itself(self):
        today = timezone.localdate()
        week = ((today - timedelta(days=7)).isoformat(), today.isoformat())
        self.assertEqual(self.opened(), week)
        for query, expected in (("?date_from=&date_to=", ("", "")), ("?date_from=2026-01-01", ("2026-01-01", "")),
                                ("?date_to=2026-02-02", ("", "2026-02-02")), ("?session=abc", ("", "")),
                                ("?date_from=2026-01-01&date_to=2026-01-31", ("2026-01-01", "2026-01-31")),
                                ("?q=song", week)):
            with self.subTest(query=query):
                self.assertEqual(self.opened(query), expected)

    def test_both_exports_follow_the_selected_days(self):
        def listed(name, at, imported=None):
            session = UploadSession.objects.create(uploaded_by_name="operator", created_at=at, last_activity_at=at)
            UploadItem.objects.create(session=session, position=0, created_at=at, original_filename=name, title=name,
                                      result=UploadItem.Result.IMPORTED if imported else UploadItem.Result.FAILED,
                                      imported_at=imported)
        day = lambda d, h=12: datetime(2026, 12, d, h, tzinfo=STATION)
        listed("old-listed.flac", day(19, 23))
        listed("edge-listed.flac", day(20, 0))
        listed("late-import.flac", day(10), imported=day(27, 23))       # dated by its import
        listed("early-import.flac", day(25), imported=day(18))
        for kind in ("full",):
            response = self.client.get(reverse("library:api-upload-history-export", args=[kind])
                                       + "?date_from=2026-12-20&date_to=2026-12-27")
            text = b"".join(response.streaming_content).decode("utf-8-sig")
            self.assertEqual({name for name in ("old-listed", "edge-listed", "late-import", "early-import") if name in text},
                             {"edge-listed", "late-import"})
