#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# WX Current Temperature Announcer
# --------------------------------
# Builds a short on-air weather hit (current temperature plus any active
# weather alert) via the canonical shared IsadoraAir TTS CLI (see
# lib/voices.py). Used as a between-songs filler that also delivers
# weather-alert context in its short blurb.
#
# Ported from KOGR's own temperature script (delivered there via a Samba/webroot copy that NextKast polled
# as a remote URL stream). Delivered here via lib/delivery.py straight
# into the existing WxTemp category/current_temp.flac filename instead --
# the engine reads the file fresh off local disk at play time (same
# proven pattern as every ported syndicated show), so there's no need
# for the old urgent_mix-append trick that worked around NextKast not
# noticing freshly dropped-in files. Severe watch/warning alerts get
# their own dedicated, near-instant delivery via wx_alert.py's
# insert_urgent instead -- this script's short blurb (the headlines in
# effect now, see lib/nws_alerts.py) now mentions an active alert on every routine airing for as
# long as it stays active, rather than being suppressed to avoid
# duplicating a persistently-appended urgent clip (that concept doesn't
# exist in this design; wx_alert.py's clip only plays once, at
# insertion, not on every subsequent temp/forecast segment).
#
# The temperature comes from the station's selected observation source
# (lib/observation_providers.py). While that has nothing current, the
# forecast for the present part of the day is given instead, and without
# that either, that weather information is not available. An outdated
# temperature is never left on the air because nothing replaced it.
#
# --voice takes a persona slot, or auto for WeatherConfig.voice_schedule.
#
# Cron + immediate-trigger usage:
#   /path/to/current_temp.py --voice auto    # cron every 15 min
# When update_local_wx_data.py detects a change in the active alert
# fingerprint, it fires this script with --voice auto immediately so the
# next song boundary plays the updated weather hit. A lockfile prevents
# a cron-driven run from racing a trigger-driven run.
#
# Author: Justin Reed

import argparse
import fcntl
import logging
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

# The application root, from where this file is: the units run it with no PYTHONPATH and no Django, and nothing
# below may depend on which import happens to come first.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from delivery import LIBRARY_ROOT, deliver
import conditions
import nws_alerts
import observation_providers
import speech_audio
from notify import notify
import voices
from voices import VoiceResolutionError, resolve_voice
from wxconfig import load_weather_config, resolve_weather_data_dir

from isadoraair import wx_observations, wx_products

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [current_temp] %(message)s",
)
log = logging.getLogger(__name__)

# ---------------- CONFIGURATION ----------------

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = resolve_weather_data_dir()

TMP_DIR = "/tmp/syndicated-current-temp"
OUTPUT_WAV = os.path.join(TMP_DIR, "current_temp.wav")
OUTPUT_FLAC = os.path.join(TMP_DIR, "current_temp.flac")

PRODUCT = wx_products.TEMPERATURE
CATEGORY_CODE = PRODUCT.category
DEST_FILENAME = PRODUCT.filename

# Best-effort with LOCK_NB: if a run is in progress, the second
# invocation exits cleanly. The trigger from update_local_wx_data.py
# treats this as success -- if a run is already in flight, that run
# will pick up the new alert state from warn.txt (written before the
# trigger fires).
LOCK_FILE = "/tmp/syndicated-current-temp.lock"

# ---------------- HELPERS ----------------

def convert_to_flac(wav_file, flac_file, id3_title, voice=None, artist=""):
    """WAV -> calibrated 44.1 kHz stereo FLAC (gain + peak limiter + 1 s lead-in): see lib/speech_audio.py."""
    if not os.path.exists(wav_file):
        log.error("WAV file missing: %s", wav_file)
        return False
    try:
        os.remove(flac_file)
    except FileNotFoundError:
        pass
    except OSError as e:
        log.error("Could not clear stale FLAC at %s: %s", flac_file, e)
    try:
        speech_audio.encode_flac(
            ["-i", wav_file], flac_file, speech_audio.gain_db_for("temp", voice),
            {"artist": artist, "title": id3_title},
        )
        log.info("Converted WAV to FLAC (44.1 kHz, stereo, calibrated): %s", flac_file)
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        log.error("FFmpeg conversion failed: %s", e)
        return False


