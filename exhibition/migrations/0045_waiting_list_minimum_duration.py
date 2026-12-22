from django.core.validators import MinValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("exhibition", "0044_exhibitionproduct_allow_waitinglist_and_more"),
    ]

    operations = [
        migrations.AlterField(
            model_name="exhibitorsettings",
            name="waiting_list_hours",
            field=models.PositiveIntegerField(
                db_default=48,
                default=48,
                help_text="Number of hours a waiting-list invite stays valid after it is sent (at least one hour).",
                validators=[MinValueValidator(1)],
                verbose_name="Waiting list reservation duration",
            ),
        ),
    ]
