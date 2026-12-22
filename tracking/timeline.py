"""
Trips and visits: where each vehicle went, when it arrived and left, and how long it stayed.

The raw GPS records are cut into *visits* (standing within STAY_RADIUS_M for MIN_STOP_S or longer, engine on or off)
and the *trips* between them, and both are saved, so they stay available after the raw records are purged. Every visit
belongs to a Location, which gets its name from OpenStreetMap, or from staff, once for all visits there.

* update_device() reads only what is new. It runs once a minute in a background thread of the TCP receiver
  (tracking/periodic.py) and when somebody opens the Trips & visits page. The first run works through the stored history.
* geocode_next() names one location per call, because OpenStreetMap allows one request per second.
* timeline() / frequent() are the queries behind the page (tracking/timeline_views.py), the REST API and the AI
  assistant's tools (tracking/assistant_tools.py).

Underground parking: the GPS fix disappears at the entrance and comes back at the exit. A silent gap of MIN_STOP_S or
longer that ends close to where it began therefore counts as a visit too.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Max, Min, Q
from django.utils import timezone

from . import geofence
from .geofence import haversine_m
from .models import (AVLRecord, Device, DriverAssignment, Geofence, Location, SavedPlace, TimelineState, TripLog, Visit)

log = logging.getLogger("fleet.timeline")

STOP_KMH = 3              # at or below this a vehicle stands still
MIN_STOP_S = 300          # a shorter stop (traffic light, drop-off) is part of the trip
STAY_RADIUS_M = 120       # GPS drift and moving around the car park
GAP_RADIUS_M = 300        # silence that starts and ends this close together is a stay (underground parking) ...
GAP_FAR_M, GAP_FAR_KMH = 1000, 2   # ... as is a longer hop at a crawl: the first fix came late after the exit
LOST_GAP_S = 1800         # silence while driving, ending somewhere else: the trip is cut in two
ASSUMED_KMH = 40          # estimates the departure when the records of leaving are missing
MERGE_GAP_S, MERGE_KM = 600, 0.5   # re-parking at the same place does not make a second visit
MIN_TRIP_KM = 0.1
ONGOING_S = 900           # a trip whose last record is older than this is not "on the way" any more
TRACK_POINTS = 300
BATCH = 20000             # records read per vehicle and run


# ---------------------------------------------------------------------------
# Cutting records into visits and trips (no database access)
# ---------------------------------------------------------------------------
@dataclass
class V:
    start: datetime
    end: datetime | None
    lat: float
    lon: float
    last_seen: datetime


@dataclass
class T:
    start: datetime
    end: datetime
    km: float = 0.0
    moving_s: float = 0.0
    max_kmh: int = 0
    track: list = field(default_factory=list)
    src: V | None = None
    dst: V | None = None
    ongoing: bool = False


class _Stay:
    def __init__(self, t, lat, lon, seed: V | None = None):
        self.start, self.lat, self.lon, self.n = t, lat, lon, 1
        self.last_still = t
        self.buf = [(t, lat, lon, 0)]   # kept until the stop is long enough to be a visit
        self.tail = []                  # moving, but not outside the radius yet
        self.seed = seed
        if seed:
            self.start, self.last_still, self.n, self.buf = seed.start, seed.last_seen, 50, []

    @property
    def confirmed(self):
        return (self.last_still - self.start).total_seconds() >= MIN_STOP_S

    def still(self, t, lat, lon):
        if not self.confirmed:
            self.buf += self.tail + [(t, lat, lon, 0)]
        self.tail = []
        self.last_still = t
        if self.n < 50:   # the centre settles, so slow drift can't carry it along
            self.n += 1
            self.lat += (lat - self.lat) / self.n
            self.lon += (lon - self.lon) / self.n


class Segmenter:
    """Feed (time, lat, lon, speed) in time order, then finish(now). Results in .visits and .trips."""

    def __init__(self, seed: V | None = None):
        self.visits: list[V] = []
        self.trips: list[T] = []
        self.path: list[tuple] = []     # points of the trip being driven
        self.src: V | None = None       # the visit it started from
        self.stay = self.prev = self.pending = None
        if seed:
            self.stay = _Stay(seed.start, seed.lat, seed.lon, seed)
            self.prev = (seed.last_seen, seed.lat, seed.lon, 0)

    def feed(self, t, lat, lon, spd):
        p = (t, lat, lon, spd)
        prev, self.prev = self.prev, p
        gap = (t - prev[0]).total_seconds() if prev else 0
        hop = haversine_m(prev[1], prev[2], lat, lon) if gap >= MIN_STOP_S else 0
        quiet = gap >= MIN_STOP_S and (hop < GAP_RADIUS_M or hop < GAP_FAR_M and hop / gap * 3.6 < GAP_FAR_KMH)
        until = t - timedelta(seconds=hop / 1000 / ASSUMED_KMH * 3600)   # when it must have set off again
        still = spd <= STOP_KMH
        if self.stay is None:
            if quiet:
                self.stay = _Stay(prev[0], prev[1], prev[2])
                self.stay.last_still = until
            elif gap >= LOST_GAP_S:
                self._finish_trip(None)
                self.src = None
        elif quiet and self.pending is None:
            if not self.stay.confirmed:
                self.stay.buf += self.stay.tail
            self.stay.tail = []
            self.stay.last_still = max(self.stay.last_still, until)
        s = self.stay
        if s is None:
            if still:
                self.stay = _Stay(t, lat, lon)
            else:
                self.path.append(p)
            return
        if haversine_m(s.lat, s.lon, lat, lon) <= STAY_RADIUS_M:
            self.pending = None         # a single jump away and back is GPS noise
            if still:
                s.still(t, lat, lon)
            else:
                s.tail.append(p)
            return
        if still and self.pending is None and gap < MIN_STOP_S:
            self.pending = p
            return
        self._leave(p)

    def _leave(self, p):
        s, pend = self.stay, self.pending
        self.stay = self.pending = None
        first = (s.tail or [pend or p])[0]
        if s.tail or (first[0] - s.last_still).total_seconds() <= 60:
            departed = first[0] if s.tail else s.last_still
        else:                           # nobody saw it leave: work back from where it turned up
            drive = haversine_m(s.lat, s.lon, first[1], first[2]) / 1000 / ASSUMED_KMH * 3600
            departed = max(s.last_still, first[0] - timedelta(seconds=drive))
        self._close(s, departed)
        self.path += s.tail
        if pend:
            self.path.append(pend)
        if p[3] <= STOP_KMH:
            self.stay = _Stay(p[0], p[1], p[2])
        else:
            self.path.append(p)

    def _close(self, s: _Stay, departed: datetime | None, now=None):
        """The stop is over (or, with departed=None, still going on): keep it as a visit if it was long enough."""
        if ((departed or now) - s.start).total_seconds() < MIN_STOP_S:
            self.path += s.buf
            return
        last = self.visits[-1] if self.visits else None
        if (last and self.src is last and (s.start - last.end).total_seconds() <= MERGE_GAP_S
                and haversine_m(last.lat, last.lon, s.lat, s.lon) <= STAY_RADIUS_M and _measure(self.path)[0] < MERGE_KM):
            last.end, last.last_seen = departed, s.last_still
            v = last
        else:
            v = V(s.start, departed, s.lat, s.lon, s.last_still)
            if not s.seed:
                self.path.append((s.start, s.lat, s.lon, 0))
                self._finish_trip(v)
            self.visits.append(v)
        self.src = v
        self.path = [(departed, s.lat, s.lon, 0)] if departed else []

    def _finish_trip(self, dst, ongoing=False):
        path, self.path = self.path, []
        if len(path) < 2:
            return
        km, moving, top = _measure(path)
        if km < MIN_TRIP_KM:
            return
        self.trips.append(T(path[0][0], path[-1][0], km, moving, top, _thin(path), self.src, dst, ongoing))

    def finish(self, now) -> bool:
        """Close what is open. Returns True when only new records could change the result."""
        s = self.stay
        if s and self.pending and (now - self.pending[0]).total_seconds() >= MIN_STOP_S:
            p, self.pending = self.pending, None
            self._leave(p)
            s = self.stay
        if s and not s.tail and (now - s.start).total_seconds() >= MIN_STOP_S:
            self._close(s, None, now)
            return self.pending is None
        if s and s.tail and (s.confirmed or s.seed):
            self._close(s, s.tail[0][0])
            self.path += s.tail
        elif s:
            self.path += s.buf + s.tail
        quiet = (now - self.prev[0]).total_seconds() if self.prev else ONGOING_S
        self._finish_trip(None, ongoing=quiet < ONGOING_S)
        return quiet >= ONGOING_S


def _measure(path):
    """(km, seconds moving, top speed) of a list of points."""
    km = moving = 0.0
    top = 0
    if path:
        at = path[0]
        for a, b in zip(path, path[1:]):
            dt = (b[0] - a[0]).total_seconds()
            top = max(top, b[3])
            if 0 < dt <= MIN_STOP_S and (a[3] > STOP_KMH or b[3] > STOP_KMH):
                moving += dt
            d = haversine_m(at[1], at[2], b[1], b[2])
            since = (b[0] - at[0]).total_seconds()
            if d < 15 and b is not path[-1]:       # standing still: don't add up the GPS drift
                continue
            if since > 0 and d / since < 85:       # ignore jumps faster than 300 km/h
                km += d / 1000
            at = b
    return km, moving, top


def _thin(path):
    step = max(1.0, (len(path) - 1) / (TRACK_POINTS - 1))
    n = min(len(path), TRACK_POINTS)
    return [[round(path[round(i * step)][1], 6), round(path[round(i * step)][2], 6)] for i in range(n)]


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------
def update_device(device_id: int, now=None, batch: int | None = None) -> bool:
    """Bring one vehicle's visits and trips up to date with its records. Returns False while history remains to be read."""
    now = now or timezone.now()
    batch = batch or BATCH
    TimelineState.objects.get_or_create(device_id=device_id)
    recs = AVLRecord.objects.filter(device_id=device_id, valid_fix=True)
    newest = recs.aggregate(m=Max("id"))["m"] or 0
    with transaction.atomic():
        st = TimelineState.objects.select_for_update().get(device_id=device_id)
        fresh = recs.filter(id__gt=st.last_record_id).aggregate(m=Min("timestamp_utc"))["m"] if newest > st.last_record_id else None
        if fresh is None and st.caught_up and st.settled:
            return True
        since = min((x for x in (fresh, st.cursor_utc) if x), default=None)
        if since is None:
            return True
        late = bool(st.cursor_utc and since < st.cursor_utc)
        # Continue from the visit before the first unread record; after late records from the one before that,
        # because they can undo that visit altogether.
        before = list(Visit.objects.filter(device_id=device_id, arrived_utc__lte=since).order_by("-arrived_utc")[:2 if late else 1])
        anchor = before[-1] if before else None
        seed = V(anchor.arrived_utc, anchor.departed_utc, anchor.latitude, anchor.longitude, anchor.last_seen_utc) if anchor else None
        qs = recs.order_by("timestamp_utc", "id").values_list("timestamp_utc", "latitude", "longitude", "speed")
        if seed and seed.last_seen > since:
            # Late records inside the stay itself: read it again from its arrival. What has been purged is lost,
            # but the arrival is kept.
            seed.last_seen = seed.start
        if seed:
            qs = qs.filter(timestamp_utc__gt=seed.last_seen)
        while True:
            rows = list(qs[:batch + 1])
            more = len(rows) > batch
            rows = rows[:batch]
            seg = Segmenter(seed)
            for r in rows:
                seg.feed(*r)
            settled = seg.finish(now if not more else rows[-1][0])
            # With history left to read, the next run must be able to start later than this one did.
            if not more or len(seg.visits) > 2:
                break
            batch *= 4
        _save(device_id, seg, anchor)
        st.last_record_id = max(st.last_record_id, newest)
        end = rows[-1][0] if rows else since
        st.cursor_utc = max(end, since) if more else max(end, st.cursor_utc or end)
        st.caught_up, st.settled, st.updated_utc = not more, settled and not more, now
        st.save()
    assign_locations(device_id)
    return st.caught_up


