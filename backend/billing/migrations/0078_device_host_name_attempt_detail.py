from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0077_tetheringcase_mixed_os"),
    ]

    operations = [
        migrations.AddField(
            model_name="customerdevice",
            name="host_name",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="connectionattempt",
            name="detail",
            field=models.CharField(blank=True, default="", max_length=40),
        ),
    ]
