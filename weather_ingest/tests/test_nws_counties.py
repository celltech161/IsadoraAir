"""The shipped NWS county catalogue and the one set of validation rules.  Offline."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from isadoraair import nws_counties

RECORDED = Path(__file__).resolve().parent / "fixtures" / "nws" / "recorded_answers.json"
EXPECTED = {
    "MOC087": ("Holt, MO", "029087"), "MOC003": ("Andrew, MO", "029003"),
    "MOC021": ("Buchanan, MO", "029021"), "MOC165": ("Platte, MO", "029165"),
    "KSC043": ("Doniphan, KS", "020043"), "KSC005": ("Atchison, KS", "020005"),
    "KSC103": ("Leavenworth, KS", "020103"), "KSC209": ("Wyandotte, KS", "020209"),
}


class CatalogueTests(unittest.TestCase):
    def test_provenance_and_integrity_are_recorded_and_match(self):
        data = nws_counties.catalogue()
        self.assertEqual(nws_counties.catalogue_checksum(data["counties"]), data["meta"]["counties_sha256"])
        text = json.dumps(data["meta"])
        for expected in ("2026-12-17", "https://api.weather.gov", "weather.gov", "public domain"):
            self.assertIn(expected, text)
        self.assertGreater(len(data["counties"]), 3200)

    def test_every_record_is_well_formed(self):
        for code, (name, state, same) in nws_counties.catalogue()["counties"].items():
            self.assertRegex(code, r"^[A-Z]{2}C\d{3}$")
            self.assertTrue(name.strip())
            self.assertEqual(code[:2], state)
            self.assertRegex(same, r"^\d{6}$")

    def test_the_eight_counties_in_two_states(self):
        self.assertEqual({c: (nws_counties.label(c), nws_counties.same_code(c)) for c in EXPECTED}, EXPECTED)

    def test_geographic_exceptions(self):
        for code, same in {"VAC510": "051510",          # independent city
                           "LAC071": "022071",          # parish
                           "AKC013": "002013",          # borough
                           "SDC102": "046102",          # Oglala Lakota, renamed from Shannon (SDC113)
                           "PRC127": "072127", "GUC010": "066010", "DCC001": "011001"}.items():
            with self.subTest(code=code):
                self.assertEqual(nws_counties.same_code(code), same)
        self.assertFalse(nws_counties.is_known("SDC113"))

    def test_codes_in_recorded_nws_answers_agree_with_the_catalogue(self):
        checked = 0
        for case in json.loads(RECORDED.read_text(encoding="utf-8"))["cases"]:
            for feature in case["features"]:
                geocode = feature["properties"]["geocode"]
                if all(u[2] == "C" for u in geocode["UGC"]):
                    self.assertEqual(sorted(nws_counties.same_code(u) for u in geocode["UGC"]), sorted(geocode["SAME"]))
                    checked += 1
        self.assertGreater(checked, 3)

    def test_a_damaged_or_missing_catalogue_is_a_problem_never_an_empty_list(self):
        self.addCleanup(nws_counties.catalogue.cache_clear)
        data = json.loads(nws_counties.CATALOGUE_PATH.read_text())
        data["counties"]["KSC143"][2] = "020999"
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.json"
            for content in (json.dumps(data), "{", "[]", None):
                path.unlink(missing_ok=True)
                if content is not None:
                    path.write_text(content)
                nws_counties.catalogue.cache_clear()
                with self.subTest(content=str(content)[:10]), patch.object(nws_counties, "CATALOGUE_PATH", path):
                    codes, source, problems = nws_counties.resolve_coverage(["KSC143"], "KSC143")
                    self.assertEqual((codes, source), ([], "counties"))
                    self.assertIn("catalogue", problems[0])
                    # A station without a county list does not depend on the catalogue for its request.
                    self.assertEqual(nws_counties.resolve_coverage(None, "KSC143"), (["KSC143"], "legacy", []))


class ValidationTests(unittest.TestCase):
    def test_order_is_kept_and_case_space_and_duplicates_are_normalized(self):
        self.assertEqual(nws_counties.validate_counties([" moc021", "KSC043 ", "MOC021", ""]), (["MOC021", "KSC043"], []))

    def test_lines_and_commas(self):
        self.assertEqual(nws_counties.split_codes("MOC021, KSC043\r\nKSC005\n\n,"), ["MOC021", "KSC043", "KSC005"])

    def test_unusable_values_are_rejected_with_the_reason(self):
        for raw, expected in ((["KSC998"], "not in the NWS county list"), (["KSZ034"], "forecast-zone"),
                              (["020143"], "not an NWS county code"), (["KS143"], "not an NWS county code"),
                              ([143], "not text"), ([None], "not text"), ("KSC143", "must be a list"),
                              ({"a": 1}, "must be a list"), ([], "At least one"), (["", " "], "At least one")):
            with self.subTest(raw=raw):
                _codes, problems = nws_counties.validate_counties(raw)
                self.assertIn(expected, " ".join(problems))
                self.assertEqual(nws_counties.resolve_coverage(raw, "KSC143")[:2], ([], "counties"))

    def test_one_bad_code_makes_the_whole_list_unusable(self):
        self.assertEqual(nws_counties.resolve_coverage(["KSC143", "KSC998"], "KSC143")[0], [])

    def test_one_to_fifty_counties(self):
        codes = sorted(nws_counties.catalogue()["counties"])[:51]
        self.assertEqual(nws_counties.validate_counties(codes[:50]), (codes[:50], []))
        self.assertIn("At most 50", " ".join(nws_counties.validate_counties(codes)[1]))

    def test_the_legacy_code_stays_tolerant(self):
        for code in ("KSC143", "KSZ034", "KSC999"):
            self.assertEqual(nws_counties.resolve_coverage(None, f" {code.lower()} "), ([code], "legacy", []))
        for raw in ("", None, "KS143", "KSC143,KSC169"):
            with self.subTest(raw=raw):
                codes, _source, problems = nws_counties.resolve_coverage(None, raw)
                self.assertEqual((codes, len(problems)), ([], 1))


if __name__ == "__main__":
    unittest.main()