def _save(device_id, seg: Segmenter, anchor: Visit | None):
    old = Visit.objects.filter(device_id=device_id)
    trips = TripLog.objects.filter(device_id=device_id)
    if anchor:
        old = old.filter(arrived_utc__gte=anchor.arrived_utc)
        trips = trips.filter(start_utc__gte=anchor.arrived_utc)
    old = list(old)
    trips.delete()
    rows = {}
    for v in seg.visits:
        row = next((o for o in old if abs((o.arrived_utc - v.start).total_seconds()) <= MIN_STOP_S
                    and haversine_m(o.latitude, o.longitude, v.lat, v.lon) <= STAY_RADIUS_M), None)
        if row:
            old.remove(row)
        else:
            row = Visit(device_id=device_id)
        row.arrived_utc, row.departed_utc, row.last_seen_utc = v.start, v.end, v.last_seen
        row.latitude, row.longitude = v.lat, v.lon
        row.save()
        rows[id(v)] = row
    if old:
        Visit.objects.filter(pk__in=[o.pk for o in old]).delete()
    for t in seg.trips:
        TripLog.objects.create(device_id=device_id, from_visit=rows.get(id(t.src)), to_visit=rows.get(id(t.dst)),
                               start_utc=t.start, end_utc=t.end, ongoing=t.ongoing, distance_km=round(t.km, 3),
                               moving_s=round(t.moving_s), max_speed_kmh=t.max_kmh, track=t.track)


