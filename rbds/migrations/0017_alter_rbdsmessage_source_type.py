from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("rbds", "0016_rename_dynamic_ps_mode_4"),
    ]

    operations = [
        migrations.AlterField(
            model_name="rbdsmessage",
            name="source_type",
            field=models.CharField(choices=[("static", "Static text"), ("file", "Local file"), ("url", "URL"), ("wx", "iWeather (conditions and public alerts)")], default="static", help_text="Where this message's text comes from.", max_length=6),
        ),
    ]
