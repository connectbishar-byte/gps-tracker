import json
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, SimpleTestCase, TestCase
from django.utils import timezone

from tracking import assistant, assistant_tools, integrations, places, timeline
from tracking.models import AVLRecord, Device, Geofence, Location, RawPacket, SavedPlace, TripLog, Visit

HOME, MALL, SITE = (24.3900, 54.7000), (24.4500, 54.6500), (24.3500, 54.5000)


class Sim:
    """Builds records: stay at a point, drive in a straight line at 60 km/h, or send nothing."""

    def __init__(self, start, pos=HOME):
        self.t, self.pos, self.pts = start, pos, []

    def add(self, spd=0, dlat=0.0):
        self.pts.append((self.t, self.pos[0] + dlat, self.pos[1], spd))

    def stay(self, minutes, every=60, drift=0.0002):
        for i in range(int(minutes * 60 / every) + 1):
            self.add(0, drift if i % 2 else 0)
            self.t += timedelta(seconds=every)
        self.t -= timedelta(seconds=every)
        return self

    def drive(self, to, every=30, kmh=60):
        a = self.pos
        n = max(2, round(timeline.haversine_m(*a, *to) / (kmh / 3.6) / every))
        for i in range(1, n + 1):
            self.t += timedelta(seconds=every)
            self.pos = (a[0] + (to[0] - a[0]) * i / n, a[1] + (to[1] - a[1]) * i / n)
            self.add(kmh)
        self.t += timedelta(seconds=every)
        return self

    def silent(self, minutes):
        self.t += timedelta(minutes=minutes)
        return self


def seg(sim, now=None):
    s = timeline.Segmenter()
    for p in sim.pts:
        s.feed(*p)
    s.finish(now or sim.pts[-1][0] + timedelta(seconds=30))
    return s


class SegmenterTests(SimpleTestCase):
    t0 = timezone.now().replace(microsecond=0) - timedelta(hours=10)

    def near(self, v, pos):
        self.assertLess(timeline.haversine_m(v.lat, v.lon, *pos), 60)

    def test_home_mall_home(self):
        sim = Sim(self.t0).stay(30).drive(MALL)
        arrive = sim.t
        sim.stay(125)
        leave = sim.t
        sim.drive(HOME).stay(20)
        s = seg(sim)
        self.assertEqual([len(s.visits), len(s.trips)], [3, 2])
        home, mall, back = s.visits
        self.near(mall, MALL)
        self.assertAlmostEqual((mall.start - arrive).total_seconds(), 0, delta=60)
        self.assertAlmostEqual((mall.end - leave).total_seconds(), 0, delta=60)
        self.assertIsNone(back.end)
        self.assertIs(s.trips[0].dst, mall)
        self.assertAlmostEqual(s.trips[0].km, timeline.haversine_m(*HOME, *MALL) / 1000, delta=0.3)
        self.assertEqual(s.trips[0].max_kmh, 60)

    def test_traffic_light_is_not_a_visit(self):
        s = seg(Sim(self.t0).stay(10).drive(SITE).stay(3).drive(MALL).stay(10))
        self.assertEqual([len(s.visits), len(s.trips)], [2, 1])

    def test_underground_parking(self):
        """No fix at all between the entrance and the exit."""
        sim = Sim(self.t0).stay(10).drive(MALL)
        inside = sim.t
        s = seg(sim.silent(90).drive(HOME).stay(10))
        self.assertEqual(len(s.visits), 3)
        self.near(s.visits[1], MALL)
        self.assertAlmostEqual((s.visits[1].start - inside).total_seconds(), 0, delta=90)
        self.assertGreater((s.visits[1].end - s.visits[1].start).total_seconds(), 80 * 60)

    def test_tracker_asleep_while_parked(self):
        sim = Sim(self.t0).stay(2).silent(300)
        leave = sim.t
        s = seg(sim.drive(MALL).stay(10))
        self.assertAlmostEqual((s.visits[0].end - leave).total_seconds(), 0, delta=90)

    def test_single_gps_jump_does_not_split_a_visit(self):
        sim = Sim(self.t0).stay(20)
        sim.t += timedelta(seconds=30)
        sim.add(0, 0.02)
        sim.t += timedelta(seconds=30)
        self.assertEqual(len(seg(sim.stay(20)).visits), 1)

    def test_signal_lost_while_driving_cuts_the_trip(self):
        sim = Sim(self.t0).stay(10).drive(MALL).silent(180)
        sim.pos = SITE
        s = seg(sim.drive(HOME).stay(10))
        self.assertEqual([len(s.visits), len(s.trips)], [2, 2])
        self.assertIsNone(s.trips[0].dst)

    def test_reparking_is_one_visit(self):
        sim = Sim(self.t0).stay(20)
        sim.t += timedelta(seconds=30)
        sim.add(12, 0.0012)
        sim.t += timedelta(seconds=30)
        s = seg(sim.stay(20))
        self.assertEqual([len(s.visits), len(s.trips)], [1, 0])


