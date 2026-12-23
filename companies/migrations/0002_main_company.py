from django.conf import settings
from django.db import migrations


def create(apps, schema_editor):
    """The company that already uses this installation: it keeps the main database."""
    Company = apps.get_model("companies", "Company")
    if not Company.objects.using(schema_editor.connection.alias).filter(is_host=True).exists():
        Company.objects.using(schema_editor.connection.alias).create(
            slug=settings.FLEET_MAIN_COMPANY_CODE, name=settings.FLEET_MAIN_COMPANY_NAME, is_host=True, status="ready")


class Migration(migrations.Migration):
    dependencies = [("companies", "0001_companies")]
    operations = [migrations.RunPython(create, migrations.RunPython.noop)]
