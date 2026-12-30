import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('exhibition', '0048_exhibitionproduct_min_max_per_order'),
    ]

    operations = [
        migrations.AddField(
            model_name='exhibitionorderposition',
            name='organization',
            field=models.ForeignKey(blank=True, help_text='The profile this booth belongs to. Only booths have one of their own.', null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='exhibition_order_positions', to='exhibition.exhibitorinfo', verbose_name='Organization'),
        ),
    ]
