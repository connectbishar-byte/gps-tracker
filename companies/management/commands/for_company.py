"""
Run a management command in one company's database.

    python manage.py for_company acme register_device 356307042441013 "Truck 7"
    python manage.py for_company acme purge_data --dry-run
"""
import argparse

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

from companies import tenancy
from companies.models import Company


class Command(BaseCommand):
    help = "Run a management command in the database of one company."

    def add_arguments(self, parser):
        parser.add_argument("company", help="Company code")
        parser.add_argument("command")
        parser.add_argument("rest", nargs=argparse.REMAINDER)

    def handle(self, *args, **o):
        company = Company.objects.filter(slug=o["company"]).first()
        if company is None:
            raise CommandError(f"No company with code {o['company']!r}.")
        if o["command"] == "migrate":
            raise CommandError("Use `manage.py migrate`; it updates every company.")
        with tenancy.use(company):
            call_command(o["command"], *o["rest"])
