"""
Reports (/reports/): one page, one date range, filters for category and vehicle, and Excel / CSV / print for each report.

A report is a function that gets a Q (period, vehicles) and returns a Table. Vehicle limits of the signed-in user apply by
themselves (tracking/scope.py). To add a report: write the function and list it in REPORTS.
"""
from __future__ import annotations

import csv
import io
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Sum
from django.shortcuts import render
from django.utils import timezone

from companies import tenancy

from . import access, fleet, maintenance, scope, timeline
from .driverscore import _download, _range_ctx
from .models import (AlertEvent, AlertRule, AuditLog, AVLRecord, Device, DriverAssignment, GeofenceEvent, Incident, IOValue,
                     Job, Role, TripLog, VehicleCategory)
from .places import google_maps_url
from .xlsx import Cell, Sheet, workbook

SCREEN_ROWS = 1000
EXPORT_ROWS = 50000
IGNITION = 239


@dataclass
class Q:
    d_from: date
    d_to: date
    start: datetime
    end: datetime
    vehicles: list
    user: object
    vehicle: object = None  # the one vehicle that was picked, if any
    limit: int = SCREEN_ROWS
    category: str = ""


@dataclass
class Table:
    head: list
    rows: list
    facts: list = field(default_factory=list)  # [(label, value)] above the table
    total: list | None = None
    note: str = ""


@dataclass(frozen=True)
class Link:
    url: str
    text: str = "Map"

    def __str__(self):
        return self.url


def _when(t) -> str:
    return timezone.localtime(t).strftime("%Y-%m-%d %H:%M") if t else ""


def _clock(t) -> str:
    return timezone.localtime(t).strftime("%H:%M") if t else ""


def _dur(seconds) -> str:
    """Hours and minutes, h:mm."""
    m = round((seconds or 0) / 60)
    return f"{m // 60}:{m % 60:02d}"


def _category(v) -> str:
    return v.category.name if v.category_id else ""


class _Drivers:
    def __init__(self, q: Q):
        self.by = defaultdict(list)
        for a in (DriverAssignment.objects.filter(device__in=q.vehicles, start_utc__lt=q.end).exclude(end_utc__lt=q.start)
                  .select_related("driver").order_by("-start_utc")):
            self.by[a.device_id].append(a)

    def at(self, device_id, t) -> str:
        d = fleet.driver_at(self.by[device_id], t)
        return d.name if d else ""


def _trips(q: Q):
    return (TripLog.objects.filter(device__in=q.vehicles, start_utc__gte=q.start, start_utc__lt=q.end).defer("track")
            .select_related("device__category", "from_visit__location", "to_visit__location").order_by("device__name", "start_utc"))


def _speed(t: TripLog):
    """Top speed, or blank when the tracker sent nothing on the way."""
    hours = (t.end_utc - t.start_utc).total_seconds() / 3600
    return "" if hours > 0 and t.max_speed_kmh < t.distance_km / hours / 2 else t.max_speed_kmh


# ---------------------------------------------------------------------------
# Vehicle tracking
# ---------------------------------------------------------------------------
def tracking(q: Q) -> Table:
    names, drivers = timeline.Names(), _Drivers(q)

    def place(visit):
        return names.name(visit.location) if visit and visit.location else ""
    rows, km, driving, stopped, top, used = [], 0.0, 0.0, 0.0, 0, set()
    for t in _trips(q)[:EXPORT_ROWS]:
        secs = (t.end_utc - t.start_utc).total_seconds()
        stop = t.to_visit
        stay = ((stop.departed_utc or timezone.now()) - stop.arrived_utc).total_seconds() if stop else 0
        speed = _speed(t)
        km, driving, stopped = km + t.distance_km, driving + secs, stopped + stay
        top = max(top, speed or 0)
        used.add(t.device_id)
        end = stop or None
        rows.append([t.device.name, t.device.plate, _category(t.device), drivers.at(t.device_id, t.start_utc),
                     timezone.localtime(t.start_utc).strftime("%Y-%m-%d"), _clock(t.start_utc), place(t.from_visit),
                     "on the way" if t.ongoing else _clock(t.end_utc), place(t.to_visit), round(t.distance_km, 1), _dur(secs),
                     round(t.distance_km / (secs / 3600)) if secs >= 60 else "", speed, _dur(stay) if stop else "",
                     Link(google_maps_url(end.latitude, end.longitude)) if end else ""])
    return Table(["Vehicle", "Plate", "Category", "Driver", "Date", "Start", "From", "End", "To", "km", "Driving (h:mm)",
                  "Avg km/h", "Max km/h", "Stopped there (h:mm)", "Destination"], rows,
                 [("Vehicles that drove", f"{len(used)} of {len(q.vehicles)}"), ("Trips", len(rows)), ("Distance", f"{km:,.1f} km"),
                  ("Driving", f"{_dur(driving)} h"), ("Stopped at destinations", f"{_dur(stopped)} h"), ("Top speed", f"{top} km/h")],
                 ["Total", "", "", "", "", "", "", "", "", round(km, 1), _dur(driving), "", top or "", _dur(stopped), ""] if rows else None)


