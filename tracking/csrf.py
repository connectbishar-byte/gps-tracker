"""Friendly handling of CSRF failures (Django's default is a bare "CSRF verification failed" page).

On phones this mostly happens when a stale sign-in page is submitted: the browser restored the page
from its back/forward cache or a reopened tab after the CSRF token had rotated (every sign-in and
sign-out rotates it), or the cookie was cleared. Instead of a dead end we send the person back to a
fresh copy of the page, which carries a new token, and log the real reason for the server logs.
"""
from __future__ import annotations

import logging

from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme

log = logging.getLogger("tracking.csrf")


def csrf_failure(request, reason=""):
    log.warning("CSRF failure on %s %s: %s (ua=%s)", request.method, request.path, reason,
                request.META.get("HTTP_USER_AGENT", "")[:200])

    accept = request.META.get("HTTP_ACCEPT", "")
    if request.path.startswith("/api/") or request.headers.get("x-requested-with") == "XMLHttpRequest" \
            or ("application/json" in accept and "text/html" not in accept):
        return JsonResponse({"detail": "CSRF check failed. Reload the page and try again.",
                             "reason": reason}, status=403)

    login_url = reverse("login")
    if request.path.startswith(login_url) or request.path == reverse("logout"):
        if request.path != reverse("logout"):
            login_url = request.path
            messages.warning(request, "The sign-in page had expired. Please sign in again.")
        target = login_url
        nxt = request.POST.get("next") or request.GET.get("next")
        if nxt and url_has_allowed_host_and_scheme(nxt, {request.get_host()}, require_https=request.is_secure()):
            target += "?next=" + nxt
        # A signed-in user is sent on by the login view itself (redirect_authenticated_user).
        return redirect(target)

    return render(request, "tracking/csrf_failure.html", {"reason": reason}, status=403)
