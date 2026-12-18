"""Negative controls: put one known defect back, and the named tests must fail.

Each control replaces one function with a faulty version (mostly what r0165 did) and runs the named tests again inside
this test.  A control that stays green means that those tests prove nothing."""
import io
import json
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from weather_ingest.tests import (
    test_nws_alert_outputs as outputs,
    test_nws_alerts_fetch as fetch,
    test_nws_alerts_local_observations as local,
    test_nws_alerts_pipeline as pipeline,
    test_nws_alerts_reconcile as reconcile,
    test_nws_snapshot as snapshot,
)
from weather_ingest.tests.nws_support import nws_alerts, update_local_wx_data

REAL = {name: getattr(nws_alerts, name) for name in ("entries", "group", "reconcile", "parse_envelope")}


def newest_message_per_event(live, known=None):
    newest = {}
    for message, areas in sorted(live, key=lambda m: m[0].sent_raw or ""):
        newest[nws_alerts.spoken_key(message, known)] = (message, areas)
    return REAL["group"](newest.values(), known)


def first_text_per_event(segments, codes):
    entries = {}
    for entry in sorted(REAL["entries"](segments, codes), key=lambda e: e["text"]):
        entries.setdefault(entry["key"], entry)
    return list(entries.values())


def counties_in_the_text(segments, codes):
    return [dict(e, text=e["text"] + " " + ",".join(e["areas"])) for e in REAL["entries"](segments, codes)]


def ended_for_the_whole_event(messages, now):
    live, endings, issues = REAL["reconcile"](messages, now)
    ended = {m.key for m in messages if m.ended}
    return [(m, areas) for m, areas in live if m.key not in ended], endings, issues


def alerts_after_local_observations():
    if not Path(update_local_wx_data.DATA_FILE).exists():
        return
    update_local_wx_data._load_local_observations()
    update_local_wx_data.update_wx_alerts()


def plain_headlines(data_dir, _now):
    path = Path(data_dir) / "warn.txt"
    return path.read_text().strip() if path.exists() else ""


