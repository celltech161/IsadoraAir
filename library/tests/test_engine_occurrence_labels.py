"""r0163 (R0160-02): the remaining title-only engine diagnostics name a request/dedication announcement
apart from its song, from the occurrence's already-loaded category and without any query."""
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase, TestCase

from library.models import Category, CategoryKind, LogItem
from library.services import engine as eng_module


def item(pk, code=None, *, loaded=True):
    state = SimpleNamespace(fields_cache={})
    if code and loaded:
        category = SimpleNamespace(code=code)
        category.__dict__["code"] = code
        state.fields_cache["category"] = category
    return SimpleNamespace(id=pk, _state=state)


def deck(log_item, title="Same Title", track_id=7):
    return SimpleNamespace(log_item=log_item, track=SimpleNamespace(id=track_id, title=title), slot="A")


class OccurrenceLabelTests(SimpleTestCase):
    def test_an_announcement_and_its_song_with_one_title_are_told_apart(self):
        announcement, song = deck(item(1, "Dedications")), deck(item(2, "Country"))
        self.assertEqual(eng_module._deck_air_label(announcement), "Request/dedication announcement")
        self.assertEqual(eng_module._deck_air_label(song), "'Same Title'")
        self.assertEqual(eng_module._deck_identifiers(announcement), "(log_item=1 track=7)")

    def test_without_a_cached_category_the_ordinary_wording_is_kept(self):
        for log_item in (item(3), item(4, "Dedications", loaded=False), None):
            self.assertEqual(eng_module._deck_air_label(deck(log_item)), "'Same Title'")
        self.assertEqual(eng_module._deck_identifiers(deck(None)), "(log_item=None track=7)")

    def test_an_item_without_the_attribute_is_an_ordinary_one(self):
        stand_in = SimpleNamespace(track=SimpleNamespace(id=1, title="X"))
        self.assertEqual(eng_module._deck_air_label(stand_in), "'X'")


class NoQueryTests(TestCase):
    def test_labelling_never_loads_the_category(self):
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        category, _ = Category.objects.get_or_create(code="Dedications", defaults={"name": "Dedications",
                                                                                  "kind": kind})
        unloaded = LogItem(id=5, category_id=category.pk)
        loaded = LogItem(id=6, category=category)
        with self.assertNumQueries(0):
            self.assertEqual(eng_module._deck_air_label(deck(unloaded)), "'Same Title'")
            self.assertEqual(eng_module._deck_air_label(deck(loaded)), "Request/dedication announcement")


class SourceTests(SimpleTestCase):
    def test_the_named_paths_use_the_occurrence_label(self):
        source = open(eng_module.__file__, encoding="utf-8").read()
        for fragment in ("retrying {_deck_air_label(deck)} once", "WATCHDOG: {_deck_air_label(deck)}",
                         "stuck past EOS on {_deck_air_label(deck)}", "on {_deck_air_label(deck)} {_deck_identifiers",
                         "GStreamer error on {_deck_air_label(deck)}"):
            self.assertIn(fragment, source)
        self.assertNotIn("GStreamer error on {deck.track.title", source)
        self.assertNotIn("stuck past EOS on {deck.track.title", source)
