from django.db import migrations, models

import exhibition.models


class Migration(migrations.Migration):
    dependencies = [
        ("exhibition", "0047_exhibitionproduct_picture"),
    ]

    operations = [
        migrations.AddField(
            model_name="exhibitorsettings", name="sales_channels",
            field=models.JSONField(default=exhibition.models.default_exhibition_sales_channels),
        ),
        migrations.AddField(
            model_name="exhibitorsettings", name="presale_start",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="exhibitorsettings", name="presale_end",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="exhibitorsettings", name="presale_start_show_date",
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name="exhibitorsettings", name="show_products_outside_presale_period",
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name="exhibitorsettings", name="redirect_to_checkout_directly",
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name="exhibitorsettings", name="general_settings_configured",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="exhibitorsettings", name="general_metadata",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
