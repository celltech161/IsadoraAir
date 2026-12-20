from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction

from isadoraair import nws_counties, wx_announcement, wx_observations, wx_station_config


# r0053: the Weather Alert Beep's qualifying-event list. Historically a
# hard-coded ALERT_KEYWORDS list in weather_ingest/update_local_wx_
# data.py -- moved here so it's operator-configurable, but the DEFAULT
# is these exact four values so an upgrade preserves current production
# behavior with no operator action required. This governs ONLY the
# repeating sonar/ping FX Cart (alert_sound_cart below) -- it has no
# effect on the generated spoken WxAlert or AMBER-family statements,
# which have their own independent selection rules.
DEFAULT_ALERT_SOUND_TRIGGER_EVENTS = [
    "Tornado Warning",
    "Severe Thunderstorm Warning",
    "Tornado Watch",
    "Severe Thunderstorm Watch",
]


def _default_alert_sound_trigger_events():
    # A plain list literal is mutable shared state if used directly as
    # a Django field default -- a callable returning a fresh list each
    # time is the correct pattern (same reasoning as Python's own
    # "mutable default argument" pitfall).
    return list(DEFAULT_ALERT_SOUND_TRIGGER_EVENTS)


def normalize_alert_sound_trigger_events(raw):
    """The one shared place every consumer (WeatherConfigForm,
    dump_weather_config, weather.diagnostics) normalizes a stored
    alert_sound_trigger_events value before interpreting it -- keeps
    the r0053 migration-compatibility NULL semantics from being
    reimplemented three times.

    WeatherConfig.alert_sound_trigger_events is nullable purely so the
    protected updater's schema classifier can add the column
    automatically (a non-null AddField requires a simple scalar
    default, which a JSON list can never satisfy) -- NULL is therefore
    a deliberate migration-compatibility state, not malformed data and
    not an operator's explicit choice:

      None (SQL NULL)     -> the four legacy defaults, AS IF an
                              upgraded row had always been configured
                              with them (this is the actual, correct
                              legacy production behavior being
                              preserved -- never treated as "no
                              trigger configured").
      []                  -> returned unchanged -- an operator's own
                              deliberate "no NWS event triggers the
                              beep" choice, never silently restored to
                              the defaults.
      anything else        -> returned unchanged; callers (diagnostics
                              in particular) remain responsible for
                              deciding whether a non-None, non-list, or
                              otherwise malformed value is usable.

    This normalization applies ONLY to the Weather Alert Beep's
    trigger-event configuration -- it has no bearing on spoken WxAlert
    or AMBER-family alert selection, which never touch this field."""
    if raw is None:
        return list(DEFAULT_ALERT_SOUND_TRIGGER_EVENTS)
    return raw


#: What Weather puts on RBDS RadioText.  "split" is the arrangement most stations already have (RBDS messages that
#: read rds_temp.txt and rds_wind.txt); choosing it, like "off", adds nothing.  "combined" lets an RBDS message of
#: source type "iWeather" send current conditions, or the eligible alerts while there are any.
RBDS_WEATHER_MODE_CHOICES = [
    ("off", "Off: no combined weather RadioText"),
    ("split", "Existing separate temperature and wind messages"),
    ("combined", "Combined: conditions, replaced by eligible alerts"),
]

DEFAULT_AMBER_EVENT_CODES = "BLU,CAE,MEP"

DEFAULT_AMBER_SAME_CODES = ",".join([
    "020027",  # Clay, KS
    "020029",  # Cloud, KS
    "020041",  # Dickinson, KS
    "020053",  # Ellsworth, KS
    "020105",  # Lincoln, KS
    "020123",  # Mitchell, KS
    "020139",  # Ottawa, KS
    "020169",  # Saline, KS
    "020000",  # Kansas statewide -- also match state-scoped alerts
])


