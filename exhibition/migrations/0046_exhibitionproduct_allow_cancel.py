from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("exhibition", "0045_exhibitionproduct_free_price"),
    ]

    operations = [
        migrations.AddField(
            model_name="exhibitionproduct",
            name="allow_cancel",
            field=models.BooleanField(
                default=True,
                verbose_name="Allow product to be canceled or changed",
                help_text=(
                    "If this is unchecked, orders containing this product cannot be canceled by buyers, "
                    "but organizers can still cancel them."
                ),
            ),
        ),
    ]
