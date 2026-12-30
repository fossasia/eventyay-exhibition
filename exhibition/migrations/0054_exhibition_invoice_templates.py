from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("exhibition", "0053_exhibition_invoice_settings")]

    operations = [
        migrations.CreateModel(
            name="ExhibitionInvoiceTemplate",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=190, verbose_name="Template name")),
                ("is_default", models.BooleanField(default=False, verbose_name="Default template")),
                ("configuration", models.JSONField(blank=True, default=dict)),
                ("created", models.DateTimeField(auto_now_add=True)),
                ("updated", models.DateTimeField(auto_now=True)),
                ("event", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="exhibition_invoice_templates", to="base.event")),
            ],
            options={"ordering": ("name", "pk")},
        ),
        migrations.AddConstraint(model_name="exhibitioninvoicetemplate", constraint=models.UniqueConstraint(fields=("event", "name"), name="exhibition_invoice_template_name_unique")),
        migrations.AddConstraint(model_name="exhibitioninvoicetemplate", constraint=models.UniqueConstraint(condition=models.Q(is_default=True), fields=("event",), name="exhibition_invoice_template_one_default")),
    ]
