from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("rbds", "0015_alter_rbdsconfig_dynamic_ps_mode"),
    ]

    operations = [
        migrations.AlterField(
            model_name="rbdsconfig",
            name="dynamic_ps_mode",
            field=models.PositiveSmallIntegerField(
                "Dynamic PS mode",
                choices=[
                    (0, "Mode 0 — Fixed 8-character cells (no scrolling)"),
                    (1, "Mode 1 — Scroll by 1 character"),
                    (2, "Mode 2 — Word-aligned scrolling"),
                    (3, "Mode 3 — Scroll by 1 character, blank spacing at start/end"),
                    (4, "Mode 4 — Word-aligned + scroll long words"),
                ],
                default=2,
                help_text=(
                    "Which frame-generation algorithm to apply to Dynamic PS Text. Only used "
                    "when PS Mode is Generated Rotating PS. Default is Mode 2 (word-aligned)."
                ),
            ),
        ),
    ]