ALERT_LINES = []          # the alert reminders the announcement being built speaks (recorded after delivery)

def get_alert_summary():
    """Comma-joined string of the alert reminders in effect right now, from
    the alert snapshot (warn.txt holds the same lines for older readers but
    carries no expiry of its own).
    Collapses duplicate flood warnings (NWS often issues several for
    different waterways in the same area)."""
    global ALERT_LINES
    ALERT_LINES = nws_alerts.active_lines(DATA_DIR, datetime.now(timezone.utc))
    content = ", ".join(ALERT_LINES)
    if not content:
        return ""

    alerts = [a.strip() for a in re.split(r"[,\n]+", content) if a.strip()]
    seen = set()
    filtered = []
    for alert in alerts:
        alert_lower = alert.lower()
        if "flood warning" in alert_lower:
            if "flood warning" not in seen:
                filtered.append(alert)
                seen.add("flood warning")
        elif alert not in seen:
            filtered.append(alert)
            seen.add(alert)

    # Strip trailing periods before joining -- warn.txt entries often
    # end with "PM." and joining with a comma directly would produce
    # awkward ". ," runs. ", and, " reads as a natural conjunction
    # between multiple alerts.
    filtered = [a.rstrip(".").rstrip() for a in filtered]
    return ", and, ".join(filtered)


#: What provenance calls the words' source when they are not a reading.
FORECAST, UNAVAILABLE = "forecast_fallback", "unavailable"
NOTHING_AVAILABLE = "Current weather information is not available right now."
TITLES = {FORECAST: "Weather Outlook", UNAVAILABLE: "Weather Information"}


def temperature_text(observation, where=""):
    """"It's 43 degrees, but it feels like 39." or "" when no temperature was reported.  Wind is used only for the
    apparent temperature; nothing else is mentioned, by design -- this is a quick temperature hit."""
    temperature = observation.get("temperature_f") if observation is not None else None
    if temperature is None:
        return ""
    feels_like = observation.derived().get("feels_like_f")
    opening = f"{where[0].upper()}{where[1:]}, it's" if where else "It's"
    if feels_like is not None and round(feels_like) != round(temperature):
        return f"{opening} {round(temperature)} degrees, but it feels like {round(feels_like)}."
    return f"{opening} {round(temperature)} degrees."


def outlook_text():
    """The forecast for the present part of the day, or ""."""
    import wx_forecast          # only needed here; it reads its configuration when imported
    return wx_forecast.present_period_text()


def build_announcement(observation, where="", alerts_enabled=True):
    """``(text, source kind)``: the temperature, else the forecast for now, else that neither is available; always
    with the alert reminders.  ``where`` names the place of a reading that is not the station's own."""
    text, source = temperature_text(observation, where), "derived_local"
    if text and observation.provider == wx_observations.NWS:
        source = "nws_observation"
    if not text:
        text, source = outlook_text(), FORECAST
    if not text:
        text, source = NOTHING_AVAILABLE, UNAVAILABLE
    global ALERT_LINES
    if alerts_enabled:
        alert_text = get_alert_summary()
    else:                                   # switched off: whatever the snapshot still holds is not said
        ALERT_LINES, alert_text = [], ""
    return f"{text}{' Weather alert: ' if alert_text else ''}{alert_text}", source


def generate_wav_with_piper(text, voice):
    """Preserves the original name/signature for the caller below;
    synthesis itself is voices.synthesize()'s job, via the canonical
    shared TTS CLI -- see lib/voices.py."""
    ok = voices.synthesize(text, OUTPUT_WAV, voice)
    if ok:
        log.info("WAV file generated at: %s", OUTPUT_WAV)
    return ok


# ---------------- MAIN ----------------

def parse_args():
    parser = argparse.ArgumentParser(
        description="Generate the current-temperature announcement.",
    )
    parser.add_argument(
        "--voice",
        required=True,
        help="Persona slot key, or auto to use WeatherConfig.voice_schedule for the current hour.",
    )
    return parser.parse_args()


