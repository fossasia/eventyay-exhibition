from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("base", "0001_initial"),
        ("exhibition", "0045_exhibitionproduct_free_price"),
    ]

    operations = [
        migrations.AddField(
            model_name="exhibitionproduct",
            name="tax_rule",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.RESTRICT,
                related_name="exhibition_products",
                to="base.taxrule",
                verbose_name="Sales tax",
                help_text="Only standard tax rules without reverse charge or custom country rules are supported.",
            ),
        ),
        migrations.AddField(
            model_name="exhibitionorderposition",
            name="tax_rate",
            field=models.DecimalField(decimal_places=2, default=0, max_digits=10),
        ),
        migrations.AddField(
            model_name="exhibitionorderposition",
            name="tax_value",
            field=models.DecimalField(decimal_places=2, default=0, max_digits=13),
        ),
        migrations.AddField(
            model_name="exhibitionorderposition",
            name="tax_name",
            field=models.CharField(blank=True, default="", max_length=190),
        ),
    ]
