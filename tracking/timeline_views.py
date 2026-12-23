"""
Trips & visits (/trips/): the timeline of where each vehicle went, with a map beside it, the most visited places, and
places to pin and navigate to. The numbers come from tracking/timeline.py.

* /trips/                          the page (?device=ID&from=YYYY-MM-DD&to=YYYY-MM-DD)
* /trips/export.csv                the same trips and visits as CSV
* /api/v1/timeline/                trips and visits as JSON
* /api/v1/frequent-places/         most visited places
* /api/v1/locations/<id>/          PATCH {"name": "..."}: what a location is called, for every visit there (staff)
* /api/v1/locations/<id>/lookup/   POST: ask the map for the street and place name now, instead of waiting for the receiver
* /api/v1/locations/<id>/suggest/  POST: names to choose from, from the map and the AI (staff)
"""
from __future__ import annotations

import csv
import io

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.decorators import api_view
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from . import assistant, place_ai, places, scope, timeline
from .driverscore import parse_range
from .access import can
from .models import Device, Location, TimelineState, Visit


def _devices(get) -> list[int] | None:
    raw = (get.get("device") or "").strip()
    if not raw:
        return None
    if not raw.isdigit():
        raise Http404
    return [get_object_or_404(Device, pk=int(raw)).pk]


def _refresh(ids):
    """The receiver does this every minute; doing it here too shows what happened in the last seconds."""
    for pk in ids or []:
        try:
            with scope.use(None):  # the vehicle was checked; stops of other vehicles at the same place matter too
                timeline.update_device(pk)
        except Exception:  # noqa: BLE001 - show what is saved
            timeline.log.exception("timeline refresh failed for device %s", pk)


@login_required
def trips_page(request):
    return render(request, "tracking/trips.html", {
        "nav": "trips", "devices": Device.objects.order_by("name"), "today": timezone.localdate().isoformat()})


@api_view(["GET"])
def api_timeline(request):
    """Trips and visits between two dates (?from=&to=, YYYY-MM-DD, inclusive, max 92 days; ?device= for one vehicle)."""
    ids = _devices(request.query_params)
    _refresh(ids)
    d_from, d_to, start, end, err = parse_range(request.query_params)
    data = timeline.timeline(start, end, request.user, ids)
    behind = TimelineState.objects.filter(caught_up=False)
    return Response({"from": d_from.isoformat(), "to": d_to.isoformat(), "notice": err,
                     "building": (behind.filter(device_id__in=ids) if ids else behind).exists(), **data})


@api_view(["GET"])
def api_frequent(request):
    """Places by number of visits between two dates (same parameters as the timeline)."""
    ids = _devices(request.query_params)
    d_from, d_to, start, end, err = parse_range(request.query_params)
    return Response({"from": d_from.isoformat(), "to": d_to.isoformat(), "notice": err,
                     "places": timeline.frequent(start, end, request.user, ids)})


@api_view(["PATCH"])
def api_location(request, pk):
    """Rename a location for every visit there. An empty name goes back to the name on the map. Staff only."""
    if not can(request.user, "history.manage"):
        raise PermissionDenied("Only staff can rename a location.")
    loc = get_object_or_404(Location, pk=pk)
    name = request.data.get("name")
    if not isinstance(name, str) or len(name.strip()) > 120:
        raise ValidationError({"name": "Send a name of at most 120 characters."})
    loc.custom_name = name.strip()
    loc.save(update_fields=["custom_name"])
    return Response(timeline.loc_dict(loc, timeline.Names(request.user)))


@api_view(["POST"])
def api_lookup(request, pk):
    """Look up the street and place name of a location that has none yet. `error` says why the map gave no answer."""
    loc = get_object_or_404(Location, pk=pk)
    if scope.limited() and not Visit.objects.filter(location=loc).exists():
        raise Http404
    error = ""
    # At most once a minute per place, whoever is looking
    if loc.geocoded_utc is None and cache.add(f"geo:now:{pk}", 1, timeout=60):
        with scope.use(None):  # may merge two places, with everybody's visits
            loc = timeline.geocode_location(loc)
        error = "" if loc.geocoded_utc else places.last_error()
    return Response({**timeline.loc_dict(loc, timeline.Names(request.user)), "error": error})


@api_view(["POST"])
def api_suggest(request, pk):
    """Names this place may have, to choose from. Nothing is saved. Staff only."""
    if not can(request.user, "history.manage"):
        raise PermissionDenied("Only staff can rename a location.")
    loc = get_object_or_404(Location, pk=pk)
    if assistant.rate_limited(request.user):
        raise ValidationError({"detail": "Too many questions in a short time. Try again in a few minutes."})
    return Response(place_ai.suggest(loc))


def _cell(v):
    """Place names come from OpenStreetMap: don't let a spreadsheet run one as a formula."""
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t") else v


@login_required
def trips_csv(request):
    ids = _devices(request.GET)
    _refresh(ids)
    d_from, d_to, start, end, _ = parse_range(request.GET)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Type", "Vehicle", "Driver", "Start", "End", "Minutes", "Place / from", "To", "Address", "Km", "Max km/h", "Google Maps"])

    def when(iso):
        return parse_datetime(iso).strftime("%Y-%m-%d %I:%M %p") if iso else ""
    for i in timeline.timeline(start, end, request.user, ids, tracks=False, limit=20000)["items"]:
        head = [i["vehicle"], i["driver"], when(i["start"]), when(i["end"]), round(i["seconds"] / 60)]
        if i["type"] == "visit":
            p = i["place"]
            row = ["Idle at home" if p["home"] else "Visit", *head, p["name"], "", p["address"], "", "", p["maps_url"]]
        else:
            row = ["Trip", *head, i["from"], i["to"], "", i["km"], "" if i["max_kmh"] is None else i["max_kmh"], ""]
        w.writerow([_cell(c) for c in row])
    resp = HttpResponse("\ufeff" + buf.getvalue(), content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="trips-visits-{d_from}-{d_to}.csv"'
    return resp
