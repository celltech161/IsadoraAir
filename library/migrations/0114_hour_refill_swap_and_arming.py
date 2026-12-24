# Roadmap 2.27 final -- operator Swap and interrupted playback recovery as
# hour-refill causes, and the three-state installation setting.
#
# Additive (Update Center mechanical): the row's Swap baseline on LogItem
# (two nullable columns), the policy's default-Off capture_operator_swap
# and capture_interrupted_playback, its install_arming (default "legacy": a station keeps the arming its .env
# already gives it), the cause's nullable queue_swap_id, and two metadata-only
# AlterFields (cause_type choices, dry_run_only help text).
#
# Manual (each needs its own exact reviewed release authorization -- never
# pre-approved): the known-type CHECK is replaced by one that also admits
# the two new types, and two new CHECKs require each type's own fields.
# Existing rows satisfy both. No data is written or backfilled; nothing is
# enabled or armed.
#
# Reverse re-adds the five-type CHECK and is refused while any row of either
# new type exists. It never deletes evidence: stay forward, or restore the
# pre-migration backup. See docs/roadmap/2_27_GENERAL_AVAILABILITY.md.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('library', '0113_automatic_cue_out'),
    ]

    operations = [
        migrations.AddField(
            model_name='logitem',
            name='swap_original_track_id',
            field=models.BigIntegerField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name='logitem',
            name='swap_original_airtime_seconds',
            field=models.FloatField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name='hourrefillpolicy',
            name='capture_operator_swap',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='hourrefillpolicy',
            name='capture_interrupted_playback',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='hourrefillpolicy',
            name='install_arming',
            field=models.CharField(choices=[('legacy', "Follow legacy configuration (the station's .env file)"), ('allow', 'Allow installation'), ('disallow', 'Disallow installation')], default='legacy', help_text="Whether refill tracks may be written to a log. Allow and Disallow take effect at once and ignore the station's .env file. The master switch and Observation only still apply.", max_length=16, verbose_name='Installation'),
        ),
        migrations.AlterField(
            model_name='hourrefillpolicy',
            name='dry_run_only',
            field=models.BooleanField(default=True, help_text='While checked, the hour-refill runner only reports advisory proposals and never writes to a log.', verbose_name='Observation only (dry run)'),
        ),
        migrations.AddField(
            model_name='hourrefillcause',
            name='queue_swap_id',
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
        migrations.AlterField(
            model_name='hourrefillcause',
            name='cause_type',
            field=models.CharField(choices=[('request_substitution', 'Shorter web-request substitution'), ('operator_eject', 'Completed operator Eject'), ('start_next', 'Completed Start Next fade (r0121)'), ('automatic_skip', 'Automatic skip: scheduled media missing (r0121)'), ('media_failure', 'Media error ended a scheduled song (r0121)'), ('operator_swap', 'Operator Swap to a shorter song'), ('interrupted_playback_recovery', 'Interrupted song not resumed after an engine restart')], max_length=32),
        ),
        migrations.RemoveConstraint(
            model_name='hourrefillcause',
            name='hour_refill_cause_known_type',
        ),
        migrations.AddConstraint(
            model_name='hourrefillcause',
            constraint=models.CheckConstraint(condition=models.Q(('cause_type__in', ['request_substitution', 'operator_eject', 'start_next', 'automatic_skip', 'media_failure', 'operator_swap', 'interrupted_playback_recovery'])), name='hour_refill_cause_known_type'),
        ),
        migrations.AddConstraint(
            model_name='hourrefillcause',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('cause_type', 'operator_swap'), _negated=True), models.Q(('original_track_id_snapshot__isnull', False), ('queue_swap_id__isnull', False), ('replacement_effective_airtime_seconds__isnull', False), ('replacement_track_id_snapshot__isnull', False), models.Q(('queue_swap_id', ''), _negated=True)), _connector='OR'), name='hour_refill_cause_operator_swap_fields'),
        ),
        migrations.AddConstraint(
            model_name='hourrefillcause',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('cause_type', 'interrupted_playback_recovery'), _negated=True), models.Q(('failure_phase', 'post_air'), ('failure_position_seconds__isnull', False), ('original_track_id_snapshot__isnull', False), models.Q(('failure_reason', ''), _negated=True)), _connector='OR'), name='hour_refill_cause_interrupted_fields'),
        ),
    ]