class WeatherConfig(models.Model):
    """Singleton -- station location, NWS lookup parameters, and the
    announcer-persona schedule for the weather pipeline. These
    were hardcoded Python constants in the original kogr-sc scripts;
    admin-editable here so a station move or NWS zone change doesn't
    require a code edit + redeploy, matching the LogFillConfig/
    DuckingConfig/RBDSConfig convention used elsewhere in this project.

    Announcer email notifications reuse the project's own EMAIL_*
    settings (see monitoring.services.notify) via a management command
    the in-tree weather_ingest scripts shell out to -- no separate
    SMTP credential file, unlike the original scripts."""

    station_lat = models.FloatField(
        default=39.13, help_text="Station latitude -- used for sunrise/sunset (day/night sky wording).",
    )
    station_lon = models.FloatField(
        default=-97.70, help_text="Station longitude.",
    )
    sun_alt_threshold_deg = models.FloatField(
        default=3.0, help_text="Solar altitude (degrees) above which it's considered daytime.",
    )

    nws_alert_zone = models.CharField(
        max_length=16, default="KSC143",
        help_text="The station's home county as an NWS county code (UGC), e.g. KSC143 -- a COUNTY "
                   "code (the 'C' in KSC143), not a public forecast-zone code ('Z'): NWS alert lookup "
                   "by county returns both county-based alerts and zone-based alerts mapped to that "
                   "county. Alerts for the home county are announced first. The NWS Setup discovery "
                   "action above always discovers and offers this county code.",
    )
    nws_alert_areas = models.JSONField(
        null=True, blank=True, default=None,
        verbose_name="NWS alert areas",
        help_text="The home county followed by up to seven more NWS county or public-zone codes, e.g. "
                   "[\"KSC143\", \"KSC169\", \"KSZ049\"]. NULL means only the home county above, exactly "
                   "as before this field existed. See alert_coverage().",
    )
    nws_alerts_enabled = models.BooleanField(
        "NWS alerts", default=True,
        help_text="Off: NWS alerts are still polled and shown in Weather Setup Status, but nothing is announced, "
                  "reminded, beeped or sent as alert text. AMBER alerts have their own switch.")
    alert_confirmation_required = models.BooleanField(
        default=False,
        help_text="Set on a newly installed station: automatic alerts (spoken announcements, reminders, the "
                   "beep and alert text) stay off until an operator confirms the alert areas. An existing "
                   "station is upgraded with this off, so its alerts continue unchanged.",
    )
    alerts_confirmed_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When an operator confirmed the alert areas and turned automatic alerts on.",
    )
    timed_reminders_enabled = models.BooleanField(
        default=False,
        verbose_name="Timed alert reminders",
        help_text="For a station without Weather rotation slots: re-air a short reminder of the alerts in "
                   "effect as a WxAlert insert at the interval below. Off (the default) leaves reminders to "
                   "the station's Weather segments.",
    )
    timed_reminder_interval_minutes = models.PositiveIntegerField(
        default=30,
        validators=[MinValueValidator(10), MaxValueValidator(240)],
        verbose_name="Reminder interval (minutes)",
        help_text="Minimum time between the last alert that actually aired and the next timed reminder.",
    )
    critical_override_enabled = models.BooleanField(
        default=False,
        verbose_name="Critical hazards first",
        help_text="Announce alert types marked critical (for example a Tornado Warning) ahead of the home "
                   "county's other alerts, wherever in the alert areas they are. Off: the home county's "
                   "alerts always come first.",
    )
    alert_types_seeded = models.BooleanField(
        default=False,
        help_text="Set once the alert type list has been filled in from this station's earlier settings.",
    )
    nws_forecast_office = models.CharField(
        max_length=8, default="TOP",
        help_text="NWS forecast office code, e.g. TOP (Topeka).",
    )
    nws_forecast_grid_x = models.PositiveIntegerField(default=10)
    nws_forecast_grid_y = models.PositiveIntegerField(default=53)
    nws_cloud_stations = models.CharField(
        max_length=64, default="KCNK,KSLN",
        help_text="Comma-separated METAR station codes used to blend sky condition.",
    )

    # iWeather observations, station identity on the air, and products ------------------------------------------------
    observation_provider = models.CharField(
        max_length=16, blank=True, default="", choices=list(wx_observations.PROVIDERS.items()),
        verbose_name="Observation source",
        help_text="Where current conditions come from. A station without weather equipment can use an NWS "
                  "observation station or none: forecasts and alerts work either way.",
    )
    nws_observation_station = models.CharField(
        max_length=8, blank=True, default="", verbose_name="NWS observation station",
        help_text="Identifier of the NWS station whose reports are used, e.g. KSTJ: as the observation source, or as "
                  "the fallback below.",
    )
    observation_fallback_enabled = models.BooleanField(
        default=False, verbose_name="Use the NWS station while the gateway is silent",
        help_text="Only for a station whose observation source is its local gateway. When the gateway has had no usable "
                  "report for 15 minutes, the NWS observation station above is used until the gateway reports again.",
    )
    nws_contact_email = models.EmailField(
        blank=True, default="", verbose_name="NWS contact e-mail",
        help_text="Optional. Sent to api.weather.gov with every request, so that the NWS can write to the station "
                  "about its use of the service. Use a public station address. Blank sends only the program's name.",
    )
    spoken_station_name = models.CharField(
        max_length=100, blank=True, default="",
        help_text="The station's name as it is spoken. Blank leaves it out.",
    )
    spoken_frequency = models.CharField(
        max_length=60, blank=True, default="", verbose_name="Spoken frequency or identification",
        help_text="As it is spoken, in words, e.g. \"ninety-eight point five\". Blank leaves it out.",
    )
    spoken_locality = models.CharField(
        max_length=100, blank=True, default="", verbose_name="Locality",
        help_text="The place current conditions are given for: \"Currently in (locality) it's ...\". Blank says "
                  "\"Currently it's ...\".",
    )
    spoken_fallback_locality = models.CharField(
        max_length=100, blank=True, default="", verbose_name="Locality of the fallback station",
        help_text="The place of the NWS station that stands in for the gateway, e.g. \"Salina\": \"Currently in Salina "
                  "it's ...\". Blank says \"at a nearby weather station\".",
    )
    time_of_day_greeting = models.BooleanField(
        default=False,
        help_text="Begin forecasts with \"Good morning.\", \"Good afternoon.\" or \"Good evening.\" The greeting is "
                  "chosen when the forecast is recorded, which may be up to three hours before it airs.",
    )
    forecast_intro = models.CharField(
        max_length=300, blank=True, default="", verbose_name="Forecast introduction",
        help_text="Said before the weather. Blank for none.",
    )
    forecast_signoff = models.CharField(
        max_length=300, blank=True, default="",
        help_text="Said last. Blank uses the standard one: \"For (station name) (frequency), (announcer's signoff)\".",
    )
    forecast_include_conditions = models.BooleanField(
        default=True, verbose_name="Current conditions in the three-day forecast",
        help_text="Begin the three-day forecast with the current conditions when there are any.",
    )
    forecast_music_bed_enabled = models.BooleanField(
        "Forecast music bed", default=False,
        help_text="Play music under the current conditions and one-day forecast (WxObs) and the three-day forecast "
                  "(WxForecast). Nothing else gets a bed.")
    forecast_music_bed_path = models.CharField(
        "Music bed file", max_length=500, blank=True, default="",
        help_text="One audio file of at least 10 seconds, shared by both forecasts. A shorter file than the "
                  "forecast is repeated with a crossfade.")
    forecast_music_bed_gain_db = models.FloatField(
        "Music bed gain (dB)", default=-13.0, validators=[MinValueValidator(-40.0), MaxValueValidator(6.0)],
        help_text="0 is the file's own level; negative is quieter. -40 to 6.")
    rbds_weather_mode = models.CharField(
        "Weather RadioText", max_length=8, choices=RBDS_WEATHER_MODE_CHOICES, default="off",
        help_text="Off and Existing separate messages send nothing from here. Combined sends current conditions, "
                  "and eligible alerts in their place while there are any, through an RBDS RT Rotation Message "
                  "whose Source Type is iWeather. Nothing in RBDS changes until you add that message.")
    rbds_amber_enabled = models.BooleanField(
        "AMBER-family alerts on RadioText", default=False,
        help_text="Also send AMBER, Blue and Missing Person alerts in the combined RadioText. Needs the AMBER "
                  "master switch on; spoken AMBER announcements do not depend on this.")
    temperature_product_enabled = models.BooleanField(
        null=True, default=None, verbose_name="Current temperature",
        help_text="The short temperature announcement (category WxTemp).",
    )
    conditions_product_enabled = models.BooleanField(
        null=True, default=None, verbose_name="Current conditions and one-day forecast",
        help_text="Category WxObs.",
    )
    forecast_product_enabled = models.BooleanField(
        null=True, default=None, verbose_name="Three-day forecast",
        help_text="Category WxForecast.",
    )
    identity_seeded = models.BooleanField(
        default=False,
        help_text="Set once the spoken identity has been filled in from this station's earlier fixed wording.",
    )

    voice_schedule = models.JSONField(
        default=list,
        help_text='List of [persona_slot, start_hour, end_hour] triples, local time, '
                   '0-23, end inclusive. A range may wrap past midnight (start > end) '
                   'and every hour must be covered exactly once. Slot keys are arbitrary '
                   'Weather Voice Persona identifiers. Example: '
                   '[["morning_host",5,11],["default",12,4]]',
    )

    notify_email = models.EmailField(
        blank=True, default="",
        help_text="Address for weather-pipeline failure notifications. Blank disables.",
    )

    alert_sound_enabled = models.BooleanField(
        default=True,
        help_text="Master switch for the watch/warning alert beep. Off overrides "
                   "everything below -- no beep plays regardless of active alert "
                   "status. Separate from the WxAlert spoken-statement pipeline, "
                   "which is unaffected by this switch.",
    )
    alert_sound_cart = models.ForeignKey(
        "library.FXCart",
        null=True, blank=True, on_delete=models.SET_NULL,
        related_name="weather_alert_configs",
        verbose_name="Alert FX Cart",
        help_text="The FX Cart fired while a qualifying watch/warning remains "
                   "active. Playback travels through IsadoraAir's normal FX/"
                   "program bus (same path as any other cart fire), so it's "
                   "present on air and in studio/remote-DJ monitoring -- not a "
                   "separate weather-only audio path. The cart's own filepath, "
                   "gain, and retrigger mode apply as usual; nothing here "
                   "overrides them. Blank/deleted cart disables the beep, same "
                   "as leaving alert_sound_enabled off.",
    )
    alert_sound_interval_seconds = models.PositiveIntegerField(
        default=600,
        help_text="How often the beep replays while a watch/warning remains active, "
                   "in seconds. Re-read fresh every check -- no restart needed.",
    )
    alert_sound_trigger_events = models.JSONField(
        null=True,
        default=_default_alert_sound_trigger_events,
        help_text="NWS event names (e.g. \"Tornado Warning\") that activate the "
                   "repeating Alert Beep FX Cart -- case-insensitive substring match "
                   "against the NWS event name, matching current production behavior. "
                   "This does NOT control generated spoken Weather or AMBER alert "
                   "statements (see WxAlert/wx_alert.mp3 readiness in Weather Setup "
                   "Status for those) -- it governs only the repeating sonar/ping FX "
                   "Cart selected above. An empty list means no NWS event ever "
                   "triggers the beep. Nullable so the protected updater's schema "
                   "classifier can add this column automatically (a non-null AddField "
                   "must have a simple scalar default, which a JSON list can never "
                   "be) -- see normalize_alert_sound_trigger_events() below, which "
                   "treats a stored NULL as exactly these same four legacy defaults, "
                   "never as malformed or as an operator's explicit empty choice.",
    )

    class Meta:
        verbose_name = "Weather Configuration"
        verbose_name_plural = "Weather Configuration"

    def __str__(self):
        return "Weather Configuration"

    def alert_coverage(self):
        """``(codes, source, problems)``: the areas NWS alerts are monitored for, the home county first -- the one
        interpretation of nws_alert_areas/nws_alert_zone used by the bridge, admin and diagnostics."""
        return nws_counties.resolve_coverage(self.nws_alert_areas, self.nws_alert_zone)

    @property
    def alerts_enabled(self):
        """NWS alerts are announced: the operator has not turned them off, and the areas are not waiting for a new
        station's confirmation."""
        return self.nws_alerts_enabled and not self.alert_areas_unconfirmed

    @property
    def alert_areas_unconfirmed(self):
        return self.alert_confirmation_required and self.alerts_confirmed_at is None

    def spoken_identity(self):
        """The settings spoken wording is built from (isadoraair/wx_announcement.py)."""
        return {name: getattr(self, name) for name in
                ("spoken_station_name", "spoken_frequency", "spoken_locality", "spoken_fallback_locality",
                 "time_of_day_greeting", "forecast_intro", "forecast_signoff", "forecast_include_conditions")}

    def clean(self):
        super().clean()
        self._normalize_alert_areas()
        self.clean_iweather()

    def clean_iweather(self):
        errors = {}
        fallback = self.observation_fallback_enabled and self.observation_provider == wx_observations.GW3000
        if self.observation_fallback_enabled and self.observation_provider == wx_observations.UNSELECTED:
            errors["observation_fallback_enabled"] = "Choose the local gateway as the observation source first."
        if fallback or self.observation_provider == wx_observations.NWS or self.nws_observation_station:
            code, problem = wx_observations.normalize_station_id(self.nws_observation_station)
            self.nws_observation_station = code or self.nws_observation_station
            if problem:
                errors["nws_observation_station"] = problem
        if self.nws_contact_email and wx_station_config.user_agent(self.nws_contact_email) == wx_station_config.PRODUCT:
            errors["nws_contact_email"] = "Use a plain e-mail address: letters, digits and . _ + - only."
        identity = self.spoken_identity()
        for name in ("spoken_station_name", "spoken_frequency", "spoken_locality", "spoken_fallback_locality"):
            if not identity[name].isprintable() or any(c in identity[name] for c in "{}<>"):
                errors[name] = "Use plain words, without braces or markup."
        for name in ("forecast_intro", "forecast_signoff"):
            problems = wx_announcement.problems(identity[name], identity)
            if problems:
                errors[name] = problems
        if errors:
            raise ValidationError(errors)

    def _normalize_alert_areas(self):
        """Validate an explicit area list and keep nws_alert_zone as its first entry, the home county, so software
        that only knows the single code still watches the home county."""
        if self.nws_alert_areas is None:
            return
        codes, problems = nws_counties.validate_areas(self.nws_alert_areas)
        if problems:
            raise ValidationError(problems)          # not keyed by field: admin edits it through other fields
        self.nws_alert_areas = codes
        self.nws_alert_zone = codes[0]

    def save(self, *args, **kwargs):
        self.pk = 1
        # Enforced here too: scripts and shells do not run full_clean().
        area_fields = {"nws_alert_areas", "nws_alert_zone"}
        update_fields = kwargs.get("update_fields")
        if self.nws_alert_areas is not None and (
            update_fields is None or area_fields & set(update_fields)
        ):
            self._normalize_alert_areas()
            if update_fields is not None:
                kwargs["update_fields"] = set(update_fields) | area_fields
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        # Only a genuinely new singleton receives the neutral starter
        # persona/schedule. Existing stations are returned byte-for-byte as
        # configured -- in particular, legacy day/night slots are never
        # renamed, rewritten, or "repaired" here.
        with transaction.atomic():
            # A new station starts from the starter alert area (the model default) with automatic alerts
            # off until an operator confirms its own areas; see alerts_enabled.
            obj, created = cls.objects.get_or_create(
                pk=1,
                defaults={"voice_schedule": [["default", 0, 23]], "alert_confirmation_required": True,
                          # Nothing is switched on, and no other station's name is spoken, until it is chosen.
                          "observation_provider": wx_observations.NONE, "identity_seeded": True,
                          "temperature_product_enabled": False, "conditions_product_enabled": False,
                          "forecast_product_enabled": False},
            )
            if created:
                WeatherVoicePersona.objects.get_or_create(
                    slot="default",
                    defaults={
                        "display_name": "Default announcer",
                        "tts_voice": None,
                    },
                )
            return obj


