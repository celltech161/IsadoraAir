from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase

from road_conditions.models import RoadConditionsConfiguration


class CheckRestoredPathsTests(TestCase):
    def output(self):
        out = StringIO()
        call_command("check_restored_paths", stdout=out)
        return out.getvalue()

    def test_names_absent_files_only(self):
        config = RoadConditionsConfiguration.objects.first() or RoadConditionsConfiguration()
        config.transition_sound_path = str(Path(__file__))
        config.save()
        self.assertNotIn("transition_sound_path", self.output())
        RoadConditionsConfiguration.objects.update(transition_sound_path="/nowhere/horn.wav")
        self.assertIn("transition_sound_path: not on this machine: /nowhere/horn.wav", self.output())
