"""식물 탭: 일출·일몰, DLI 계산, 입력 검사, 저장소, API, 쓰기 엔드포인트 보호."""

import hashlib
import http.client
import json
import threading
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone

from stcollector import plants as pm
from stcollector.config import ConfigError
from stcollector.db import Database
from stcollector.rollup import run_rollup
from stcollector.settings import PlantSettings, RollupSettings, load_plant_settings
from stcollector.web import api, server
from tests.helpers import TempDirMixin
from tests.test_web import PASSWORD, settings

H = pm.HOUR_MS
D = pm.DAY_MS
KST = timezone(timedelta(hours=9))
DAY0 = 1_767_538_800_000          # 2026-01-05 00:00 KST
NOW = DAY0 + 10 * H + 30 * 60_000  # 10:30 KST
LUX = 1000.0
# 위도·경도 없을 때: 6~18시 낮(햇빛 계수), 나머지 밤(조명 계수). 하루 내내 1000 lux 이면
SUN_HALF = LUX * pm.SUN_FACTOR * 12 * 3600 / 1e6
LED_HALF = LUX * pm.light_factor("led_daylight") * 12 * 3600 / 1e6


def kst_day(y, m, d):
    return int(datetime(y, m, d, tzinfo=KST).timestamp() * 1000)


def reading(dev, ts, value):
    return (dev, "main", "illuminanceMeasurement", "illuminance", ts, value, None, "lux", "history", None)


def lux_device(dev="lux-1", room="방A"):
    return {"device_id": dev, "label": f"{room} 조도", "name": "조도", "room_id": room, "room_name": room,
            "location_id": "loc", "capabilities": {"illuminanceMeasurement"}}


def plant_input(**kw):
    data = {"name": "시험 식물", "preset": "tulip", "stage": "pre", "target_low": 6, "target_high": 15,
            "device_id": "lux-1", "light": "led_daylight", "watts": 9, "lamp_count": 3}
    data.update(kw)
    return data


