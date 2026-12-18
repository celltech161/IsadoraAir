from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("library", "0109_mediapublicationreceipt"),
    ]

    operations = [
        migrations.AddField(
            model_name="category",
            name="analysis_backend",
            field=models.CharField(
                blank=True, choices=[("legacy", "Legacy"), ("d4p", "D4-P")], default=None, max_length=8,
                null=True, verbose_name="Analysis backend",
                help_text="Override: the audio analysis used for tracks in this category -- guarded "
                          "publication, library synchronization, periodic analysis and Re-analyze. "
                          "Blank = the station-wide TRACK_ANALYSIS_BACKEND setting of the process doing "
                          "the analysis. Changing it re-analyzes nothing by itself; it applies to the "
                          "next analysis of each track. Weather categories are set to D4-P by their "
                          "first native Weather publication.",
            ),
        ),
    ]