def location_near(lat, lon) -> Location | None:
    box = 0.02   # about 2 km, the largest radius a location can have
    best = None
    for loc in Location.objects.filter(latitude__range=(lat - box, lat + box), longitude__range=(lon - box, lon + box)):
        d = haversine_m(loc.latitude, loc.longitude, lat, lon)
        if d <= loc.radius_m and (best is None or d < best[0]):
            best = (d, loc)
    return best[1] if best else None


def assign_locations(device_id: int) -> None:
    for v in Visit.objects.filter(device_id=device_id, location__isnull=True):
        v.location = location_near(v.latitude, v.longitude) or Location.objects.create(latitude=v.latitude, longitude=v.longitude)
        v.save(update_fields=["location"])


def update_all(seconds: float = 40) -> None:
    """One background pass over every vehicle, reading older history for up to `seconds` per pass.
    A failure on one vehicle does not stop the others."""
    until = time.monotonic() + seconds
    for pk in Device.objects.filter(record_count__gt=0).values_list("pk", flat=True):
        try:
            while not update_device(pk) and time.monotonic() < until:
                pass
        except Exception:  # noqa: BLE001
            log.exception("timeline update failed for device %s", pk)


# ---------------------------------------------------------------------------
# Naming locations
# ---------------------------------------------------------------------------
def geocode_next() -> bool:
    """Look up the name of the next location that has none. Returns True if one was looked up."""
    now = timezone.now()
    loc = (Location.objects.filter(geocoded_utc__isnull=True)
           .filter(Q(next_geocode_utc__isnull=True) | Q(next_geocode_utc__lte=now)).order_by("-id").first())
    if loc is None:
        return False
    geocode_location(loc)
    return True