CONTROLS = {
    "one message per event": (
        {"group": newest_message_per_event},
        [(reconcile.SegmentTests, "test_both_parts_of_a_real_two_state_warning_are_kept_in_any_order"),
         (reconcile.KansasCityStormTests, "test_the_storm_from_first_warning_to_the_end"),
         (pipeline.PipelineTests, "test_every_segment_is_spoken_in_one_recording_the_engine_may_play")]),
    "distinct segments lost": (
        {"entries": first_text_per_event},
        [(reconcile.SegmentTests, "test_different_instructions_are_different_spoken_text"),
         (pipeline.PipelineTests, "test_every_segment_is_spoken_in_one_recording_the_engine_may_play")]),
    "result depends on the feed order": (
        {"_ordered": lambda entries: list(entries), "_order": lambda message: 0,
         "merge_repeats": lambda messages: (list(messages), []), "group": newest_message_per_event},
        [(reconcile.SegmentTests, "test_every_order_of_feed_and_counties_gives_the_same_bytes")]),
    "missing features read as empty": (
        {"parse_envelope": lambda body: ((json.loads(body) or {}).get("features") or [], None)},
        [(fetch.EnvelopeTests, "test_an_answer_without_a_valid_feature_list_keeps_everything"),
         (fetch.EnvelopeTests, "test_a_first_answer_without_features_creates_no_snapshot")]),
    "repeated zone parameters": (
        {"alerts_url": lambda codes: "https://api.weather.gov/alerts/active?" + "&".join(
            f"zone={c}" for c in sorted(set(codes)))},
        [(fetch.RequestTests, "test_one_sorted_duplicate_free_comma_separated_parameter")]),
    "a partial answer clears alerts": (
        {"merge_incomplete": lambda previous, evidence, codes, now: []},
        [(reconcile.PartialAnswerTests, "test_each_kind_of_damaged_record_keeps_earlier_alerts_and_adds_new_ones"),
         (fetch.EnvelopeTests, "test_a_next_page_means_absence_proves_nothing"),
         (pipeline.PipelineTests, "test_failed_and_partial_polls_change_nothing_that_is_still_in_effect")]),
    "a further page is ignored": (
        {"parse_envelope": lambda body: (REAL["parse_envelope"](body)[0], None)},
        [(fetch.EnvelopeTests, "test_a_next_page_means_absence_proves_nothing")]),
    "one cancelled zone ends the event": (
        {"reconcile": ended_for_the_whole_event},
        [(reconcile.ReplacementTests, "test_cancelling_one_forecast_zone_keeps_the_rest_of_the_county"),
         (reconcile.ReplacementTests, "test_cancel_for_one_county_and_continue_for_another_in_either_order")]),
    "equal wording makes one event": (
        {"spoken_key": lambda message, known: message.key or message.event},
        [(reconcile.WithoutVtecTests, "test_equal_sender_name_and_text_do_not_make_one_event")]),
    "the key changes with every update": (
        {"spoken_key": lambda message, known: message.key or message.id},
        [(reconcile.WithoutVtecTests,
          "test_the_key_of_an_active_r0165_alert_is_kept_through_the_upgrade_and_its_updates")]),
    "coverage is part of the spoken text": (
        {"entries": counties_in_the_text},
        [(reconcile.KansasCityStormTests, "test_adding_or_removing_a_county_of_the_same_alert_changes_no_spoken_content"),
         (reconcile.R0165EquivalenceTests, "test_snapshot_key_and_text_are_identical")]),
    "alerts wait for local observations": (
        {"_main_body": alerts_after_local_observations},
        [(local.LocalObservationTests, "test_alerts_are_processed_without_any_local_observation_file"),
         (local.LocalObservationTests, "test_damaged_observations_still_fail_the_run_but_after_the_alerts")]),
    "the beep follows the plain file": (
        {"beep_due": lambda data_dir, _now: (Path(data_dir) / "alert.txt").exists()},
        [(outputs.BeepProgramTests, "test_the_beep_plays_during_the_alert_and_not_after_it")]),
    "wording follows the plain file": (
        {"active_headlines": plain_headlines},
        [(outputs.ExpiryDuringOutageTests, "test_everything_stops_at_the_end_of_the_alert_even_without_another_poll")]),
    "the forecast ignores the end": (
        {"effective_entries": lambda entries, now: list(entries)},
        [(outputs.ExpiryDuringOutageTests, "test_everything_stops_at_the_end_of_the_alert_even_without_another_poll")]),
    "the same information extends an alert": (
        {"_evidence_time": lambda members, now, previous, known, complete: now.isoformat()},
        [(snapshot.StaleCeilingTests, "test_the_same_information_in_incomplete_answers_does_not_extend_it")]),
    "no limit without a complete answer": (
        {"STALE_CEILING": timedelta(days=365)},
        [(snapshot.StaleCeilingTests, "test_a_complete_answer_confirms_an_alert_for_24_hours_at_most"),
         (snapshot.StaleCeilingTests, "test_the_same_information_in_incomplete_answers_does_not_extend_it")]),
    "detail and reminder end together": (
        {"detail_current": lambda entry, now: nws_alerts.in_effect(entry, now)},
        [(snapshot.StaleCeilingTests, "test_after_its_message_expires_only_the_reminder_and_beep_continue")]),
    "county warnings are lost for a monitored zone": (
        {"outside": lambda ugc, same, codes: bool(ugc) and bool(codes) and not nws_alerts.monitored_areas(
            ugc, same, codes)},
        [(snapshot.ZoneCoverageTests, "test_a_county_warning_for_a_monitored_zone_is_kept_and_carried")]),
    "failed polls leave the plain files": (
        {"_keep_alerts": lambda previous, codes, now: False},
        [(outputs.ExpiryDuringOutageTests, "test_failed_polls_also_clear_the_plain_files_at_the_end")]),
}


class NegativeControlTests(unittest.TestCase):
    def run_one(self, case, method):
        result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(case(method))
        self.assertEqual(result.testsRun, 1)
        return result

    def test_every_control_is_detected(self):
        for name, (faults, tests) in CONTROLS.items():
            for case, method in tests:
                with self.subTest(control=name, test=method):
                    self.assertTrue(self.run_one(case, method).wasSuccessful(), "must pass without the defect")
                    patches = [patch.object(nws_alerts if hasattr(nws_alerts, attribute) else update_local_wx_data,
                                            attribute, fault) for attribute, fault in faults.items()]
                    for p in patches:
                        p.start()
                    try:
                        result = self.run_one(case, method)
                    finally:
                        for p in patches:
                            p.stop()
                    self.assertFalse(result.wasSuccessful(), "the defect was not detected")


if __name__ == "__main__":
    unittest.main()