class SunTests(unittest.TestCase):
    def length_h(self, day, lat, lon):
        rise, set_ = pm.sun_times(day, lat, lon)
        return (set_ - rise) / H

    def test_day_length_by_season(self):
        self.assertAlmostEqual(self.length_h(kst_day(2026, 6, 21), 40.0, 120.0), 15.0, delta=0.15)
        self.assertAlmostEqual(self.length_h(kst_day(2026, 12, 21), 40.0, 120.0), 9.33, delta=0.15)
        self.assertAlmostEqual(self.length_h(kst_day(2026, 3, 20), 0.0, 120.0), 12.1, delta=0.15)

    def test_times_fall_inside_kst_day(self):
        day = kst_day(2026, 6, 21)
        rise, set_ = pm.sun_times(day, 40.0, 120.0)
        self.assertTrue(day + 5 * H < rise < day + 6 * H)  # KST 5시대
        self.assertTrue(day + 20 * H < set_ < day + 21 * H)  # KST 20시대

    def test_polar(self):
        self.assertEqual(pm.sun_times(kst_day(2026, 6, 21), 80.0, 120.0), "day")
        self.assertEqual(pm.sun_times(kst_day(2026, 12, 21), 80.0, 120.0), "night")

    def test_daynight_default_and_split(self):
        sky = pm.DayNight(None, None)
        self.assertFalse(sky.located)
        self.assertEqual(sky.day_ms(DAY0, DAY0 + H), 0)
        self.assertEqual(sky.day_ms(DAY0 + 12 * H, DAY0 + 13 * H), H)
        self.assertEqual(sky.day_ms(DAY0 + 17 * H + H // 2, DAY0 + 18 * H + H // 2), H // 2)
        polar = pm.DayNight(80.0, 120.0)
        self.assertEqual(polar.day_ms(kst_day(2026, 6, 21) + 2 * H, kst_day(2026, 6, 21) + 3 * H), H)


class DliMathTests(unittest.TestCase):
    sky = pm.DayNight(None, None)
    led = pm.light_factor("led_daylight")

    def full_day(self, day, lux=LUX):
        return {day + h * H: (lux, H, H) for h in range(24)}

    def test_full_day(self):
        out = pm.daily_dli(self.full_day(DAY0), [DAY0], self.sky, self.led)[DAY0]
        self.assertAlmostEqual(out.day_mol, SUN_HALF, places=6)
        self.assertAlmostEqual(out.night_mol, LED_HALF, places=6)
        self.assertAlmostEqual(out.coverage, 1.0)

    def test_missing_hours_are_not_filled(self):
        hours = self.full_day(DAY0)
        for h in range(6):
            hours[DAY0 + h * H] = (None, 0, H)
        out = pm.daily_dli(hours, [DAY0], self.sky, self.led)[DAY0]
        self.assertAlmostEqual(out.coverage, 18 / 24)
        self.assertAlmostEqual(out.night_mol, LED_HALF / 2, places=6)

    def test_forecast_and_profile(self):
        hours = {}
        for d in range(7):
            hours.update(self.full_day(DAY0 - (d + 1) * D))
        profile = pm.hour_profile(hours, DAY0 - 7 * D, DAY0, self.sky, self.led)
        self.assertEqual(len(profile), 24)
        today = pm.daily_dli({DAY0 + h * H: (LUX, H, H) for h in range(10)}, [DAY0], self.sky, self.led)[DAY0]
        fc = pm.forecast(today, DAY0 + 10 * H, profile)
        self.assertAlmostEqual(fc, SUN_HALF + LED_HALF, places=6)
        del profile[20]
        self.assertIsNone(pm.forecast(today, DAY0 + 10 * H, profile))

    def test_verdict(self):
        self.assertEqual(pm.verdict(3.9, 4, 10), "low")
        self.assertEqual(pm.verdict(4, 4, 10), "ok")
        self.assertEqual(pm.verdict(10.1, 4, 10), "high")
        self.assertIsNone(pm.verdict(None, 4, 10))

    def test_presets_are_consistent(self):
        for key, p in pm.PRESETS.items():
            for stage in p["stages"]:
                self.assertLess(stage[2], stage[3], key)
                self.assertLessEqual(stage[3], pm.DLI_MAX, key)
        self.assertEqual([s[0] for s in pm.PRESETS["tulip"]["stages"]], ["pre", "bloom", "post"])
        self.assertEqual(pm.stage_of("tulip", "post")[2:4], (12.0, 25.0))


class ValidateTests(unittest.TestCase):
    devices = {"lux-1"}

    def bad(self, **kw):
        with self.assertRaises(pm.PlantError):
            pm.validate(plant_input(**kw), self.devices)

    def test_valid(self):
        v = pm.validate(plant_input(name="  시험\n식물\x00 "), self.devices)
        self.assertEqual(v["name"], "시험 식물")
        self.assertEqual((v["target_low"], v["target_high"], v["lamp_count"]), (6.0, 15.0, 3))
        v = pm.validate(plant_input(preset="custom", stage="x", device_id="", watts="", lamp_count=None), self.devices)
        self.assertEqual((v["stage"], v["device_id"], v["watts"], v["lamp_count"]), (None, None, None, None))

    def test_rejects(self):
        self.bad(name="")
        self.bad(name="가" * 41)
        self.bad(preset="cactus")
        self.bad(stage="later")
        self.bad(target_low=15, target_high=6)
        self.bad(target_high=500)
        self.bad(target_low="6")
        self.bad(target_low=True)
        self.bad(target_low=float("nan"))
        self.bad(device_id="other")
        self.bad(device_id="' OR 1=1--")
        self.bad(light="sun")
        self.bad(lamp_count=2.5)
        self.bad(watts=-1)
        with self.assertRaises(pm.PlantError):
            pm.validate(["x"], self.devices)


class StoreTests(TempDirMixin, unittest.TestCase):
    def test_crud_and_limit(self):
        store = pm.PlantStore(self.tmp / "plants" / "plants.db", clock=lambda: 1000.0)
        values = pm.validate(plant_input(), {"lux-1"})
        p = store.save(values)
        self.assertEqual((p["name"], p["updated_ms"], store.version), ("시험 식물", 1_000_000, 1))
        p2 = store.save({**values, "name": "바뀐 이름"}, p["id"])
        self.assertEqual((p2["id"], p2["name"]), (p["id"], "바뀐 이름"))
        with self.assertRaises(pm.PlantError):
            store.save(values, 999)
        self.assertTrue(store.delete(p["id"]))
        self.assertFalse(store.delete(p["id"]))
        self.assertEqual(store.list(), [])
        for _ in range(pm.MAX_PLANTS):
            store.save(values)
        with self.assertRaises(pm.PlantError):
            store.save(values)

    def test_path_is_beside_sensor_db(self):
        self.assertEqual(pm.plants_db_path(self.tmp / "sensors.db"), self.tmp / "plants" / "plants.db")


class SettingsTests(TempDirMixin, unittest.TestCase):
    def load(self, text):
        path = self.tmp / "c.toml"
        path.write_text(text, encoding="utf-8")
        return load_plant_settings(path)

    def test_load(self):
        self.assertEqual(self.load(""), PlantSettings())
        self.assertEqual(self.load("[plants]\nlatitude = 10.5\nlongitude = -20\n"), PlantSettings(10.5, -20.0))
        for text in ("[plants]\nlatitude = 10\n", "[plants]\nlatitude = 91\nlongitude = 0\n",
                     "[plants]\nlatitude = 0\nlongitude = 181\n", "[plants]\nlatitude = '1'\nlongitude = 1\n"):
            with self.assertRaises(ConfigError, msg=text):
                self.load(text)

    def test_example_has_no_coordinates(self):
        from pathlib import Path
        text = (Path(__file__).resolve().parent.parent / "config.example.toml").read_text("utf-8")
        self.assertEqual(load_plant_settings(Path(__file__).resolve().parent.parent / "config.example.toml"),
                         PlantSettings())
        self.assertIn("[plants]", text)


class ApiTests(TempDirMixin, unittest.TestCase):
    """8일 전부터 지금(10:30)까지 10분마다 1000 lux. 지금 시각 앞 몇 시간은 집계 전 원본으로 계산된다."""

    def setUp(self):
        super().setUp()
        self.path = self.tmp / "sensors.db"
        self.db = Database(self.path)
        self.db.upsert_devices([lux_device()])
        step = 10 * 60_000
        self.db.insert_readings([reading("lux-1", t, LUX) for t in range(DAY0 - 8 * D, NOW + 1, step)])
        run_rollup(self.db, RollupSettings(retention_days=0), now_ms=NOW - 3 * H)
        self.store = pm.PlantStore(pm.plants_db_path(self.path))

    def tearDown(self):
        self.db.close()
        super().tearDown()

    def ctx(self, plant_settings=None):
        return api.Context(self.db.conn, NOW, self.path, plants=self.store, plant_settings=plant_settings)

    def add(self, **kw):
        return self.store.save(pm.validate(plant_input(**kw), {"lux-1"}))

    def test_dli(self):
        p = self.add(preset="foliage", stage="all", target_low=4, target_high=10)
        d = api.plant_dli(self.ctx(), {"id": str(p["id"]), "days": "14"})
        self.assertTrue(d["has_data"])
        self.assertEqual(len(d["bars"]), 14)
        full = SUN_HALF + LED_HALF
        yesterday = d["bars"][-2]
        self.assertAlmostEqual(yesterday["total"], full, places=2)
        self.assertAlmostEqual(yesterday["coverage"], 1.0, places=2)
        self.assertEqual(d["bars"][0]["total"], 0)  # 데이터가 없던 날은 0 + coverage 0
        self.assertEqual(d["bars"][0]["coverage"], 0)
        # 오늘 0~10:30: 밤 6시간(조명 계수) + 낮 4.5시간(햇빛 계수). 마지막 세 시간은 원본에서 계산
        expect = LUX * (6 * 3600 * pm.light_factor("led_daylight") + 4.5 * 3600 * pm.SUN_FACTOR) / 1e6
        self.assertAlmostEqual(d["today"]["so_far"], expect, places=2)
        self.assertAlmostEqual(d["today"]["forecast"], full, places=2)
        self.assertEqual(d["recent"]["days"], 7)
        self.assertAlmostEqual(d["recent"]["avg"], full, places=2)
        self.assertAlmostEqual(d["recent"]["day_share"], SUN_HALF / full, places=2)
        self.assertEqual(d["recent"]["verdict"], "low")
        self.assertEqual(d["plant"]["target_source"], "estimated")
        self.assertFalse(d["sun"]["located"])

    def test_located_and_target_source(self):
        p = self.add(target_low=5)
        d = api.plant_dli(self.ctx(PlantSettings(0.0, 120.0)), {"id": str(p["id"])})
        self.assertTrue(d["sun"]["located"])
        self.assertLess(d["sun"]["sunrise"], d["sun"]["sunset"])
        self.assertEqual(d["plant"]["target_source"], "user")
        self.assertEqual(len(d["bars"]), 30)
        q = self.add()
        self.assertEqual(api.plant_dli(self.ctx(), {"id": str(q["id"])})["plant"]["target_source"], "estimated")

    def test_no_sensor_and_bad_input(self):
        p = self.add(device_id="")
        d = api.plant_dli(self.ctx(), {"id": str(p["id"])})
        self.assertFalse(d["has_data"])
        for params in ({"id": "x"}, {"id": "999"}, {"id": str(p["id"]), "days": "7"}):
            with self.assertRaises(api.BadRequest):
                api.plant_dli(self.ctx(), params)

    def test_info(self):
        self.add()
        info = api.plants_info(self.ctx(), {})
        self.assertEqual([s["id"] for s in info["sensors"]], ["lux-1"])
        self.assertEqual(len(info["plants"]), 1)
        self.assertIn("tulip", [p["key"] for p in info["presets"]])
        self.assertEqual(info["sun_factor"], pm.SUN_FACTOR)


class WriteEndpointTests(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.db_path = self.tmp / "s.db"
        db = Database(self.db_path)
        db.upsert_devices([lux_device()])
        db.insert_readings([reading("lux-1", DAY0, LUX)])
        run_rollup(db, RollupSettings(retention_days=0), now_ms=DAY0 + 2 * H)  # 센서 목록은 집계 계열에서 온다
        db.close()
        self.app = server.App(self.db_path, settings())
        self.srv = server.Server(("127.0.0.1", 0), self.app)
        self.port = self.srv.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(5)
        super().tearDown()

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        hdrs = dict(r.getheaders())
        c.close()
        return r.status, hdrs, data

    def login(self):
        _, hdrs, _ = self.req("POST", "/login", urllib.parse.urlencode({"password": PASSWORD}))
        return hdrs["Set-Cookie"].split(";")[0]

    def post(self, path, data, cookie=None, **headers):
        h = {"Content-Type": "application/json", "Origin": self.origin}
        if cookie:
            h["Cookie"] = cookie
        h.update(headers)
        h = {k: v for k, v in h.items() if v is not None}
        body = data if isinstance(data, (str, bytes)) else json.dumps(data)
        status, _, raw = self.req("POST", path, body, h)
        return status, json.loads(raw) if raw.startswith(b"{") else raw

    def sensor_db_hash(self):
        return hashlib.sha256(self.db_path.read_bytes()).hexdigest()

    def test_requires_login_and_same_origin(self):
        self.assertEqual(self.post("/api/plants/save", plant_input())[0], 401)
        cookie = self.login()
        self.assertEqual(self.post("/api/plants/save", plant_input(), cookie, Origin=None)[0], 403)
        self.assertEqual(self.post("/api/plants/save", plant_input(), cookie, Origin="http://evil.example")[0], 403)
        self.assertEqual(self.post("/api/plants/save", plant_input(), cookie, **{"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.post("/api/plants/save", "name=x", cookie,
                                   **{"Content-Type": "application/x-www-form-urlencoded"})[0], 415)
        self.assertEqual(self.post("/api/plants/save", "{" * 10, cookie)[0], 400)
        self.assertEqual(self.post("/api/plants/save", "a" * 5000, cookie)[0], 413)
        self.assertEqual(self.app.plants.list(), [])

    def test_save_edit_delete(self):
        cookie = self.login()
        before = self.sensor_db_hash()
        status, _, raw = self.req("GET", "/api/plants", headers={"Cookie": cookie})
        self.assertEqual((status, json.loads(raw)["plants"]), (200, []))
        status, body = self.post("/api/plants/save", plant_input(), cookie, **{"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(status, 200)
        pid = body["plant"]["id"]
        # 쓰고 나면 캐시가 무효화되어 바로 보인다
        _, _, raw = self.req("GET", "/api/plants", headers={"Cookie": cookie})
        self.assertEqual([p["name"] for p in json.loads(raw)["plants"]], ["시험 식물"])
        status, body = self.post("/api/plants/save", plant_input(id=pid, name="바뀜"), cookie)
        self.assertEqual((status, body["plant"]["name"]), (200, "바뀜"))
        status, body = self.post("/api/plants/save", plant_input(device_id="nope"), cookie)
        self.assertEqual(status, 400)
        self.assertIn("센서", body["error"])
        status, _, raw = self.req("GET", f"/api/plant-dli?id={pid}", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertEqual(self.post("/api/plants/delete", {"id": pid}, cookie)[0], 200)
        self.assertEqual(self.post("/api/plants/delete", {"id": pid}, cookie)[0], 400)
        self.assertEqual(self.post("/api/plants/delete", {"id": "1; DROP"}, cookie)[0], 400)
        # 수집 DB 는 그대로, 식물 설정은 옆 plants/ 폴더에
        self.assertEqual(self.sensor_db_hash(), before)
        self.assertTrue((self.tmp / "plants" / "plants.db").exists())

    def test_other_post_paths_still_404(self):
        cookie = self.login()
        self.assertEqual(self.post("/api/plants", plant_input(), cookie)[0], 404)


if __name__ == "__main__":
    unittest.main()
