"""
Django's migrate, followed by the same for every company database, so a normal deploy
(`python manage.py migrate`) updates all of them.
"""
from django.core.management.commands.migrate import Command as MigrateCommand
from django.db import DEFAULT_DB_ALIAS, connections


class Command(MigrateCommand):
    def handle(self, *args, **options):
        super().handle(*args, **options)
        if (options["database"] != DEFAULT_DB_ALIAS or options.get("app_label") or options.get("plan")
                or options.get("check_unapplied") or options.get("fake")):
            return
        from companies import provision
        from companies.models import Company
        if Company._meta.db_table not in connections[DEFAULT_DB_ALIAS].introspection.table_names():
            return
        if not Company.objects.filter(is_host=False).exists():
            return
        self.stdout.write("Company databases:")
        problems = provision.migrate_all(self.stdout)
        if problems:
            self.stderr.write(self.style.ERROR(
                "Not updated: " + ", ".join(problems) + ". Users of these companies cannot sign in until it is fixed; "
                "see the Companies page."))
