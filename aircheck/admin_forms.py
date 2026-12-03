"""The Aircheck configuration form's filesystem selections and duration slider."""

import json

from django import forms

from .manual import estimate, mounts
from .manual.config import (MAX_DURATION_STEP_MINUTES, MAX_MAX_DURATION_MINUTES, MIN_MAX_DURATION_MINUTES,
                            PRESET_BITRATES)
from .manual.configuration import native_rate
from .models import ManualAircheckConfig

SAME_AS_STAGING = "Same filesystem as staging"


class DurationSlider(forms.NumberInput):
    input_type = "range"

    class Media:
        js = ("aircheck/admin_max_duration.js",)


class ManualAircheckConfigForm(forms.ModelForm):
    staging_mount = forms.ChoiceField(label="Staging mount", required=False, initial="")
    destination_mount = forms.ChoiceField(label="Destination mount", required=False, initial="")

    class Meta:
        model = ManualAircheckConfig
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.offer_duration()
        if not {"staging_directory", "staging_mount", "destination", "destination_mount"} <= set(self.fields):
            return  # a view-only page renders the stored values
        table = mounts.discover()
        staging_directory = self.current("staging_directory")
        destination_directory = self.current("destination")
        holds_staging = table.holding(staging_directory)
        holds_destination = table.holding(destination_directory)
        self.offer("staging_mount", table, "Select a filesystem", holds_staging, "staging")
        self.offer("destination_mount", table, SAME_AS_STAGING, holds_destination, "destination")

        # Suggest only for a staging mount that has never been configured. It is
        # visible in the form and is stored only when the operator saves.
        if holds_staging and not self.is_bound and not self.instance.staging_mount:
            self.initial["staging_mount"] = holds_staging.identity
        self.fields["staging_mount"].help_text = self.hint(table, holds_staging, "staging")
        self.fields["destination_mount"].help_text = self.hint(table, holds_destination, "destination")
        if holds_staging and holds_destination and holds_staging != holds_destination:
            self.fields["destination_mount"].help_text += (
                " It is not on the staging directory's filesystem, so select it rather than "
                f"“{SAME_AS_STAGING}”.")

    def offer_duration(self):
        field = self.fields.get("max_duration_minutes")
        if field is None:
            return
        rate = native_rate()
        minutes, preset = self.current("max_duration_minutes"), self.current("preset")
        field.widget = DurationSlider(attrs={
            "min": MIN_MAX_DURATION_MINUTES, "max": MAX_MAX_DURATION_MINUTES, "step": MAX_DURATION_STEP_MINUTES,
            "data-bitrates": json.dumps({key.value: value for key, value in PRESET_BITRATES.items()}),
            "data-rate": rate or "",
        })
        # Readable without JavaScript; the script then keeps it current.
        field.help_text = estimate.describe(minutes, preset, rate)

    def current(self, name):
        if self.is_bound:
            return self.data.get(self.add_prefix(name), "")
        value = self.initial.get(name)
        return value if value is not None else self.fields[name].initial or ""

    def offer(self, name, table, blank, holding, role):
        choices = [("", blank)]
        saved = getattr(self.instance, name) or ""
        listed = {item.identity for item in table.filesystems}
        if saved and saved not in listed:
            # The stored identity stays selectable exactly as written. Nothing
            # is substituted for it, even for the same filesystem.
            match = table.matching(saved)
            choices.append((saved, f"{mounts.label(match)} · saved as {saved}" if match
                            else f"{saved} · configured, not currently available"))
        for item in table.filesystems:
            note = f" · holds the {role} directory" if item == holding else ""
            choices.append((item.identity, mounts.label(item) + note))
        self.fields[name].choices = choices

    @staticmethod
    def hint(table, holding, role):
        if table.problem:
            return table.problem
        if holding:
            return f"The {role} directory is on {holding.mount_point}."
        return f"No eligible mounted filesystem holds the {role} directory now."
