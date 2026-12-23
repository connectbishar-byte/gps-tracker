"""Which company does this username and password belong to?"""
from __future__ import annotations

from django.contrib.auth import authenticate, get_user_model

from . import tenancy
from .models import Company

MAX_TRIES = 10  # companies whose password check is tried when a username exists in many of them


class SignInError(Exception):
    code = ""


class WhichCompany(SignInError):
    """The username and password fit more than one company."""
    code = "company"


INVALID = "Invalid username or password."


def company_by_code(code: str):
    c = Company.objects.filter(slug=(code or "").strip().lower()).first()
    return c if c and c.usable else None


def find(request, username: str, password: str, code: str = "", prefer: str = "") -> tuple:
    """(company, user), or SignInError with a message for the visitor. Without a code every company is searched, so
    people normally don't need to know theirs."""
    username = (username or "").strip()
    if (code or "").strip():
        company = company_by_code(code)
        if company is None:
            raise SignInError("Unknown company code, username or password.")
        with tenancy.use(company):
            user = authenticate(request, username=username, password=password)
        if user is None:
            raise SignInError(INVALID)
        return company, user

    User = get_user_model()
    having = []
    for company in tenancy.ready_companies(include_inactive=False):
        with tenancy.use(company):
            try:
                if User.objects.filter(username=username).exists():
                    having.append(company)
            except Exception:
                tenancy.log.exception("sign-in: database of %s not reachable", company)
    having.sort(key=lambda c: getattr(c, "slug", "") != prefer)  # the company of the last sign-in on this device first
    matches = []
    for company in having[:MAX_TRIES] or [None]:  # nobody: still spend the time of a password check
        with tenancy.use(company):
            user = authenticate(request, username=username, password=password)
        if user is not None:
            matches.append((company, user))
            if prefer and getattr(company, "slug", "") == prefer:
                break
    if not matches:
        raise SignInError(INVALID)
    if len(matches) > 1:
        raise WhichCompany("This username exists in more than one company. Enter your company code as well.")
    return matches[0]
