"""Release the stored banner requirement so the new optional default takes effect.

The banner field used to be locked as required, and normalization wrote that forced value
back to ``request_field_settings`` whenever an organizer saved the exhibition fields page.
No organizer ever chose it, so clear it rather than leave those events demanding a banner.
"""

from django.db import migrations


def relax_stored_banner_requirement(apps, schema_editor):
    ExhibitorSettings = apps.get_model("exhibition", "ExhibitorSettings")
    updated = []
    for settings in ExhibitorSettings.objects.all():
        stored = settings.request_field_settings
        if not isinstance(stored, dict):
            continue
        banner = stored.get("banner")
        if not isinstance(banner, dict) or not banner.get("required"):
            continue
        banner["required"] = False
        settings.request_field_settings = stored
        updated.append(settings)
    if updated:
        ExhibitorSettings.objects.bulk_update(updated, ["request_field_settings"])


class Migration(migrations.Migration):
    dependencies = [
        ("exhibition", "0040_exhibitionproduct_require_approval"),
    ]

    operations = [
        migrations.RunPython(relax_stored_banner_requirement, migrations.RunPython.noop),
    ]
