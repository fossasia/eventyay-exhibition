"""Release the stored banner requirement so the new optional default takes effect.

The banner field used to be locked as required, and normalization wrote that forced value
back to ``request_field_settings`` whenever an organizer saved the exhibition fields page.
No organizer ever chose it, so clear it rather than leave those events demanding a banner.
"""

from django.db import migrations, transaction


def relax_stored_banner_requirement(apps, schema_editor):
    """Clear the flag row by row, each locked, so an organizer saving at the same moment is not overwritten.

    Only rows that store the flag are read, one at a time, rather than every event's settings at once.
    """
    ExhibitorSettings = apps.get_model("exhibition", "ExhibitorSettings")
    flagged = ExhibitorSettings.objects.filter(request_field_settings__banner__required=True)
    for pk in flagged.values_list("pk", flat=True).iterator():
        with transaction.atomic():
            settings = ExhibitorSettings.objects.select_for_update().filter(pk=pk).first()
            banner = (settings.request_field_settings or {}).get("banner") if settings else None
            if not isinstance(banner, dict) or not banner.get("required"):
                continue
            banner["required"] = False
            settings.save(update_fields=["request_field_settings"])


class Migration(migrations.Migration):
    dependencies = [
        ("exhibition", "0040_exhibitionproduct_require_approval"),
    ]

    operations = [
        migrations.RunPython(relax_stored_banner_requirement, migrations.RunPython.noop),
    ]