def daily(q: Q) -> Table:
    days: dict = {}
    for t in _trips(q):
        key = (t.device.name.lower(), t.device_id, timezone.localtime(t.start_utc).date())
        d = days.setdefault(key, {"v": t.device, "first": t.start_utc, "last": t.end_utc, "n": 0, "km": 0.0, "s": 0.0, "top": 0})
        d["last"] = max(d["last"], t.end_utc)
        d["n"] += 1
        d["km"] += t.distance_km
        d["s"] += (t.end_utc - t.start_utc).total_seconds()
        d["top"] = max(d["top"], _speed(t) or 0)
    speeding: dict = defaultdict(int)
    for dev, ts in AlertEvent.objects.filter(device__in=q.vehicles, kind="overspeed", timestamp_utc__gte=q.start,
                                             timestamp_utc__lt=q.end).values_list("device_id", "timestamp_utc"):
        speeding[(dev, timezone.localtime(ts).date())] += 1
    rows = []
    for (_, dev, day), d in sorted(days.items(), key=lambda kv: kv[0]):
        span = (d["last"] - d["first"]).total_seconds()
        rows.append([d["v"].name, d["v"].plate, _category(d["v"]), day.isoformat(), _clock(d["first"]), _clock(d["last"]), d["n"],
                     round(d["km"], 1), _dur(d["s"]), _dur(max(0, span - d["s"])), d["top"] or "", speeding.get((dev, day), 0)])
    km = sum(r[7] for r in rows)
    return Table(["Vehicle", "Plate", "Category", "Date", "First start", "Last stop", "Trips", "km", "Driving (h:mm)",
                  "Stopped between trips (h:mm)", "Max km/h", "Over-speed alerts"], rows,
                 [("Vehicle days", len(rows)), ("Distance", f"{km:,.1f} km"),
                  ("Average per vehicle day", f"{km / len(rows):,.1f} km" if rows else "—")])


def stops(q: Q) -> Table:
    names, drivers, now = timeline.Names(), _Drivers(q), timezone.now()
    qs = timeline.visits_between(q.start, q.end, [v.pk for v in q.vehicles]).select_related("device__category", "location")
    rows, total = [], 0.0
    for v in qs.order_by("device__name", "arrived_utc")[:EXPORT_ROWS]:
        s = ((v.departed_utc or now) - v.arrived_utc).total_seconds()
        total += s
        rows.append([v.device.name, v.device.plate, _category(v.device), drivers.at(v.device_id, v.arrived_utc),
                     names.name(v.location), v.location.address, _when(v.arrived_utc), _when(v.departed_utc) or "still there", _dur(s),
                     Link(google_maps_url(v.latitude, v.longitude))])
    return Table(["Vehicle", "Plate", "Category", "Driver", "Place", "Address", "Arrived", "Left", "Stayed (h:mm)", "Position"],
                 rows, [("Stops", len(rows)), ("Total time stopped", f"{_dur(total)} h")])


