"""
Creating a company's database: CREATE DATABASE, all migrations, the built-in roles and the first administrator.
Every step can be repeated, so "Try again" on the Companies page continues after the cause of a failure is fixed.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.db import DEFAULT_DB_ALIAS, close_old_connections, connections
from django.utils import timezone

from . import tenancy
from .models import Company

log = logging.getLogger("fleet.companies")
_SAFE = re.compile(r"^[A-Za-z0-9_\-]{1,120}$")


class ProvisionError(Exception):
    """A failure with a message for the person who creates the company."""


def database_name(slug: str) -> str:
    main = tenancy.main_database_name()
    if connections[DEFAULT_DB_ALIAS].vendor == "sqlite":
        folder = Path(getattr(settings, "FLEET_COMPANY_SQLITE_DIR", "") or Path(main).parent / "companies")
        return str(folder / f"{slug}.sqlite3")
    return f"{main}_{slug.replace('-', '_')}"


def mssql_permission_help(name: str, user: str) -> str:
    return ("The database login may not create databases. Run this once on SQL Server as an administrator (sa), then "
            f"press Try again:\n\nALTER SERVER ROLE dbcreator ADD MEMBER [{user}];\n\n"
            "Or create only this database yourself:\n\n"
            f"CREATE DATABASE [{name}];\nGO\nUSE [{name}];\nCREATE USER [{user}] FOR LOGIN [{user}];\n"
            f"ALTER ROLE db_owner ADD MEMBER [{user}];")


def create_database(company: Company) -> None:
    conn = connections[DEFAULT_DB_ALIAS]
    name = company.db_name
    if conn.vendor == "sqlite":
        Path(name).parent.mkdir(parents=True, exist_ok=True)
        return
    if not _SAFE.match(name):
        raise ProvisionError(f"“{name}” cannot be used as a database name.")
    if conn.vendor == "microsoft":
        with conn.cursor() as cur:
            cur.execute("SELECT DB_ID(%s)", [name])
            if cur.fetchone()[0] is None:
                try:
                    cur.execute(f"CREATE DATABASE [{name}]")
                except Exception as exc:
                    if "permission denied" in str(exc).lower():
                        raise ProvisionError(mssql_permission_help(name, settings.DATABASES[DEFAULT_DB_ALIAS]["USER"])) from exc
                    raise
                # Readers (web pages) and the tracker receiver don't block each other
                cur.execute(f"ALTER DATABASE [{name}] SET READ_COMMITTED_SNAPSHOT ON WITH ROLLBACK IMMEDIATE")
            else:
                cur.execute("SELECT HAS_DBACCESS(%s)", [name])
                if not cur.fetchone()[0]:
                    raise ProvisionError(mssql_permission_help(name, settings.DATABASES[DEFAULT_DB_ALIAS]["USER"]))
    elif conn.vendor == "postgresql":
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", [name])
            if not cur.fetchone():
                cur.execute(f'CREATE DATABASE "{name}"')
    else:
        with conn.cursor() as cur:
            cur.execute(f"CREATE DATABASE IF NOT EXISTS `{name}` CHARACTER SET utf8mb4")


def migrate(company: Company, verbosity: int = 0) -> None:
    """Bring one company's database up to the current version of the software."""
    alias = tenancy.alias_for(company)
    with tenancy.use(company):
        call_command("migrate", database=alias, interactive=False, verbosity=verbosity)


def _create_first_admin(company: Company) -> None:
    from django.contrib.auth import get_user_model

    from tracking import access
    from tracking.models import UserProfile
    fa = company.first_admin or {}
    if not fa.get("username"):
        return
    with tenancy.use(company):
        user, created = get_user_model().objects.get_or_create(username=fa["username"], defaults={
            "password": fa["password"], "first_name": fa.get("name", "")[:150], "email": fa.get("email", "")})
        UserProfile.objects.update_or_create(user=user, defaults={
            "role": access.admin_role(), "all_vehicles": True, "must_change_password": created})


def _status(company: Company, status: str, detail: str = "") -> None:
    company.status, company.status_detail, company.status_utc = status, detail, timezone.now()
    fields = ["status", "status_detail", "status_utc"]
    if status == "ready":
        company.first_admin = {}
        fields.append("first_admin")
    company.save(update_fields=fields)


def provision(company: Company) -> bool:
    try:
        create_database(company)
        migrate(company)
        _create_first_admin(company)
    except ProvisionError as exc:
        _status(company, "failed", str(exc))
        return False
    except Exception as exc:  # noqa: BLE001 - shown on the Companies page
        log.exception("could not set up the database of %s", company)
        _status(company, "failed", f"{type(exc).__name__}: {exc}"[:2000])
        return False
    _status(company, "ready")
    log.info("company %s is ready (%s)", company.slug, company.db_name)
    return True


def start(company: Company) -> None:
    """Provision in the background: creating all tables takes longer than a web request may."""
    _status(company, "creating")
    if getattr(settings, "FLEET_PROVISION_SYNC", False):  # tests
        provision(company)
        return

    def run():
        try:
            with tenancy.use(None):
                provision(company)
        finally:
            close_old_connections()
    tenancy.thread(run, "company-setup").start()


def migrate_all(stdout=None) -> list[str]:
    """After an update: migrate every company database. A company that fails is marked and does not stop the rest."""
    problems = []
    for company in Company.objects.filter(is_host=False, status__in=("ready", "failed")).exclude(db_name=""):
        if company.first_admin:
            continue  # its first set-up never finished; "Try again" on the Companies page does that
        try:
            migrate(company)
        except Exception as exc:  # noqa: BLE001
            log.exception("migrating %s failed", company.slug)
            _status(company, "failed", f"Update failed: {type(exc).__name__}: {exc}"[:2000])
            problems.append(company.slug)
            if stdout:
                stdout.write(f"  {company.slug}: FAILED - {exc}")
            continue
        if company.status != "ready":
            _status(company, "ready")
        if stdout:
            stdout.write(f"  {company.slug}: OK")
    return problems
