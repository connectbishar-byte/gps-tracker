from django.db import migrations


def again(apps, schema_editor):
    """Places were named after the nearest object only, often the road. Ask again for those without a place name."""
    apps.get_model("tracking", "Location").objects.filter(poi_name="").update(
        geocoded_utc=None, geocode_tries=0, next_geocode_utc=None)


class Migration(migrations.Migration):

    dependencies = [
        ("tracking", "0013_trips_and_visits"),
    ]

    operations = [
        migrations.RunPython(again, migrations.RunPython.noop),
    ]
