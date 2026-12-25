from django.db import migrations, models

import exhibition.models


class Migration(migrations.Migration):
    dependencies = [
        ("exhibition", "0046_exhibitionproduct_original_price"),
    ]

    operations = [
        migrations.AddField(
            model_name="exhibitionproduct",
            name="picture",
            field=models.ImageField(
                blank=True,
                max_length=255,
                null=True,
                upload_to=exhibition.models.exhibition_product_picture_path,
                verbose_name="Product picture",
            ),
        ),
    ]