def geocode_location(loc: Location) -> Location:
    """Ask for the street and place name of one location now. Returns it, or the known location it was merged into."""
    from . import places
    now = timezone.now()
    res = places.lookup_poi(loc.latitude, loc.longitude)
    if res is None or not res["complete"]:
        # Refused or offline: keep the street if there is one, and ask again after 2, 4, 8... minutes, at most a day.
        loc.address = res["address"][:300] if res else loc.address
        loc.geocode_tries = min(loc.geocode_tries + 1, 11)
        loc.next_geocode_utc = now + timedelta(minutes=min(2 ** loc.geocode_tries, 1440))
        loc.save(update_fields=["address", "geocode_tries", "next_geocode_utc"])
        return loc
    loc.poi_name, loc.category = res["poi"][:120], res["category"][:60]
    loc.address, loc.osm_key, loc.geocoded_utc = res["address"][:300], res["osm_key"][:40], now
    loc.save(update_fields=["poi_name", "category", "address", "osm_key", "geocoded_utc"])
    if loc.osm_key and not loc.custom_name:   # another entrance of a mall that is already known
        twin = Location.objects.filter(osm_key=loc.osm_key).exclude(pk=loc.pk).order_by("id").first()
        if twin:
            with transaction.atomic():
                far = haversine_m(twin.latitude, twin.longitude, loc.latitude, loc.longitude)
                twin.radius_m = min(1000, max(twin.radius_m, round(far) + 60))
                twin.save(update_fields=["radius_m"])
                loc.visits.update(location=twin)
                loc.delete()
            return twin
    return loc


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------
HOME = re.compile(r"\b(home|house|residence)\b|منزل|بيت", re.I)