def positions(q: Q) -> Table:
    head = ["Time", "Latitude", "Longitude", "Speed km/h", "Heading °", "Altitude m", "Satellites", "GPS", "Ignition", "Position"]
    if q.vehicle is None:
        return Table(head, [], note="Pick one vehicle above to list its positions.")
    qs = AVLRecord.objects.filter(device=q.vehicle, timestamp_utc__gte=q.start, timestamp_utc__lt=q.end)
    count = qs.count()
    recs = list(qs.order_by("timestamp_utc", "id")[:q.limit])
    ign = {}
    if recs:
        ign = dict(IOValue.objects.filter(device=q.vehicle, avl_id=IGNITION, timestamp_utc__gte=recs[0].timestamp_utc,
                                          timestamp_utc__lte=recs[-1].timestamp_utc).values_list("record_id", "value"))
    rows = []
    for r in recs:
        on = ign.get(r.pk)
        rows.append([timezone.localtime(r.timestamp_utc).strftime("%Y-%m-%d %H:%M:%S"), round(r.latitude, 6), round(r.longitude, 6),
                     r.speed, r.angle, r.altitude, r.satellites, "OK" if r.valid_fix else "no fix",
                     "" if on is None else ("on" if on else "off"),
                     Link(google_maps_url(r.latitude, r.longitude)) if r.valid_fix else ""])
    note = ""
    if count > len(rows):
        note = f"Showing the first {len(rows):,} of {count:,} positions." + (" Excel and CSV hold more." if q.limit < EXPORT_ROWS else
                                                                               " Choose a shorter period for the rest.")
    return Table(head, rows, [("Vehicle", q.vehicle.name), ("Positions", f"{count:,}")], note=note)


# ---------------------------------------------------------------------------
# Fleet
# ---------------------------------------------------------------------------
def categories(q: Q) -> Table:
    sums = {r["device_id"]: r for r in TripLog.objects.filter(device__in=q.vehicles, start_utc__gte=q.start, start_utc__lt=q.end)
            .order_by().values("device_id").annotate(n=Count("id"), km=Sum("distance_km"), s=Sum("moving_s"))}
    fresh = timezone.now() - timedelta(seconds=settings.FLEET["STALE_AFTER_SECONDS"])
    groups: dict = {}
    for v in q.vehicles:
        g = groups.setdefault(_category(v), {"n": 0, "online": 0, "used": 0, "trips": 0, "km": 0.0, "s": 0})
        g["n"] += 1
        g["online"] += bool(v.last_packet_utc and v.last_packet_utc >= fresh)
        r = sums.get(v.pk)
        if r:
            g["used"] += 1
            g["trips"] += r["n"]
            g["km"] += r["km"] or 0
            g["s"] += r["s"] or 0
    if not q.vehicle:
        chosen = {_category(v) for v in q.vehicles}
        for c in VehicleCategory.objects.values_list("name", flat=True):
            if c not in chosen and not q.category:
                groups[c] = {"n": 0, "online": 0, "used": 0, "trips": 0, "km": 0.0, "s": 0}
    rows = [[name or "No category", g["n"], g["online"], g["used"], g["trips"], round(g["km"], 1), _dur(g["s"]),
             round(g["km"] / g["n"], 1) if g["n"] else 0] for name, g in sorted(groups.items(), key=lambda kv: (kv[0] == "", kv[0].lower()))]
    return Table(["Category", "Vehicles", "Online now", "Drove in period", "Trips", "km", "Moving (h:mm)", "km per vehicle"], rows,
                 total=["Total", *(sum(r[i] for r in rows) for i in range(1, 5)), round(sum(r[5] for r in rows), 1),
                        _dur(sum(g["s"] for g in groups.values())), ""] if rows else None)


def _figures(kind):
    def run(q: Q) -> Table:
        head, rows = maintenance.report_data(kind, q.start, q.end, q.d_from, q.d_to, q.vehicles)
        return Table(head, rows)
    return run


# ---------------------------------------------------------------------------
# Safety and jobs
# ---------------------------------------------------------------------------
def alerts(q: Q) -> Table:
    kinds = dict(AlertRule.KINDS)
    qs = AlertEvent.objects.filter(device__in=q.vehicles, timestamp_utc__gte=q.start, timestamp_utc__lt=q.end).select_related("device")
    rows = [[_when(e.timestamp_utc), e.device.name, e.device.plate, e.rule_name, kinds.get(e.kind, e.kind), e.speed, e.status, e.text,
             Link(google_maps_url(e.latitude, e.longitude)) if e.latitude is not None else ""] for e in qs[:EXPORT_ROWS]]
    return Table(["Time", "Vehicle", "Plate", "Rule", "What", "Speed km/h", "Message", "Text", "Position"], rows, [("Alerts", len(rows))])