class WeatherVoicePersona(models.Model):
    """Feature-owned persona and schedule-slot mapping above shared TTS."""

    slot = models.SlugField(
        max_length=64,
        unique=True,
        help_text="Arbitrary stable key referenced by WeatherConfig.voice_schedule, such as default or morning_host.",
    )
    tts_voice = models.ForeignKey(
        "tts.StationTTSVoice",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="weather_personas",
        help_text="Logical station voice. Blank is a safe unconfigured state.",
    )
    display_name = models.CharField(
        max_length=100,
        blank=True,
        default="",
        help_text="Feature-facing short persona name; never passed to a TTS provider.",
    )
    full_name = models.CharField(
        max_length=150,
        blank=True,
        default="",
        help_text="Listener-facing full persona name; never passed to a TTS provider.",
    )
    signoff = models.TextField(
        blank=True,
        default="",
        help_text="Weather-specific wording; never passed into TTS voice resolution.",
    )

    class Meta:
        ordering = ["slot"]
        verbose_name = "Weather Voice Persona"
        verbose_name_plural = "Weather Voice Personas"

    def __str__(self):
        return self.slot


class AmberAlertConfig(models.Model):
    """Singleton -- IPAWS OPEN configuration for AMBER (Child Abduction
    Emergency), Blue Alert (law-enforcement-officer down), and Missing
    and Endangered Persons alerts. FCC does NOT mandate these on a
    small-station license; radio stations carry them as a community-
    service voluntary broadcast. This config lets the operator opt in
    per event code, and filter to a specific area of interest so a
    Miami AMBER doesn't air on a Kansas station.

    Data flows through the same shape as the weather alert pipeline:

      IPAWS OPEN /rest/feed  (Atom summaries)
              -> filter by event code + statefips
              -> follow each entry's link for the full CAP 1.2 XML
              -> filter by SAME area code overlap
              -> fingerprint the surviving set
      change  -> synthesize with the scheduled logical station voice
              -> deliver + insert_urgent (analog to wx_alert.py)
      active  -> append text_core to the next scheduled forecast

    Signature verification is deliberately NOT implemented -- HTTPS to
    apps.fema.gov is the trust anchor, per operator decision. If that
    posture changes, wire in FEMA's IdenTrust cert bundle + XML DSig
    validation before the fingerprint check.
    """

    enabled = models.BooleanField(
        default=False,
        help_text=(
            "Master switch. When off, the pipeline never polls IPAWS "
            "and never speaks or inserts anything. Everything else in "
            "this form is inert while off. Off by default so a fresh "
            "install doesn't start airing AMBER Alerts before the "
            "operator has reviewed the terms and area filters."
        ),
    )

    ipaws_base_url = models.URLField(
        max_length=200,
        default="https://apps.fema.gov/IPAWSOPEN_EAS_SERVICE",
        help_text=(
            "IPAWS OPEN service root. The poller reads /rest/feed under "
            "this base for the Atom summary and /rest/eas/{id} for each "
            "full CAP message. Only change this if FEMA moves the "
            "endpoint or if you're pointing at a private mirror for "
            "testing."
        ),
    )

    event_codes = models.CharField(
        max_length=200,
        default=DEFAULT_AMBER_EVENT_CODES,
        help_text=(
            "Comma-separated CAP/SAME event codes to include. Defaults "
            "cover the three we care about: BLU (Blue Alert -- law "
            "enforcement officer down), CAE (Child Abduction Emergency "
            "-- AMBER), MEP (Missing and Endangered Persons)."
        ),
    )

    same_codes = models.CharField(
        max_length=500,
        default=DEFAULT_AMBER_SAME_CODES,
        help_text=(
            "Comma-separated 6-digit SAME area codes to include. First "
            "two digits are the state FIPS (Kansas = 20), last four "
            "are the county FIPS (000 for statewide). Defaults cover "
            "the eight KS counties in the KOGR-LP listening area plus "
            "020000 for state-scoped alerts."
        ),
    )

    poll_cadence_minutes = models.PositiveIntegerField(
        default=5,
        help_text=(
            "How often the poller checks the IPAWS feed. 5 minutes "
            "matches the general practice for voluntary broadcasters "
            "and stays under FEMA's rate ceiling. Lower is more "
            "responsive but more API load; higher risks delayed "
            "broadcast of a time-sensitive alert."
        ),
    )

    include_instruction_in_forecast = models.BooleanField(
        default=True,
        help_text=(
            "For AMBER-family alerts, the 'instruction' field is "
            "usually the tip-line phone number -- the whole point of "
            "the broadcast. Default ON means it's included in BOTH "
            "the urgent insert AND the forecast append (unlike weather "
            "safety instructions, which we drop from the forecast). "
            "Turn off if you want the forecast to summarize only."
        ),
    )

    class Meta:
        verbose_name = "AMBER Alert Configuration"
        verbose_name_plural = "AMBER Alert Configuration"

    def __str__(self):
        return f"AMBER Alert Configuration ({'enabled' if self.enabled else 'disabled'})"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @property
    def event_codes_set(self):
        return {c.strip().upper() for c in self.event_codes.split(",") if c.strip()}

    @property
    def same_codes_set(self):
        return {c.strip() for c in self.same_codes.split(",") if c.strip()}