def main():
    """Returns True on success, False on any real synthesis-generation
    failure (config missing, slot/persona/logical-voice unresolvable,
    canonical CLI failure, FLAC conversion failure, delivery failure).
    A lock-contention no-op (another instance already running) is
    treated as a benign, non-failing exit -- see __main__ below."""
    args = parse_args()

    try:
        lock_fd = open(LOCK_FILE, "w")
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.info("Another instance of current_temp.py is already running. Exiting.")
        return True

    try:
        try:
            cfg = load_weather_config()
            if wx_products.switched_off(cfg, PRODUCT):
                log.info("The current-temperature announcement is turned off in the Weather settings. Nothing to do.")
                nws_alerts.forget_alert_words(DATA_DIR, "current_temp")
                return True
            voice_key, voice = resolve_voice(cfg, args.voice)
            if (cfg.get("products") or {}).get(PRODUCT.key) is None and (
                    observation_providers.provider_key(cfg, DATA_DIR) == wx_observations.NONE):
                log.info("This station has no observations and has not chosen this announcement. Nothing to do.")
                return True
        except VoiceResolutionError as e:
            log.error("Voice resolution failed: %s", e)
            notify("current_temp FAILED", f"Voice resolution failed: {e}")
            return False
        if args.voice == "auto":
            log.info("Voice auto-selected: %s", voice_key)

        log.info("=== WX Temperature Announcer Started (voice=%s) ===", voice_key)
        # The words are chosen once it is this product's turn to speak, so they are current when they are recorded.
        with wx_products.routine_speech_slot(DATA_DIR):
            now = datetime.now(timezone.utc)
            observation = observation_providers.current_observation(cfg, DATA_DIR, now, log=log.warning)
            stand_in = observation_providers.is_fallback(cfg, observation)
            where = conditions.place(cfg.get("announcement") or {}, True) if stand_in else ""
            announcement, source_kind = build_announcement(observation, where, nws_alerts.outputs_enabled(cfg))
            if source_kind == UNAVAILABLE:          # Weather Health shows it for as long as it airs; no e-mail per run
                log.error("There is neither a current temperature nor a usable forecast; that is what is announced.")
            log.info("Announcement: %s", announcement)
            id3_title = f"{TITLES.get(source_kind, 'Current Temp')} ({voice['name']})"

            def remember_alert_words():
                try:
                    nws_alerts.record_alert_words(DATA_DIR, "current_temp", nws_alerts.HEADLINES, ALERT_LINES,
                                                  ["current_temp.py", *sys.argv[1:]])
                except Exception as e:  # the next poll then has nothing to compare
                    log.warning("Could not record the alert lines of the temperature announcement: %s", e)

            published = LIBRARY_ROOT / CATEGORY_CODE / DEST_FILENAME
            if wx_products.confirm_unchanged(DATA_DIR, PRODUCT, published, announcement, voice["logical_voice"],
                                             id3_title):
                log.info("The published audio already says this; it stays.")
                remember_alert_words()
                return True

            synth_result = generate_wav_with_piper(announcement, voice)
        if not synth_result:
            notify(
                "current_temp FAILED",
                f"Synthesis failed ({synth_result.reason}).\nAnnouncement: {announcement}",
            )
            return False

        if not convert_to_flac(OUTPUT_WAV, OUTPUT_FLAC, id3_title, voice, cfg.get("audio_artist") or ""):
            notify("current_temp FAILED", "FLAC conversion failed.")
            return False

        try:
            source_age_seconds = observation.age_seconds(now) if source_kind not in TITLES else None
            dest = deliver(
                OUTPUT_FLAC, CATEGORY_CODE, DEST_FILENAME,
                producer="current_temp.py", voice=voice["name"],
                source_kind=source_kind, source_age_seconds=source_age_seconds,
                used_fallback=stand_in or source_kind in TITLES,
            )
            log.info("Delivered and synced: %s", dest)
        except Exception as e:
            log.error("Delivery failed: %s", e)
            notify("current_temp FAILED", f"Delivery failed: {e}")
            return False
        remember_alert_words()
        try:
            wx_products.record_published(DATA_DIR, PRODUCT, dest, announcement, voice["logical_voice"], id3_title)
        except OSError as e:        # the next run then renders again
            log.warning("Could not record what the published audio says: %s", e)

        log.info("=== Completed successfully ===")
        return True

    finally:
        shutil.rmtree(TMP_DIR, ignore_errors=True)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            lock_fd.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
