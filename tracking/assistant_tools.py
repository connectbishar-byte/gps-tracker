"""
What the AI assistant can look up: trips, visits, frequent places and pins (tracking/timeline.py).

TOOLS is the list sent to the model; run() executes one call for the signed-in user. Everything is read-only except
pin_place, which adds a saved place for that user, exactly like the pin button on the Trips & visits page.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta

from django.utils import timezone

from . import timeline
from .driverscore import MAX_DAYS, parse_range
from .models import Device, Location, SavedPlace

log = logging.getLogger("fleet.assistant")
MAX_ITEMS = 150

_VEHICLE = {"type": "string", "description": "Vehicle name or plate, or part of it. Leave out for all vehicles."}
_FROM = {"type": "string", "description": "First day, YYYY-MM-DD, local time"}
_TO = {"type": "string", "description": f"Last day (inclusive), YYYY-MM-DD. At most {MAX_DAYS} days after date_from."}


def _tool(name, description, props, required=()):
    return {"name": name, "description": description,
            "input_schema": {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}}


TOOLS = [
    _tool("get_timeline", "Trips and visits in time order for a date range: for each visit the place, arrival, departure and "
          "minutes spent; for each trip start, end, from, to, km and top speed; plus totals for the whole range. Use it for "
          "questions like where a vehicle went, when it left, how long it stayed or how far it drove. Prefer one vehicle and "
          f"a short range: only the newest {MAX_ITEMS} entries are returned, while the totals cover everything.",
          {"vehicle": _VEHICLE, "date_from": _FROM, "date_to": _TO}, ["date_from", "date_to"]),
    _tool("frequent_places", "Places ranked by number of visits in a date range, with total and average time spent, the last "
          "visit, and the usual day and hour of arrival. Use it for habits, most visited places, or where a vehicle spends "
          "its time.",
          {"vehicle": _VEHICLE, "date_from": _FROM, "date_to": _TO}, ["date_from", "date_to"]),
    _tool("find_visits", "Every visit to places whose name or address contains some text, e.g. 'mall' or 'Mussafah'. Use it "
          "for when a vehicle was last somewhere, how often it goes there, or for a place_id to pin.",
          {"place": {"type": "string", "description": "Text to look for in the place name, address or category"},
           "vehicle": _VEHICLE, "date_from": _FROM, "date_to": _TO}, ["place", "date_from", "date_to"]),
    _tool("list_pins", "The user's pinned places with directions links.", {}),
    _tool("pin_place", "Save a visited place to the user's pinned places. Only when the user asks to pin or save it.",
          {"place_id": {"type": "integer", "description": "place_id from another tool's result"},
           "name": {"type": "string", "description": "What to call the pin; leave out to use the place's name"}}, ["place_id"]),
]


class ToolError(Exception):
    """A message for the model, e.g. a vehicle name that matches nothing."""


def _vehicles(text) -> list[int] | None:
    q = str(text or "").strip().lower()
    if not q:
        return None
    devs = list(Device.objects.all())
    hits = ([d for d in devs if q in (d.name.lower(), d.plate.lower())]
            or [d for d in devs if q in d.name.lower() or q in d.plate.lower()])
    if not hits:
        raise ToolError(f"No vehicle matches {text!r}. Vehicles: " + ", ".join(d.name for d in devs[:60]))
    return [d.pk for d in hits]


def _range(args):
    try:
        a, b = date.fromisoformat(str(args.get("date_from"))), date.fromisoformat(str(args.get("date_to")))
    except ValueError:
        raise ToolError("date_from and date_to must be YYYY-MM-DD.")
    if abs((b - a).days) + 1 > MAX_DAYS:
        raise ToolError(f"At most {MAX_DAYS} days per call. Split the range.")
    _, _, start, end, _ = parse_range({"from": a.isoformat(), "to": b.isoformat()})
    return start, end


def _when(iso):
    return f"{datetime.fromisoformat(iso):%Y-%m-%d %I:%M %p}" if iso else None


def _place(p):
    return {k: v for k, v in {"place_id": p["id"], "name": p["name"], "address": p["address"], "category": p["category"],
                              "pinned": p["pinned"], "home": p["home"], "directions_url": p["directions_url"]}.items() if v not in ("", False)}


def _visit(i):
    return {"visit": _place(i["place"]), "vehicle": i["vehicle"], "arrived": _when(i["start"]),
            "left": _when(i["end"]) or "still there", "minutes": round(i["seconds"] / 60), **({"driver": i["driver"]} if i["driver"] else {})}


def _get_timeline(args, user):
    start, end = _range(args)
    d = timeline.timeline(start, end, user, _vehicles(args.get("vehicle")), tracks=False)
    rows = []
    for i in d["items"][-MAX_ITEMS:]:
        rows.append(_visit(i) if i["type"] == "visit" else {
            "trip": f"{i['from'] or 'unknown'} → {i['to'] or ('on the way' if i['ongoing'] else 'unknown')}", "vehicle": i["vehicle"],
            "start": _when(i["start"]), "end": "still driving" if i["ongoing"] else _when(i["end"]),
            "minutes": round(i["seconds"] / 60), "km": i["km"], "max_kmh": "not recorded" if i["max_kmh"] is None else i["max_kmh"], **({"driver": i["driver"]} if i["driver"] else {})})
    t = d["totals"]
    return {"totals": {"trips": t["trips"], "km": t["km"], "driving_minutes": round(t["driving_s"] / 60), "visits": t["visits"],
                       "different_places": t["places"], "stopped_minutes": round(t["stopped_s"] / 60), "idle_at_home_minutes": round(t["home_s"] / 60)},
            "entries_left_out": max(0, len(d["items"]) - MAX_ITEMS), "entries": rows}


def _frequent_places(args, user):
    start, end = _range(args)
    return {"places": [{**_place(f["place"]), "visits": f["visits"], "total_minutes": round(f["total_s"] / 60),
                        "average_minutes": round(f["average_s"] / 60), "last_visit": _when(f["last_visit"]),
                        "there_now": f["there_now"], "usual_day": f["usual_day"], "usual_arrival_hour": f["usual_hour"],
                        "vehicles": f["vehicles"]}
                       for f in timeline.frequent(start, end, user, _vehicles(args.get("vehicle")), limit=25)]}


def _find_visits(args, user):
    start, end = _range(args)
    q = str(args.get("place") or "").strip().lower()
    if not q:
        raise ToolError("Say which place to look for.")
    names, now, rows = timeline.Names(user), timezone.now(), []
    for v in timeline.visits_between(start, end, _vehicles(args.get("vehicle"))).order_by("-arrived_utc").iterator(chunk_size=2000):
        p = timeline.loc_dict(v.location, names)
        if q in f"{p['name']} {v.location.poi_name} {v.location.address} {p['category']}".lower():
            rows.append(_visit({"place": p, "vehicle": v.device.name, "start": timeline._iso(v.arrived_utc),
                                "end": timeline._iso(v.departed_utc), "driver": "",
                                "seconds": ((v.departed_utc or now) - v.arrived_utc).total_seconds()}))
    return {"matches": len(rows), "newest_first": rows[:60]}


def _pins(user):
    from .places import directions_url
    return [{"name": p.name, "address": p.address, "directions_url": directions_url(p.latitude, p.longitude)}
            for p in SavedPlace.objects.filter(owner=user, kind="pin")[:100]]


def _pin_place(args, user):
    from .places import directions_url
    loc = Location.objects.filter(pk=args.get("place_id")).first()
    if loc is None:
        raise ToolError("Unknown place_id. Look the place up first.")
    names = timeline.Names(user)
    if names.pinned(loc):
        return {"already_pinned": names.name(loc)}
    pin = SavedPlace.objects.create(owner=user, kind="pin", source="vehicle", latitude=loc.latitude, longitude=loc.longitude,
                                    name=(str(args.get("name") or "").strip() or names.name(loc))[:120], address=loc.address)
    return {"pinned": pin.name, "directions_url": directions_url(pin.latitude, pin.longitude)}


_RUN = {"get_timeline": _get_timeline, "frequent_places": _frequent_places, "find_visits": _find_visits,
        "list_pins": lambda args, user: {"pins": _pins(user)}, "pin_place": _pin_place}


def run(name: str, args, user) -> tuple[str, bool]:
    """Execute one tool call. Returns (text for the model, success). Never raises."""
    try:
        if name not in _RUN or not isinstance(args, dict):
            raise ToolError("Unknown tool or invalid input.")
        if name == "pin_place" and not isinstance(args.get("place_id"), int):
            raise ToolError("place_id must be a number.")
        return json.dumps(_RUN[name](args, user), ensure_ascii=False), True
    except ToolError as exc:
        return str(exc), False
    except Exception:  # noqa: BLE001 - the model can say it failed; the chat goes on
        log.exception("assistant tool %s failed", name)
        return "The lookup failed on the server.", False


# ---------------------------------------------------------------------------
# Without an AI key
# ---------------------------------------------------------------------------
def _dur(minutes):
    h, m = divmod(int(minutes), 60)
    return f"{h} h {m:02d} min" if h else f"{m} min"


def offline(q: str, user) -> str:
    """A plain answer from the saved trips for the built-in guide: today, yesterday, or the most visited places."""
    today = timezone.localdate()
    vehicle = next((d.name for d in Device.objects.all() if d.name.lower() in q or (d.plate and d.plate.lower() in q)), "")
    who = f" for {vehicle}" if vehicle else ""
    if "frequent" in q or "most" in q:
        res = _frequent_places({"vehicle": vehicle, "date_from": (today - timedelta(days=29)).isoformat(), "date_to": today.isoformat()}, user)
        rows = [f"- **{p['name']}**: {p['visits']} visit(s), {_dur(p['total_minutes'])} in total" for p in res["places"][:8]]
        head = f"Most visited places in the last 30 days{who}:"
    else:
        day = today - timedelta(days=1) if "yesterday" in q else today
        res = _get_timeline({"vehicle": vehicle, "date_from": day.isoformat(), "date_to": day.isoformat()}, user)
        rows = [f"- **{e['visit']['name']}** ({e['vehicle']}): {e['arrived'][5:]} to {e['left'][5:] if e['left'][0].isdigit() else e['left']}, {_dur(e['minutes'])}"
                for e in res["entries"] if "visit" in e][-12:]
        t = res["totals"]
        head = f"{'Yesterday' if 'yesterday' in q else 'Today'}{who}: {t['trips']} trip(s), {t['km']} km, {t['different_places']} place(s)."
    return head + "\n" + ("\n".join(rows) or "No visits recorded.") + "\n\nSee [Trips & visits](/trips/) for other dates and the map."