class TimelineTests(TestCase):
    def setUp(self):
        cache.clear()
        self.dev = Device.objects.create(imei="356307042441013", name="Jeep", plate="AD 1", record_count=1)
        self.pkt = RawPacket.objects.create(device=self.dev, hex="00", size=1, sha256="x")
        self.staff = User.objects.create_user("ops", password="pw-12345678", is_staff=True)
        self.viewer = User.objects.create_user("viewer", password="pw-12345678")
        self.c = Client()
        self.c.force_login(self.staff)
        self.now = timezone.now().replace(microsecond=0)
        self.n = 0

    def store(self, pts):
        rows = []
        for t, lat, lon, spd in pts:
            self.n += 1
            rows.append(AVLRecord(device=self.dev, packet=self.pkt, index=0, timestamp_utc=t, latitude=lat, longitude=lon, altitude=0,
                                  angle=0, satellites=9, speed=spd, priority=0, event_io_id=0, valid_fix=True, fingerprint=str(self.n)))
        AVLRecord.objects.bulk_create(rows)

    def day(self, start):
        return Sim(start).stay(30).drive(MALL).stay(60).drive(SITE).stay(45).drive(HOME).stay(30)

    def picture(self):
        return ([(v.arrived_utc, v.departed_utc, round(v.latitude, 3)) for v in Visit.objects.all()],
                [(t.start_utc, t.end_utc, round(t.distance_km, 1), t.from_visit_id is None, t.to_visit_id is None) for t in TripLog.objects.all()])

    def test_live_updates_give_the_same_result_as_one_pass(self):
        sim = self.day(self.now - timedelta(hours=8))
        ids = set()
        for i in range(0, len(sim.pts), 7):
            part = sim.pts[i:i + 7]
            self.store(part)
            timeline.update_device(self.dev.pk, now=part[-1][0] + timedelta(seconds=5))
            ids |= set(Visit.objects.filter(departed_utc__isnull=False).values_list("pk", flat=True))
        live = self.picture()
        self.assertEqual(len(live[0]), 4)
        self.assertEqual(ids - set(Visit.objects.values_list("pk", flat=True)), set())  # finished visits keep their id
        Visit.objects.all().delete()
        TripLog.objects.all().delete()
        self.dev.timeline_state.delete()
        timeline.update_device(self.dev.pk, now=sim.pts[-1][0] + timedelta(seconds=5))
        self.assertEqual(self.picture(), live)

    def test_history_is_read_in_batches(self):
        sim = self.day(self.now - timedelta(hours=8))
        self.store(sim.pts)
        end = sim.pts[-1][0] + timedelta(seconds=5)
        for _ in range(50):
            if timeline.update_device(self.dev.pk, now=end, batch=20):
                break
        self.assertTrue(self.dev.timeline_state.caught_up)
        batched = self.picture()
        Visit.objects.all().delete()
        TripLog.objects.all().delete()
        self.dev.timeline_state.delete()
        timeline.update_device(self.dev.pk, now=end)
        self.assertEqual(batched, self.picture())

    def test_late_records_add_the_missing_visit(self):
        sim = self.day(self.now - timedelta(hours=8))
        cut = [p for p in sim.pts if not sim.pts[45][0] < p[0] < sim.pts[150][0]]
        self.store(cut)
        end = sim.pts[-1][0] + timedelta(seconds=5)
        timeline.update_device(self.dev.pk, now=end)
        self.store([p for p in sim.pts if p not in cut])
        timeline.update_device(self.dev.pk, now=end)
        self.assertEqual(Visit.objects.count(), 4)
        self.assertEqual(TripLog.objects.count(), 3)

    def test_purged_records_do_not_shorten_an_open_visit(self):
        start = self.now - timedelta(days=3)
        self.store(Sim(start).stay(60).pts)
        timeline.update_device(self.dev.pk)
        AVLRecord.objects.all().delete()
        self.store(Sim(self.now - timedelta(minutes=30)).stay(20).pts)
        timeline.update_device(self.dev.pk)
        v = Visit.objects.get()
        self.assertEqual((v.arrived_utc, v.departed_utc), (start, None))

    def test_same_place_is_shared_and_ranked(self):
        for d in (3, 2, 1):
            self.store(Sim(self.now - timedelta(days=d)).stay(30).drive(MALL).stay(60).drive(HOME).stay(30).pts)
        timeline.update_device(self.dev.pk)
        self.assertEqual(Location.objects.count(), 2)
        r = self.c.get(f"/api/v1/frequent-places/?device={self.dev.pk}").json()["places"]
        self.assertEqual({p["visits"] for p in r}, {3, 4} if len(r) == 2 else None)
        self.assertEqual(sum(p["visits"] for p in r), Visit.objects.count())

    def _simple(self):
        """Yesterday 08:00 home, mall, home."""
        t = timezone.localtime(self.now).replace(hour=8, minute=0, second=0) - timedelta(days=1)
        self.store(Sim(t).stay(30).drive(MALL).stay(60).drive(HOME).stay(30).pts)
        timeline.update_device(self.dev.pk)
        self.yday = t.date().isoformat()
        self.mall = Location.objects.filter(latitude__gt=24.44).get()

    def test_page_api_rename_and_csv(self):
        self._simple()
        self.assertEqual(self.c.get("/trips/").status_code, 200)
        q = f"?device={self.dev.pk}&from={self.yday}&to={self.yday}"
        d = self.c.get("/api/v1/timeline/" + q).json()
        self.assertEqual([i["type"] for i in d["items"]], ["visit", "trip", "visit", "trip", "visit"])
        self.assertEqual(d["totals"]["trips"], 2)
        self.assertGreater(len(d["items"][1]["track"]), 5)
        url = f"/api/v1/locations/{self.mall.pk}/"
        v = Client()
        v.force_login(self.viewer)
        self.assertEqual(v.patch(url, {"name": "x"}, content_type="application/json").status_code, 403)
        self.assertEqual(self.c.patch(url, {"name": "=Yas Mall"}, content_type="application/json").json()["name"], "=Yas Mall")
        body = self.c.get("/trips/export.csv" + q).content.decode()
        self.assertIn("'=Yas Mall", body)
        self.assertEqual(self.c.get("/trips/export.csv?device=x").status_code, 404)
        self.assertEqual(Client().get("/api/v1/timeline/").status_code, 401)

    def test_a_parked_car_shows_today(self):
        self.store(Sim(self.now - timedelta(days=2)).stay(60).pts)
        timeline.update_device(self.dev.pk)
        today = timezone.localdate().isoformat()
        d = self.c.get(f"/api/v1/timeline/?device={self.dev.pk}&from={today}&to={today}").json()
        self.assertEqual([i["still_there"] for i in d["items"]], [True])
        self.assertLessEqual(d["totals"]["stopped_s"], 86400)

    def test_names_from_map_geofence_and_merge(self):
        self._simple()
        other = Location.objects.create(latitude=MALL[0] + 0.004, longitude=MALL[1])
        Visit.objects.create(device=self.dev, location=other, latitude=other.latitude, longitude=other.longitude,
                             arrived_utc=self.now - timedelta(days=9), departed_utc=self.now - timedelta(days=8), last_seen_utc=self.now)
        doc = {"category": "shop", "type": "mall", "name": "Yas Mall", "osm_type": "way", "osm_id": 7, "address": {"road": "Yas Dr", "city": "Abu Dhabi"},
               "boundingbox": ["24.40", "24.60", "54.40", "54.80"]}
        with (mock.patch("tracking.places._malls_near", return_value=[]),
              mock.patch("tracking.places._nominatim", side_effect=lambda lat, lon, z, layer="", wait=0: doc if lat > 24.44 else None)):
            for _ in range(5):
                timeline.geocode_next()
        kept = Location.objects.get(poi_name="Yas Mall")
        self.assertEqual(kept.visits.count(), 2)
        self.assertEqual(kept.address, "Yas Dr, Abu Dhabi")
        home = Location.objects.exclude(pk=kept.pk).get()
        self.assertEqual(home.geocode_tries, 1)       # retried later, not at once
        Geofence.objects.create(name="Head office", center_lat=HOME[0], center_lon=HOME[1], radius_m=200)
        self.assertEqual(timeline.Names().name(home), "Head office")

    def test_a_shop_inside_a_mall_is_named_after_the_mall(self):
        def mall(name, *box, kind="mall"):
            return {"category": "shop", "type": kind, "name": name, "osm_type": "way", "osm_id": len(name),
                    "boundingbox": [str(x) for x in box], "address": {"suburb": "Yas Island"}}
        malls = [mall("Next door", 24.4950, 24.4990, 54.6050, 54.6120), mall("Yas Mall", 24.4851, 24.4919, 54.6052, 54.6126)]
        shop = mall("Asha's", 24.4886, 24.4888, 54.6082, 54.6084, kind="restaurant")
        with (mock.patch("tracking.places._nominatim", return_value=shop),
              mock.patch("tracking.places._malls_near", return_value=malls) as near):
            self.assertEqual(places.lookup_poi(24.4887, 54.6083)["poi"], "Yas Mall")
            near.return_value = []
            self.assertEqual(places.lookup_poi(24.4887, 54.6083)["poi"], "Asha's")    # not at a mall

    STREET = {"category": "highway", "type": "residential", "name": "Jabal Sawda-a Street", "osm_type": "way", "osm_id": 1,
              "address": {"road": "Jabal Sawda-a Street", "suburb": "Mohammed Bin Zayed City", "city": "Abu Dhabi"},
              "boundingbox": ["24.33793", "24.33807", "54.55405", "54.55767"]}

    def _lookup(self, poi, malls=()):
        with (mock.patch("tracking.places._malls_near", return_value=malls),
              mock.patch("tracking.places._nominatim", side_effect=lambda lat, lon, z, layer="", wait=0: poi if layer else self.STREET)):
            return places.lookup_poi(24.33838, 54.55452)

    def test_street_and_place_are_both_kept(self):
        """The road is the nearest object, the hospital is 75 m away: a real stop that showed only its coordinates."""
        hospital = {"category": "amenity", "type": "hospital", "name": "NMC Royal Hospital", "osm_type": "node", "osm_id": 2,
                    "boundingbox": ["24.33904", "24.33914", "54.55423", "54.55433"]}
        r = self._lookup(hospital)
        self.assertEqual((r["poi"], r["category"], r["complete"]), ("NMC Royal Hospital", "amenity:hospital", True))
        self.assertEqual(r["address"], "Jabal Sawda-a Street, Mohammed Bin Zayed City, Abu Dhabi")
        for other in ({**hospital, "type": "cafe"}, {**hospital, "type": "atm"},          # a cafe 75 m away, a cash machine
                      {**hospital, "boundingbox": ["24.3420", "24.3421", "54.55423", "54.55433"]}, {"error": "Unable to geocode"}):
            r = self._lookup(other)
            self.assertEqual((r["poi"], r["osm_key"], r["complete"]), ("", "", True))

    def test_street_is_kept_when_the_place_lookup_is_refused(self):
        loc = Location.objects.create(latitude=24.33838, longitude=54.55452)
        for refused in ({"poi": None}, {"poi": None, "malls": None}):
            r = self._lookup(**refused)
            self.assertFalse(r["complete"])
            with mock.patch("tracking.places.lookup_poi", return_value=r):
                Location.objects.update(next_geocode_utc=None)
                self.assertTrue(timeline.geocode_next())
        loc.refresh_from_db()
        self.assertEqual(loc.title, "Jabal Sawda-a Street, Mohammed Bin Zayed City, Abu Dhabi")
        self.assertIsNone(loc.geocoded_utc)
        self.assertEqual(loc.geocode_tries, 2)
        self.assertGreater(loc.next_geocode_utc, timezone.now())
        self.assertFalse(timeline.geocode_next())     # not before its time

    def test_background_lookups_wait_for_their_turn_and_pages_do_not(self):
        with mock.patch("tracking.places.cache.add", side_effect=[False, False, True, False]), \
                mock.patch("tracking.places.time.sleep") as sleep, mock.patch("tracking.places.urllib.request.urlopen") as get:
            get.return_value.__enter__.return_value.read.return_value = b"{}"
            self.assertEqual(places._nominatim(24.3, 54.5, 18, wait=5), {})
            self.assertEqual(sleep.call_count, 2)
            self.assertIsNone(places._nominatim(24.3, 54.5, 18))
            self.assertEqual(sleep.call_count, 2)

    def test_home_is_idle_time_and_unknown_speed_is_not_zero(self):
        self._simple()
        home = timeline.location_near(*HOME)
        Location.objects.filter(pk=home.pk).update(poi_name="Home Centre")
        url = f"/api/v1/timeline/?device={self.dev.pk}"
        self.assertEqual(self.c.get(url).json()["totals"]["home_s"], 0)      # a shop's name on the map is not home
        Geofence.objects.create(name="Home Zone", center_lat=HOME[0], center_lon=HOME[1], radius_m=200)
        TripLog.objects.update(max_speed_kmh=0)
        d = self.c.get(url).json()
        self.assertGreater(d["totals"]["home_s"], 0)
        self.assertEqual({i["place"]["home"] for i in d["items"] if i["type"] == "visit"}, {True, False})
        self.assertEqual({i["max_kmh"] for i in d["items"] if i["type"] == "trip"}, {None})
        csv = self.c.get(f"/trips/export.csv?device={self.dev.pk}").content.decode()
        self.assertIn("Idle at home", csv)
        self.assertRegex(csv, r"\d\d:\d\d [AP]M")

    def test_lookup_now(self):
        loc = Location.objects.create(latitude=24.33838, longitude=54.55452)
        url = f"/api/v1/locations/{loc.pk}/lookup/"
        with mock.patch("tracking.places._nominatim", return_value=None), mock.patch("tracking.places.last_error", return_value="HTTP Error 429"):
            self.assertEqual(self.c.post(url).json()["error"], "HTTP Error 429")
        with mock.patch("tracking.places.lookup_poi") as again:
            self.c.post(url)
            again.assert_not_called()         # once a minute at most
        self.assertEqual(Client().post(url).status_code, 401)

    def test_suggestions(self):
        loc = Location.objects.create(latitude=24.33838, longitude=54.55452, address="Jabal Sawda-a Street")
        url = f"/api/v1/locations/{loc.pk}/suggest/"
        near = {"name": "NMC Royal Hospital", "kind": "hospital", "distance_m": 74}
        reply = 'Found it.\n{"places": [{"name": "nmc royal hospital", "kind": "hospital", "why": "x"}, {"name": "Cafe A", "kind": "cafe", "why": "On that street"}, {"name": 5}]}'
        resp = mock.Mock(stop_reason="end_turn", content=[mock.Mock(type="server_tool_use"), mock.Mock(type="text", text=reply)])
        integrations.save("anthropic_api_key", "sk-ant-test")
        with mock.patch("tracking.places.nearest_poi", return_value=near), mock.patch("anthropic.Anthropic") as api:
            api.return_value.messages.create.return_value = resp
            r = self.c.post(url).json()
            self.assertEqual([(s["name"], s["source"]) for s in r["suggestions"]], [("NMC Royal Hospital", "Map"), ("Cafe A", "AI")])
            sent = api.return_value.messages.create.call_args.kwargs
            self.assertNotIn(self.dev.name, str(sent))
            api.return_value.messages.create.side_effect = OSError("down")
            r = self.c.post(url).json()
            self.assertEqual(len(r["suggestions"]), 1)
            self.assertIn("could not be asked", r["notice"])
        loc.refresh_from_db()
        self.assertEqual(loc.custom_name, "")          # nothing is saved until someone picks a name
        viewer = Client()
        viewer.force_login(self.viewer)
        self.assertEqual(viewer.post(url).status_code, 403)

    def test_purge_keeps_trips_longer_than_records(self):
        self._simple()
        self.assertEqual(timeline.purge(30), 0)
        Visit.objects.update(arrived_utc=self.now - timedelta(days=900), departed_utc=self.now - timedelta(days=899))
        TripLog.objects.update(end_utc=self.now - timedelta(days=899))
        call_command("purge_data", verbosity=0, stdout=mock.Mock())
        self.assertEqual((Visit.objects.count(), TripLog.objects.count()), (0, 0))

    # ---- AI ----
    def test_tools(self):
        self._simple()
        self.mall.custom_name = "Yas Mall"
        self.mall.save()
        args = {"vehicle": "jeep", "date_from": self.yday, "date_to": self.yday}
        text, ok = assistant_tools.run("get_timeline", args, self.viewer)
        self.assertTrue(ok)
        self.assertEqual(json.loads(text)["totals"]["visits"], 3)
        found = json.loads(assistant_tools.run("find_visits", {**args, "place": "yas"}, self.viewer)[0])
        self.assertEqual(found["matches"], 1)
        self.assertAlmostEqual(found["newest_first"][0]["minutes"], 60, delta=2)
        pid = found["newest_first"][0]["visit"]["place_id"]
        assistant_tools.run("pin_place", {"place_id": pid}, self.viewer)
        assistant_tools.run("pin_place", {"place_id": pid}, self.viewer)
        self.assertEqual(SavedPlace.objects.get().owner, self.viewer)
        self.assertEqual(json.loads(assistant_tools.run("list_pins", {}, self.staff)[0]), {"pins": []})
        for bad in ({**args, "vehicle": "zzz"}, {**args, "date_from": "soon"}, {**args, "date_from": "2020-01-01"}):
            self.assertFalse(assistant_tools.run("get_timeline", bad, self.viewer)[1])
        self.assertFalse(assistant_tools.run("drop_tables", {}, self.viewer)[1])

    def _ask(self, q):
        return self.c.post("/api/assistant/chat/", json.dumps({"message": q, "page": "trips"}), content_type="application/json").json()

    def test_claude_looks_things_up(self):
        self._simple()
        integrations.save("anthropic_api_key", "sk-ant-test-0123456789abcdef", "ops")
        call = NS(type="tool_use", id="tu_1", name="get_timeline", input={"date_from": self.yday, "date_to": self.yday})
        with mock.patch("anthropic.Anthropic") as A:
            create = A.return_value.beta.messages.create
            create.side_effect = [NS(stop_reason="tool_use", content=[NS(type="thinking"), call]),
                                  NS(stop_reason="end_turn", content=[NS(type="text", text="Two trips.")])]
            d = self._ask("where did the jeep go yesterday?")
        self.assertEqual(d, {"reply": "Two trips.", "source": "claude"})
        msgs = create.call_args.kwargs["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])
        self.assertEqual(len(msgs[1]["content"]), 2)   # thinking goes back unchanged
        res = msgs[2]["content"][0]
        self.assertEqual((res["tool_use_id"], res["is_error"]), ("tu_1", False))
        self.assertIn('"trips": 2', res["content"])

    def test_tool_loop_ends(self):
        integrations.save("anthropic_api_key", "sk-ant-test-0123456789abcdef", "ops")
        call = NS(type="tool_use", id="t", name="list_pins", input={})
        with mock.patch("anthropic.Anthropic") as A:
            create = A.return_value.beta.messages.create
            create.return_value = NS(stop_reason="tool_use", content=[call])
            self._ask("pins?")
        self.assertEqual(create.call_count, assistant.TOOL_STEPS + 1)
        self.assertEqual(create.call_args.kwargs["tool_choice"], {"type": "none"})

    def test_declined_models_tool_calls_are_not_echoed(self):
        blocks = [NS(type="thinking"), NS(type="tool_use", id="a"), NS(type="fallback"), NS(type="tool_use", id="b")]
        self.assertEqual([b.type for b in assistant._echo(blocks)], ["fallback", "tool_use"])

    def test_answer_without_ai_key(self):
        self._simple()
        d = self._ask("where did the jeep go yesterday?")
        self.assertEqual(d["source"], "guide")
        self.assertIn("2 trip(s)", d["reply"])
        self.assertIn("visit(s)", self._ask("most visited places")["reply"])