class Names:
    """What to call a location: the staff's name, the geofence it is in, the name on the map, or the address."""

    def __init__(self, user=None):
        self.fences = list(Geofence.objects.filter(active=True))
        self.pins = list(SavedPlace.objects.filter(owner=user, kind="pin").values_list("latitude", "longitude")) if user else []
        self._zone, self._pin = {}, {}

    def zone(self, loc):
        if loc.pk not in self._zone:
            self._zone[loc.pk] = next((f.name for f in self.fences if geofence.locate(f, loc.latitude, loc.longitude)[0]), "")
        return self._zone[loc.pk]

    def name(self, loc) -> str:
        return loc.custom_name or self.zone(loc) or loc.title

    def home(self, loc) -> bool:
        """Whether staff call this place home, by its name or its geofence. Names from the map ("Home Centre") don't count."""
        return bool(HOME.search(loc.custom_name) or HOME.search(self.zone(loc)))

    def pinned(self, loc) -> bool:
        if loc.pk not in self._pin:
            self._pin[loc.pk] = any(haversine_m(loc.latitude, loc.longitude, a, o) <= loc.radius_m for a, o in self.pins)
        return self._pin[loc.pk]


def loc_dict(loc: Location, names: Names) -> dict:
    from .places import directions_url, google_maps_url
    name = names.name(loc)
    return {"id": loc.pk, "name": name, "address": loc.address if loc.address != name else "",
            "category": loc.category.split(":")[-1].replace("_", " "), "lat": round(loc.latitude, 6),
            "lon": round(loc.longitude, 6), "pinned": names.pinned(loc), "named_by_staff": bool(loc.custom_name),
            "home": names.home(loc),
            "naming": loc.geocoded_utc is None and not loc.address and not loc.custom_name,
            "maps_url": google_maps_url(loc.latitude, loc.longitude),
            "directions_url": directions_url(loc.latitude, loc.longitude)}


def visits_between(start, end, device_ids=None):
    """Visits that overlap [start, end): a car parked since yesterday belongs to today as well."""
    qs = (Visit.objects.filter(arrived_utc__lt=end, location__isnull=False)
          .filter(Q(departed_utc__isnull=True) | Q(departed_utc__gt=start)).select_related("location", "device"))
    return qs if device_ids is None else qs.filter(device_id__in=device_ids)


def trips_between(start, end, device_ids=None):
    qs = (TripLog.objects.filter(start_utc__lt=end, end_utc__gt=start)
          .select_related("device", "from_visit__location", "to_visit__location"))
    return qs if device_ids is None else qs.filter(device_id__in=device_ids)


def _iso(t):
    return timezone.localtime(t).isoformat(timespec="seconds") if t else None