class WeatherAlertType(models.Model):
    """One NWS alert type (event name) and what this station does with it.

    The list order is the announcement priority: within the home county first (unless a critical type elsewhere is
    put first by WeatherConfig.critical_override_enabled), then by position.  Filled in once from the station's
    earlier settings by ``weather.alert_types.seed``; an NWS type not in the list is handled by
    ``weather.alert_types.UNLISTED`` rules."""

    name = models.CharField(max_length=80, unique=True, help_text="The NWS event name, e.g. Tornado Warning.")
    position = models.PositiveIntegerField(default=0, db_index=True)
    announce = models.BooleanField(
        default=False, help_text="Speak the full alert as a WxAlert insert when it is issued or materially changes.")
    reminder = models.BooleanField(
        default=False, help_text="Mention the alert in short reminders (Weather segments, timed reminders) while it "
                                 "is in effect.")
    beep = models.BooleanField(
        default=False, help_text="Fire the Alert FX Cart repeatedly while the alert is in effect.")
    critical = models.BooleanField(
        default=False, help_text="With Critical hazards first on, announced ahead of the home county's other alerts.")
    radiotext = models.BooleanField(
        null=True, blank=True, default=None, verbose_name="RadioText",
        help_text="Show this alert in the combined RBDS RadioText. Default: Warnings that are announced or "
                  "reminded; yes or no overrides that for this type.")

    class Meta:
        ordering = ["position", "name"]
        verbose_name = "Weather Alert Type"
        verbose_name_plural = "Weather Alert Types"

    def __str__(self):
        return self.name