def geofences(q: Q) -> Table:
    qs = (GeofenceEvent.objects.filter(device__in=q.vehicles, timestamp_utc__gte=q.start, timestamp_utc__lt=q.end)
          .select_related("device").order_by("device__name", "timestamp_utc"))
    rows, came = [], {}
    for e in qs[:EXPORT_ROWS]:
        key, inside = (e.device_id, e.geofence_name), ""
        if e.kind == "enter":
            came[key] = e.timestamp_utc
        elif key in came:
            inside = _dur((e.timestamp_utc - came.pop(key)).total_seconds())
        rows.append([e.device.name, e.device.plate, e.geofence_name, e.get_kind_display(), _when(e.timestamp_utc), inside, e.speed,
                     e.get_alert_status_display()])
    return Table(["Vehicle", "Plate", "Zone", "What", "Time", "Time inside (h:mm)", "Speed km/h", "WhatsApp"], rows, [("Crossings", len(rows))])


def incidents(q: Q) -> Table:
    qs = Incident.objects.filter(device__in=q.vehicles, timestamp_utc__gte=q.start, timestamp_utc__lt=q.end).select_related("device", "driver")
    rows = [[_when(i.timestamp_utc), i.device.name, i.driver.name if i.driver else "", i.title, i.get_severity_display(),
             i.get_status_display(), i.occurrences, i.acknowledged_by,
             round((i.acknowledged_utc - i.opened_utc).total_seconds() / 60) if i.acknowledged_utc else "", i.closed_by,
             _when(i.closed_utc), i.get_resolution_display() if i.resolution else ""] for i in qs[:EXPORT_ROWS]]
    return Table(["Time", "Vehicle", "Driver", "Incident", "Severity", "Status", "Times", "Acknowledged by", "After (min)", "Closed by",
                  "Closed", "Resolution"], rows, [("Incidents", len(rows))])


def jobs(q: Q) -> Table:
    ids = {v.pk for v in q.vehicles}
    rows = [[j.reference, _when(j.created_utc), j.customer_name, j.pickup_address, j.dropoff_address, j.device.name if j.device else "",
             j.driver.name if j.driver else "", j.get_status_display(), _when(j.due_by), _when(j.finished_utc),
             "" if not (j.due_by and j.finished_utc and j.status == "delivered") else ("yes" if j.finished_utc <= j.due_by else "late"),
             j.pod_name]
            for j in Job.objects.filter(created_utc__gte=q.start, created_utc__lt=q.end).select_related("device", "driver")[:EXPORT_ROWS]
            if j.device_id is None or j.device_id in ids]
    return Table(["Job", "Created", "Customer", "Pickup", "Delivery", "Vehicle", "Driver", "Status", "Due", "Finished", "On time",
                  "Received by"], rows, [("Jobs", len(rows)), ("Delivered", sum(r[7] == "Delivered" for r in rows)),
                                         ("Late", sum(r[10] == "late" for r in rows))])


# ---------------------------------------------------------------------------
# Users and access
# ---------------------------------------------------------------------------
def _users():
    return list(get_user_model().objects.order_by("username"))


def users(q: Q) -> Table:
    from .users import access_text
    rows = []
    for u in _users():
        p = access.profile_of(u)
        rows.append([u.username, u.get_full_name(), u.email, p.phone if p else "", access.role_name(u), access_text(u),
                     "yes" if u.is_active else "no", _when(u.last_login) or "never", _when(u.date_joined), p.created_by if p else ""])
    return Table(["Username", "Name", "Email", "Phone", "Role", "Vehicle access", "Can sign in", "Last sign-in", "Created", "Created by"],
                 rows, [("Users", len(rows)), ("Can sign in", sum(r[6] == "yes" for r in rows))])


def permissions(q: Q) -> Table:
    roles = list(Role.objects.annotate(n=Count("profiles")))
    have = {r.pk: access.ALL if r.is_admin else set(r.permissions) for r in roles}
    rows = [[section, label, *("yes" if key in have[r.pk] else "" for r in roles)]
            for section, items in access.PERMISSIONS for key, label in items]
    return Table(["Section", "Permission", *(f"{r.name} ({r.n} user{'' if r.n == 1 else 's'})" for r in roles)], rows)