def timeline(start, end, user=None, device_ids=None, tracks=True, limit=2000) -> dict:
    now = timezone.now()
    names = Names(user)
    drivers = {}
    aq = DriverAssignment.objects.filter(start_utc__lt=end).filter(Q(end_utc__isnull=True) | Q(end_utc__gt=start)).select_related("driver")
    for a in aq.order_by("-start_utc"):
        drivers.setdefault(a.device_id, []).append(a)

    def driver(dev, t):
        return next((a.driver.name for a in drivers.get(dev, []) if a.start_utc <= t and (a.end_utc is None or t < a.end_utc)), "")

    items, inside_s, home_s = [], 0.0, 0.0
    visits = list(visits_between(start, end, device_ids).order_by("-arrived_utc")[:limit])
    for v in visits:
        until = v.departed_utc or max(now, v.arrived_utc)
        inside = max(0.0, (min(until, end) - max(v.arrived_utc, start)).total_seconds())
        inside_s += inside
        home_s += inside if names.home(v.location) else 0
        items.append({"type": "visit", "id": v.pk, "device": v.device_id, "vehicle": v.device.name,
                      "start": _iso(v.arrived_utc), "end": _iso(v.departed_utc), "still_there": v.departed_utc is None,
                      "seconds": round((until - v.arrived_utc).total_seconds()), "last_seen": _iso(v.last_seen_utc),
                      "driver": driver(v.device_id, v.arrived_utc), "place": loc_dict(v.location, names)})
    trips = list(trips_between(start, end, device_ids).order_by("-start_utc")[:limit])
    for t in trips:
        src = t.from_visit.location if t.from_visit else None
        dst = t.to_visit.location if t.to_visit else None
        # Far slower than the distance needs: the tracker sent nothing on the way, so the speed is unknown, not 0.
        hours = (t.end_utc - t.start_utc).total_seconds() / 3600
        blind = hours > 0 and t.max_speed_kmh < t.distance_km / hours / 2
        row = {"type": "trip", "id": t.pk, "device": t.device_id, "vehicle": t.device.name, "start": _iso(t.start_utc),
               "end": _iso(t.end_utc), "ongoing": t.ongoing, "seconds": round((t.end_utc - t.start_utc).total_seconds()),
               "km": round(t.distance_km, 1), "moving_s": t.moving_s, "max_kmh": None if blind else t.max_speed_kmh,
               "driver": driver(t.device_id, t.start_utc),
               "from": names.name(src) if src else "", "to": names.name(dst) if dst else ""}
        if tracks:
            row["track"] = t.track
        items.append(row)
    items.sort(key=lambda i: (i["start"], i["type"] == "trip"))
    return {"items": items, "truncated": len(visits) == limit or len(trips) == limit, "totals": {
        "trips": len(trips), "km": round(sum(t.distance_km for t in trips), 1),
        "driving_s": round(sum((t.end_utc - t.start_utc).total_seconds() for t in trips)),
        "visits": len(visits), "places": len({v.location_id for v in visits}), "stopped_s": round(inside_s),
        "home_s": round(home_s)}}


def _usual(counts, total):
    """The hour or weekday that stands out: at least 3 visits and 40 % of them. Otherwise there is no habit to report."""
    top = max(counts)
    return counts.index(top) if top >= 3 and top >= 0.4 * total else None


def frequent(start, end, user=None, device_ids=None, limit=50) -> list[dict]:
    """Locations by number of visits, with the time spent there and when the visits usually start."""
    now = timezone.now()
    names, by = Names(user), {}
    for v in visits_between(start, end, device_ids).order_by("arrived_utc").iterator(chunk_size=2000):
        g = by.setdefault(v.location_id, {"loc": v.location, "n": 0, "s": 0.0, "hours": [0] * 24, "days": [0] * 7, "veh": set()})
        lt = timezone.localtime(v.arrived_utc)
        g["n"] += 1
        g["s"] += max(0.0, (min(v.departed_utc or now, end) - max(v.arrived_utc, start)).total_seconds())
        g["hours"][lt.hour] += 1
        g["days"][lt.weekday()] += 1
        g["veh"].add(v.device.name)
        g["last"], g["there"] = v.arrived_utc, v.departed_utc is None
    out = []
    for g in sorted(by.values(), key=lambda g: (-g["n"], -g["s"]))[:limit]:
        out.append({"place": loc_dict(g["loc"], names), "visits": g["n"], "total_s": round(g["s"]),
                    "average_s": round(g["s"] / g["n"]), "last_visit": _iso(g["last"]), "there_now": g["there"],
                    "usual_hour": _usual(g["hours"], g["n"]),
                    "usual_day": None if _usual(g["days"], g["n"]) is None else DAYS[_usual(g["days"], g["n"])],
                    "vehicles": sorted(g["veh"])})
    return out


DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def purge(days: int, dry: bool = False) -> int:
    """Delete visits and trips older than `days`, and locations nobody named that no visit uses any more."""
    cutoff = timezone.now() - timedelta(days=days)
    trips = TripLog.objects.filter(end_utc__lt=cutoff)
    visits = Visit.objects.filter(departed_utc__lt=cutoff)
    n = trips.count() + visits.count()
    if not dry:
        trips.delete()
        visits.delete()
        Location.objects.filter(visits__isnull=True, custom_name="", created_utc__lt=cutoff).delete()
    return n
