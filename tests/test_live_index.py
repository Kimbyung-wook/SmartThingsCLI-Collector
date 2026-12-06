"""첫 집계 전 새 기기: 현재값 화면(요약 방 카드, 공기질, 상태 센서 목록)에 보이고, 집계 뒤 중복·다른 선택이 없다."""

import unittest

from stcollector.db import Database
from stcollector.rollup import run_rollup
from stcollector.settings import RollupSettings
from stcollector.web import api
from tests.helpers import TempDirMixin

H = 3_600_000
NOW = 1_767_538_800_000 + 30 * 60_000  # 정시 30분 뒤
T0 = NOW - NOW % H - 3 * H

PV28 = ["carbonDioxideMeasurement", "fineDustSensor", "dustSensor", "temperatureMeasurement",
        "relativeHumidityMeasurement"]


def device(dev_id, room, caps, label=None):
    return {"device_id": dev_id, "label": label or f"{room} 기기", "name": "기기", "room_id": room,
            "room_name": room, "location_id": "loc", "capabilities": set(caps)}


def reading(dev, cap, attr, ts, num, unit=None, component="main"):
    return (dev, component, cap, attr, ts, num, None, unit, "history", None)


class LiveIndexTests(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.path = self.tmp / "sensors.db"
        self.db = Database(self.path)
        # 이미 집계된 기기: 방A 온습도
        self.db.upsert_devices([device("th-1", "방A", ["temperatureMeasurement", "relativeHumidityMeasurement"])])
        self.db.insert_readings([reading("th-1", "temperatureMeasurement", "temperature", T0 + i * 600_000, 21.0, "C")
                                 for i in range(12)])
        run_rollup(self.db, RollupSettings(retention_days=0), now_ms=NOW)

    def tearDown(self):
        self.db.close()
        super().tearDown()

    def ctx(self):
        return api.Context(self.db.conn, NOW, self.path)

    def add_air_device(self, ts=NOW - 10 * 60_000):
        """새 공기질 기기 (첫 집계 전). 같은 PM2.5 를 두 capability 로 보내고 온습도도 보낸다."""
        self.db.upsert_devices([device("air-2", "방B", PV28, label="공기질 2")])
        self.db.insert_readings([
            reading("air-2", "fineDustSensor", "fineDustLevel", ts, 12, "μg/m^3"),
            reading("air-2", "dustSensor", "fineDustLevel", ts, 13, "μg/m^3"),
            reading("air-2", "carbonDioxideMeasurement", "carbonDioxide", ts, 640, "ppm"),
            reading("air-2", "temperatureMeasurement", "temperature", ts, 24.0, "C"),
            reading("air-2", "relativeHumidityMeasurement", "humidity", ts, 45, "%"),
        ])

    def picked(self, index):
        return {attr: sorted((s.device_id, s.capability, s.component) for s in items) for attr, items in index.items()}

    def test_new_device_visible_before_first_rollup(self):
        self.add_air_device()
        ctx = self.ctx()
        self.assertNotIn("fineDustLevel", ctx.index)  # 차트용 목록에는 아직 없다
        rooms = {c["name"]: c for c in api.summary(ctx, {})["rooms"]}
        self.assertEqual(rooms["방B"]["air"]["fineDustLevel"]["now"], 12)  # fineDustSensor 가 우선
        self.assertEqual(rooms["방B"]["air"]["carbonDioxide"]["now"], 640)
        self.assertNotIn("temperature", rooms["방B"])  # 공기질 기기 온습도는 방별 온습도에 넣지 않는다
        air = api.air(ctx, {})
        self.assertEqual([m["key"] for m in air["metrics"]][:2], ["fineDustLevel", "carbonDioxide"])
        self.assertEqual(air["rooms"][0]["values"]["fineDustLevel"]["unit"], "μg/m³")
        devices = {d["id"]: d for d in api.status(ctx, {})["devices"]}
        self.assertTrue(devices["air-2"]["pending"])
        self.assertFalse(devices["th-1"]["pending"])
        self.assertEqual(devices["air-2"]["name"], "공기질 2")

    def test_same_choice_and_no_duplicates_after_rollup(self):
        self.add_air_device()
        before = self.picked(self.ctx().live_index)
        run_rollup(self.db, RollupSettings(retention_days=0), now_ms=NOW + H)
        ctx = self.ctx()
        self.assertEqual(self.picked(ctx.index), before)
        self.assertEqual(self.picked(ctx.live_index), before)
        self.assertFalse(any(s.pending for items in ctx.live_index.values() for s in items))
        names = [d["id"] for d in api.status(ctx, {})["devices"]]
        self.assertEqual(sorted(names), ["air-2", "th-1"])
        rooms = [c["name"] for c in api.summary(ctx, {})["rooms"]]
        self.assertEqual(rooms, sorted(set(rooms)))

    def test_new_component_on_known_device_uses_same_rank(self):
        # 이미 집계된 기기에 다른 컴포넌트의 같은 속성이 새로 오면 main 을 그대로 쓴다
        self.db.insert_readings([reading("th-1", "temperatureMeasurement", "temperature", NOW - 60_000, 30.0, "C",
                                         component="sub")])
        ctx = self.ctx()
        [t] = ctx.live_index["temperature"]
        self.assertEqual((t.component, t.pending), ("main", False))

    def test_new_temperature_sensor_in_summary_and_rooms(self):
        self.db.upsert_devices([device("th-2", "방C", ["temperatureMeasurement"])])
        self.db.insert_readings([reading("th-2", "temperatureMeasurement", "temperature", NOW - 60_000, 19.5, "C")])
        ctx = self.ctx()
        self.assertEqual(ctx.rooms(), ["방A", "방C"])
        rooms = {c["name"]: c for c in api.summary(ctx, {})["rooms"]}
        self.assertEqual(rooms["방C"]["temperature"]["now"], 19.5)
        # 추세 차트는 집계 테이블을 읽으므로 첫 집계 뒤에 나온다
        trend = api.series(ctx, {"metric": "temperature", "period": "24h"})
        self.assertEqual([x["id"] for x in trend["series"]], ["방A"])
        self.assertEqual(trend["pending"], ["방C"])  # 화면 안내: 첫 집계 뒤 차트에 나온다

    def test_room_rename_shows_without_rollup(self):
        # 앱에서 방을 옮긴 뒤 기기 목록 새로고침 → devices 표만 바뀐다. 집계 전에도 새 방으로 보인다
        self.db.upsert_devices([device("th-1", "방Z", ["temperatureMeasurement", "relativeHumidityMeasurement"])])
        ctx = self.ctx()
        self.assertIn("방Z", ctx.rooms())  # 방 이력이 있으면 예전 방(방A)도 색 순서에 남는다
        self.assertEqual([c["name"] for c in api.summary(ctx, {})["rooms"]], ["방Z"])
        self.assertEqual(api.status(ctx, {})["devices"][0]["room"], "방Z")

    def test_query_plan_uses_keys(self):
        plan = " ".join(r[3] for r in self.db.conn.execute(
            "EXPLAIN QUERY PLAN SELECT unit FROM readings WHERE device_id=? AND component=? AND capability=? "
            "AND attribute=? ORDER BY ts_ms DESC LIMIT 1", ("a", "b", "c", "d")))
        self.assertIn("PRIMARY KEY", plan)
        self.assertNotIn("SCAN readings", plan)


if __name__ == "__main__":
    unittest.main()