def vehicle_access(q: Q) -> Table:
    seen_by = defaultdict(list)
    for u in _users():
        if not u.is_active:
            continue
        with scope.use(access.scope_for(u)):
            for pk in Device.objects.values_list("pk", flat=True):
                seen_by[pk].append(f"{u.username} ({access.role_name(u)})")
    rows = [[v.name, v.plate, _category(v), len(seen_by[v.pk]), ", ".join(seen_by[v.pk])] for v in q.vehicles]
    return Table(["Vehicle", "Plate", "Category", "Users", "Who can see it"], rows, [("Vehicles", len(rows))])


def activity(q: Q) -> Table:
    rows = [[timezone.localtime(a.created_utc).strftime("%Y-%m-%d %H:%M:%S"), a.user, a.get_kind_display(), a.what, a.detail, a.ip]
            for a in AuditLog.objects.filter(created_utc__gte=q.start, created_utc__lt=q.end)[:EXPORT_ROWS]]
    return Table(["Time", "User", "Action", "What", "Details", "IP address"], rows,
                 [("Sign-ins", sum(r[2] == "Signed in" for r in rows)), ("Failed sign-ins", sum(r[2] == "Failed sign-in" for r in rows)),
                  ("Changes", sum(r[2] in ("Created", "Changed", "Deleted") for r in rows))])


def companies(q: Q) -> Table:
    from companies.models import Company
    from companies.views import company_stats
    rows = []
    for c in Company.objects.defer("login_image", "logo"):
        s = company_stats(c)
        trips = {"n": 0, "km": 0}
        if s and "error" not in s:
            with tenancy.use(c):
                trips = TripLog.objects.filter(start_utc__gte=q.start, start_utc__lt=q.end).order_by().aggregate(n=Count("id"), km=Sum("distance_km"))
        rows.append([c.name, c.slug, "Suspended" if not c.active else c.get_status_display(), s.get("users", ""), s.get("vehicles", ""),
                     s.get("online", ""), trips["n"], round(trips["km"] or 0, 1), _when(s.get("last")), _when(c.created_utc),
                     c.contact_name, c.contact_phone, c.contact_email])
    return Table(["Company", "Code", "Status", "Users", "Vehicles", "Online now", "Trips", "km", "Last data", "Added", "Contact", "Phone",
                  "Email"], rows, [("Companies", len(rows))])


# key: (section, label, permission besides reports.view, function, uses the vehicle filters)
REPORTS = {
    "tracking": ("Vehicle tracking", "Vehicle tracking (every trip)", "", tracking, True),
    "daily": ("Vehicle tracking", "Daily summary per vehicle", "", daily, True),
    "stops": ("Vehicle tracking", "Stops and visits", "", stops, True),
    "positions": ("Vehicle tracking", "Position log of one vehicle", "", positions, True),
    "categories": ("Fleet", "Vehicle categories", "", categories, True),
    "utilization": ("Fleet", "Utilization, mileage and idle time", "", _figures("utilization"), True),
    "trips": ("Fleet", "Trips with driver score", "", _figures("trips"), True),
    "costs": ("Fleet", "Costs", "maintenance.view", _figures("costs"), True),
    "maintenance": ("Fleet", "Maintenance", "maintenance.view", _figures("maintenance"), True),
    "availability": ("Fleet", "Device availability", "", _figures("availability"), True),
    "jobs": ("Fleet", "Dispatch jobs", "dispatch.view", jobs, True),
    "alerts": ("Safety", "Alerts", "alerts.view", alerts, True),
    "geofences": ("Safety", "Geofence crossings", "geofences.view", geofences, True),
    "incidents": ("Safety", "Incidents", "incidents.view", incidents, True),
    "users": ("Users and access", "Users", "audit.view", users, False),
    "permissions": ("Users and access", "Roles and permissions", "audit.view", permissions, False),
    "access": ("Users and access", "Who can see which vehicle", "audit.view", vehicle_access, True),
    "activity": ("Users and access", "Sign-ins and changes", "audit.view", activity, False),
    "companies": ("Companies", "Companies", "companies", companies, False),
}


NOW = {"users", "permissions", "access"}  # show how things are now, so they have no dates


