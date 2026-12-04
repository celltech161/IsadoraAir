"""2.1-B Release B: recording rules, occurrences and coverage.

Additive only: three CreateModel operations (the rule's check constraint is
declared with its table, not as a separate AddConstraint), no change to an
existing table and no data migration. Requires library 0104 (program provenance), which the coordinator
reads. Recorder versions without Release B ignore these tables.
"""

import django.core.validators
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('aircheck', '0005_manualaircheckconfig_max_duration_minutes'),
        ('library', '0104_program_provenance'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='RecordingRule',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('uuid', models.UUIDField(editable=False, unique=True)),
                ('kind', models.CharField(choices=[('occurrence', 'Specific occurrence'), ('weekly', 'Weekly position'), ('rotation', 'Every airing of a Rotation'), ('playlist', 'Every airing of a Playlist'), ('clock', 'Clock window'), ('date', 'Whole date (exclusion)')], max_length=12)),
                ('action', models.CharField(choices=[('record', 'Record'), ('skip', 'Do not record')], default='record', max_length=8)),
                ('mode', models.CharField(choices=[('program', 'Follow program (actual air)'), ('clock', 'Follow clock')], default='program', max_length=8)),
                ('date', models.DateField(blank=True, null=True)),
                ('weekday', models.PositiveSmallIntegerField(blank=True, null=True, validators=[django.core.validators.MaxValueValidator(6)])),
                ('start_minute', models.PositiveSmallIntegerField(blank=True, help_text='Local minute of the day of the program position.', null=True, validators=[django.core.validators.MaxValueValidator(1439)])),
                ('clock_start', models.TimeField(blank=True, null=True)),
                ('clock_end', models.TimeField(blank=True, null=True)),
                ('weekdays', models.JSONField(blank=True, default=list)),
                ('label', models.CharField(blank=True, max_length=60)),
                ('library', models.CharField(choices=[('inherit', 'Use station setting'), ('on', 'Add to Library'), ('off', 'Do not add to Library')], default='inherit', max_length=8)),
                ('enabled', models.BooleanField(default=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('parent', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='exceptions', to='aircheck.recordingrule')),
                ('playlist', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='recording_rules', to='library.playlist')),
                ('rotation', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='recording_rules', to='library.rotation')),
            ],
            options={
                'ordering': ['kind', 'date', 'weekday', 'start_minute', 'id'],
                'constraints': [models.CheckConstraint(condition=models.Q(('playlist__isnull', False), ('rotation__isnull', False), _negated=True), name='aircheck_rule_one_content')],
            },
        ),
        migrations.CreateModel(
            name='RecordingOccurrence',
            fields=[
                ('id', models.UUIDField(editable=False, primary_key=True, serialize=False)),
                ('key', models.CharField(max_length=160, unique=True)),
                ('mode', models.CharField(choices=[('program', 'Follow program (actual air)'), ('clock', 'Follow clock')], max_length=8)),
                ('content_kind', models.CharField(blank=True, max_length=8)),
                ('content_id', models.BigIntegerField(null=True)),
                ('label', models.CharField(max_length=160)),
                ('provenance', models.CharField(default='log', max_length=16)),
                ('nominal_start', models.DateTimeField(db_index=True)),
                ('nominal_end', models.DateTimeField()),
                ('pre_roll', models.PositiveSmallIntegerField(default=0)),
                ('post_roll', models.PositiveSmallIntegerField(default=0)),
                ('rule_ids', models.JSONField(default=list)),
                ('library', models.CharField(default='inherit', max_length=8)),
                ('state', models.CharField(choices=[('scheduled', 'Scheduled'), ('waiting', 'Waiting for air'), ('active', 'Recording'), ('ending', 'Ending'), ('completed', 'Completed'), ('partial', 'Partial'), ('missed', 'Missed'), ('cancelled', 'Cancelled'), ('failed', 'Failed'), ('superseded', 'Schedule changed')], db_index=True, default='scheduled', max_length=12)),
                ('actual_start', models.DateTimeField(null=True)),
                ('actual_end', models.DateTimeField(null=True)),
                ('evidence', models.JSONField(default=dict)),
                ('outcome', models.JSONField(default=dict)),
                ('attempts', models.PositiveSmallIntegerField(default=0)),
                ('retry_after', models.DateTimeField(null=True)),
                ('cancelled_at', models.DateTimeField(null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('cancelled_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('rule', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='aircheck.recordingrule')),
            ],
            options={
                'ordering': ['nominal_start', 'key'],
            },
        ),
        migrations.CreateModel(
            name='RecordingCoverage',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('role', models.CharField(choices=[('opened', 'Opened'), ('associated', 'Combined'), ('manual', 'Manual recording')], max_length=12)),
                ('start_command', models.UUIDField(null=True, unique=True)),
                ('stop_command', models.UUIDField(null=True, unique=True)),
                ('requested', models.JSONField(default=dict)),
                ('begun_at', models.DateTimeField()),
                ('ended_at', models.DateTimeField(null=True)),
                ('end_reason', models.CharField(blank=True, max_length=64)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('recording', models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, related_name='coverage', to='aircheck.manualrecording')),
                ('occurrence', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='coverage', to='aircheck.recordingoccurrence')),
            ],
            options={
                'ordering': ['begun_at', 'id'],
                'constraints': [models.UniqueConstraint(condition=models.Q(('recording__isnull', False)), fields=('occurrence', 'recording'), name='aircheck_coverage_once_per_recording')],
            },
        ),
    ]
