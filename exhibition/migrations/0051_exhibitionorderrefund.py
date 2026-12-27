import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    # Preserve the migration identity for databases that already applied the refund migration.
    replaces = [("exhibition", "0050_exhibitionorderrefund")]
    dependencies = [
        ("exhibition", "0050_exhibition_general_and_currency"),
    ]

    operations = [
        migrations.CreateModel(
            name="ExhibitionOrderRefund",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("request_id", models.UUIDField(default=uuid.uuid4, editable=False)),
                ("amount", models.DecimalField(decimal_places=2, max_digits=13, verbose_name="Amount")),
                ("currency", models.CharField(max_length=10, verbose_name="Currency")),
                (
                    "state",
                    models.CharField(
                        choices=[("pending", "Pending"), ("done", "Done"), ("cancelled", "Cancelled"), ("failed", "Failed")],
                        default="pending",
                        max_length=16,
                        verbose_name="Status",
                    ),
                ),
                (
                    "method",
                    models.CharField(
                        choices=[("manual", "Manual refund"), ("stripe", "Refund to original payment method (Stripe)")],
                        default="manual",
                        max_length=16,
                    ),
                ),
                ("provider_refund_id", models.CharField(blank=True, max_length=255)),
                ("provider_started_at", models.DateTimeField(blank=True, null=True)),
                ("original_provider", models.CharField(blank=True, max_length=255)),
                ("original_payment_reference", models.CharField(blank=True, max_length=255)),
                ("reference", models.CharField(blank=True, max_length=255, verbose_name="Refund reference")),
                ("comment", models.TextField(blank=True, verbose_name="Refund reason")),
                ("created", models.DateTimeField(auto_now_add=True, verbose_name="Created")),
                ("execution_date", models.DateTimeField(blank=True, null=True, verbose_name="Completed")),
                ("cancel_order", models.BooleanField(default=False)),
                (
                    "order",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="refunds",
                        to="exhibition.exhibitionorder",
                    ),
                ),
            ],
            options={
                "verbose_name": "Exhibition order refund",
                "verbose_name_plural": "Exhibition order refunds",
                "ordering": ("created", "pk"),
                "constraints": [
                    models.UniqueConstraint(
                        fields=("order", "request_id"), name="exhibition_refund_request_unique_per_order"
                    ),
                    models.CheckConstraint(condition=models.Q(("amount__gt", 0)), name="exhibition_refund_amount_positive"),
                ],
            },
        ),
    ]