def allowed(user) -> dict:
    return {k: r for k, r in REPORTS.items()
            if not r[2] or (access.is_platform_owner(user) if r[2] == "companies" else access.can(user, r[2]))}


def _plain(v):
    """For a spreadsheet: text that starts like a formula must stay text."""
    if isinstance(v, Link):
        return v.url
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t"):
        return "'" + v
    return v


def to_csv(title, t: Table) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([_plain(title)])
    w.writerow(t.head)
    for r in [*t.rows, *([t.total] if t.total else [])]:
        w.writerow([_plain(c) for c in r])
    return "\ufeff" + buf.getvalue()


def to_xlsx(title, label, t: Table) -> bytes:
    rows = [[Cell(title, "title")], *([Cell(k, "bold"), str(v)] for k, v in t.facts), [], [Cell(h, "head") for h in t.head]]
    freeze = len(rows)
    for r in t.rows:
        rows.append([c.url if isinstance(c, Link) else (float(c) if hasattr(c, "as_tuple") else c) for c in r])
    if t.total:
        rows.append([Cell(c, "bold") for c in t.total])
    widths = [min(48, max(len(str(h)) + 2, *(len(str(r[i])) + 2 for r in t.rows[:300]), 10)) if t.rows else len(str(h)) + 4
              for i, h in enumerate(t.head)]
    return workbook([Sheet(label, rows, widths=widths, freeze=freeze)])


@login_required
def reports_page(request):
    d_from, d_to, start, end, rctx = _range_ctx(request)
    mine = allowed(request.user)
    kind = request.GET.get("report", "tracking")
    if kind not in mine:
        kind = "tracking"
    _section, label, _perm, fn, by_vehicle = REPORTS[kind]
    everything = list(Device.objects.exclude(model="SIMULATOR").select_related("category").order_by("name"))
    cat, veh = request.GET.get("category", ""), request.GET.get("vehicle", "")
    vehicles, vehicle, category = everything, None, None
    if by_vehicle:
        if cat == "none":
            vehicles = [v for v in vehicles if not v.category_id]
        elif cat.isdigit():
            category = VehicleCategory.objects.filter(pk=cat).first()
            vehicles = [v for v in vehicles if str(v.category_id) == cat]
        if veh.isdigit():
            vehicle = next((v for v in vehicles if str(v.pk) == veh), None)
            vehicles = [vehicle] if vehicle else vehicles
    fmt = request.GET.get("format")
    q = Q(d_from, d_to, start, end, vehicles, request.user, vehicle, EXPORT_ROWS if fmt in ("csv", "xlsx") else SCREEN_ROWS, cat)

    t = fn(q)
    parts = [label]
    if by_vehicle and (vehicle or category):
        parts.append(vehicle.name if vehicle else category.name)
    today = timezone.localdate()
    dated = kind not in NOW
    period = f"{d_from:%d %b %Y} to {d_to:%d %b %Y}" if dated else f"{today:%d %b %Y}"
    title = f"{' · '.join(parts)} · {period}"
    name = f"{kind}-{d_from:%Y%m%d}-{d_to:%Y%m%d}" if dated else f"{kind}-{today:%Y%m%d}"
    if fmt == "csv":
        return _download(to_csv(title, t), "csv", name)
    if fmt == "xlsx":
        return _download(to_xlsx(title, label, t), "xlsx", name)
    sections: dict = {}
    for k, r in mine.items():
        sections.setdefault(r[0], []).append((k, r[1]))
    keep = f"category={cat if cat.isdigit() or cat == 'none' else ''}&vehicle={vehicle.pk if vehicle else ''}"
    return render(request, "tracking/reports.html", {
        "nav": "reports", "sections": list(sections.items()), "kind": kind, "kind_label": label, "period": period, "dated": dated, "t": t,
        "rows": [[(c, c.url if isinstance(c, Link) else "") for c in r] for r in t.rows[:SCREEN_ROWS]],
        "hidden_rows": max(0, len(t.rows) - SCREEN_ROWS), "by_vehicle": by_vehicle, "keep": keep, "category": cat, "vehicle": vehicle,
        "vehicles": everything, "categories": VehicleCategory.objects.all(), "category_name": category.name if category else "", **rctx})
