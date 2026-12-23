"""
One database per company.

The company of the current request (or tracker connection, or background job) is kept in a context variable. The
database router sends every query to that company's database; with no company set, queries go to the main database,
which is also the database of the main company. The companies table, the web sessions and the shared cache are always in
the main database, because they are needed before the company is known.

    with tenancy.use(company):          # everything inside reads and writes that company's database
        Device.objects.count()

Rules for new code:
* transactions: tenancy.atomic() / tenancy.on_commit(), never bare transaction.atomic() (that is the main database)
* threads: tenancy.thread(fn), because a plain Thread starts without the current company
* cache keys are separated per company automatically (cache_key below)
"""
from __future__ import annotations

import contextvars
import copy
import logging
import threading
from contextlib import contextmanager

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, connections, transaction

log = logging.getLogger("fleet.companies")
_current: contextvars.ContextVar = contextvars.ContextVar("fleet_company", default=None)
_register_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Current company
# ---------------------------------------------------------------------------
def current():
    """The current Company, or None when no company was chosen (main database)."""
    return _current.get()


def activate(company):
    if company is not None:
        alias_for(company)
    return _current.set(company)


def deactivate(token) -> None:
    _current.reset(token)


@contextmanager
def use(company):
    token = activate(company)
    try:
        yield company
    finally:
        _current.reset(token)


def is_host() -> bool:
    c = current()
    return c is None or c.is_host


def alias_for(company) -> str:
    """The Django database alias of a company; adds the connection settings the first time."""
    if company is None or company.is_host:
        return DEFAULT_DB_ALIAS
    alias = f"company_{company.slug}"
    if alias not in connections.settings:
        with _register_lock:
            cfg = copy.deepcopy(connections.settings[DEFAULT_DB_ALIAS])
            cfg["NAME"] = company.db_name
            cfg["TEST"] = {**cfg.get("TEST", {}), "NAME": None, "MIRROR": None}
            connections.settings[alias] = cfg
    return alias


def current_alias() -> str:
    return alias_for(current())


def forget(company) -> None:
    """Drop a company's connection settings (tests)."""
    alias = f"company_{company.slug}"
    if alias in connections.settings:
        connections[alias].close()
        del connections[alias]
        del connections.settings[alias]


# ---------------------------------------------------------------------------
# Helpers bound to the current company
# ---------------------------------------------------------------------------
def atomic():
    return transaction.atomic(using=current_alias())


def on_commit(fn) -> None:
    ctx = contextvars.copy_context()
    transaction.on_commit(lambda: ctx.copy().run(fn), using=current_alias())


def connection():
    return connections[current_alias()]


def thread(target, name: str = "") -> threading.Thread:
    """A daemon thread that works in the current company's database."""
    ctx = contextvars.copy_context()
    return threading.Thread(target=ctx.run, args=(target,), name=name or None, daemon=True)


def cache_key(key, key_prefix, version) -> str:
    """CACHES KEY_FUNCTION: companies never see each other's cached values (vehicle ids repeat between databases)."""
    c = current()
    company = "" if c is None or c.is_host else f"{c.slug}@"
    return f"{key_prefix}:{version}:{company}{key}"


# ---------------------------------------------------------------------------
# Companies
# ---------------------------------------------------------------------------
def host():
    from .models import Company
    return Company.objects.filter(is_host=True).first()


def ready_companies(include_inactive=True) -> list:
    """Every company whose database can be used, the main company first. Never empty: before the companies table has a row
    the list is [None], the main database."""
    from .models import Company
    qs = Company.objects.filter(status="ready").defer("login_image", "logo")
    if not include_inactive:
        qs = qs.filter(active=True)
    found = list(qs)
    return found if any(c.is_host for c in found) else [None, *found]


def each(fn, what="task") -> None:
    """Run fn() once for every company, in its database. A company that fails is logged and does not stop the others."""
    for company in ready_companies():
        with use(company):
            try:
                fn()
            except Exception:
                log.exception("%s failed for %s", what, company or "the main company")


def company_for_imei(imei: str):
    """(company, found, unsure): which company's tracker this is. unsure = a company database could not be asked."""
    from tracking.models import Device
    disabled = None
    unsure = False
    for company in ready_companies():
        with use(company):
            try:
                enabled = Device.unscoped.filter(imei=imei).values_list("enabled", flat=True).first()
            except Exception:
                log.exception("cannot look up a tracker in the database of %s", company)
                unsure = True
                continue
        if enabled:
            return company, True, False
        if enabled is False and disabled is None:
            disabled = (company,)
    if disabled:
        return disabled[0], True, unsure
    return None, False, unsure


def imei_taken_elsewhere(imei: str) -> bool:
    """Is this tracker registered with another company? One tracker can only send to one company."""
    here = current_alias()
    from tracking.models import Device
    for company in ready_companies():
        if alias_for(company) == here:
            continue
        with use(company):
            if Device.unscoped.filter(imei=imei).exists():
                return True
    return False


def main_database_name() -> str:
    return str(settings.DATABASES[DEFAULT_DB_ALIAS]["NAME"])
