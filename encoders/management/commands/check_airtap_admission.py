"""Read-only station readiness check for the 1.26-A shared capture gate."""

from django.core.management.base import BaseCommand, CommandError

from encoders.services import source_admission
from encoders.services.encoder_manager import DEFAULT_INPUT_DEVICE
from hardware.models import AudioPipeline


class Command(BaseCommand):
    help = ("Report whether the encoder manager would launch a reader of the shared airtap capture now. "
            "Reads ALSA configuration and /proc only; opens no audio device and changes nothing.")

    def handle(self, *args, **options):
        rate = AudioPipeline.objects.filter(pk=1).values_list("sample_rate", flat=True).first()
        if rate is None:
            raise CommandError("No station audio pipeline is configured.")
        guard = source_admission.AirtapAdmission(DEFAULT_INPUT_DEVICE, lambda: rate)
        admission = guard.check()
        self.stdout.write(f"input: {DEFAULT_INPUT_DEVICE}")
        self.stdout.write(f"configured native rate: {rate}")
        self.stdout.write(f"verdict: {admission.state}")
        if admission.reason:
            self.stdout.write(f"reason: {admission.reason}")
        if admission.state == source_admission.READY:
            self.stdout.write(f"capture device: {admission.node}")
            self.stdout.write("producer: " + " ".join(
                f"{key}={admission.producer.get(key)}" for key in ("state", "format", "rate", "channels")))
        if admission.state == source_admission.DEFER:
            raise CommandError("The encoder manager would not launch this group now.")
