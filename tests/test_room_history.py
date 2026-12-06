"""방 이력(device_rooms)으로 방 단위 화면 나누기: 이동 전 값은 이전 방, 뒤 값은 새 방.

경계 규칙: 시간 칸은 칸 시작 시각의 방. 일·주 칸 안에 경계가 있으면 시간 칸으로 방별로 나눠 다시 계산한다.
"""

import unittest

from stcollector.db import Database
from stcollector.rollup import DAY_MS, HOUR_MS, RoomHistory, ceil_hour, kst_day_start, run_rollup
from stcollector.settings import RollupSettings
from stcollector.web import api
from tests.helpers import TempDirMixin

M = 60_000
NOW = 1_767_538_800_000 + 20 * HOUR_MS + 30 * M  # KST 20:30
DAY0 = kst_day_start(NOW)
MOVE = DAY0 - DAY_MS + 14 * HOUR_MS + 30 * M  # 어제 14:30 (KST)
START = DAY0 - 2 * DAY_MS


def device(dev_id, room, caps):
    return {"device_id": dev_id, "label": f"기기 {dev_id}", "name": "기기", "room_id": room, "room_name": room,
            "location_id": "loc", "capabilities": set(caps)}


def readings(dev, cap, attr, value_at, start=START, end=NOW, step=10 * M, unit=None, text=False):
    rows = []
    for ts in range(start, end, step):
        v = value_at(ts)
        rows.append((dev, "main", cap, attr, ts, None if text else v, v if text else None, unit, "history", None))
    return rows


class RoomHistoryTests(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.path = self.tmp / "sensors.db"
        self.db = Database(self.path)
        TH = ["temperatureMeasurement", "relativeHumidityMeasurement"]
        # th-1: 방A → (MOVE) 방B. th-2: 방B → (MOVE) 방C (같은 때 바꿔 단 것처럼). 지금 방은 devices 에
        self.db.upsert_devices([device("th-1", "방B", TH), device("th-2", "방C", TH),
                                device("lx-1", "방B", ["illuminanceMeasurement"]),
                                device("occ-1", "방B", ["presenceSensor"])])
        self.set_history("th-1", [(0, "방A"), (MOVE, "방B")])
        self.set_history("th-2", [(0, "방B"), (MOVE, "방C")])
        self.set_history("lx-1", [(0, "방A"), (MOVE, "방B")])
        self.set_history("occ-1", [(0, "방B")])
        rows = []
        rows += readings("th-1", "temperatureMeasurement", "temperature", lambda t: 20.0 if t < MOVE else 25.0, unit="C")
        rows += readings("th-1", "relativeHumidityMeasurement", "humidity", lambda t: 50.0, unit="%")
        rows += readings("th-2", "temperatureMeasurement", "temperature", lambda t: 18.0, unit="C")
        rows += readings("lx-1", "illuminanceMeasurement", "illuminance", lambda t: 100.0, unit="lux")
        rows += readings("occ-1", "presenceSensor", "presence", lambda t: "present", text=True)
        self.db.insert_readings(rows)
        run_rollup(self.db, RollupSettings(retention_days=0), now_ms=NOW)

    def tearDown(self):
        self.db.close()
        super().tearDown()

    def set_history(self, dev, rows):
        with self.db.conn:
            self.db.conn.execute("DELETE FROM device_rooms WHERE device_id=?", (dev,))
            self.db.conn.executemany(
                "INSERT INTO device_rooms(device_id, from_ms, room_id, room_name, source) VALUES(?,?,?,?,?)",
                [(dev, f, r, r, "initial" if f == 0 else "manual") for f, r in rows])

    def ctx(self):
        return api.Context(self.db.conn, NOW, self.path)

    def by_name(self, d):
        return {x["name"]: x for x in d["series"]}

    def test_periods_use_bucket_start_rule(self):
        h = RoomHistory(self.db.conn)
        self.assertEqual([(a, p) for a, _, p, _ in h.periods("th-1")], [(0, "방A"), (ceil_hour(MOVE), "방B")])
        self.assertEqual(h.place_at("th-1", MOVE - MOVE % HOUR_MS), "방A")  # 14시 칸은 이전 방
        self.assertEqual(h.place_at("th-1", ceil_hour(MOVE)), "방B")

    def test_hour_trend_split_at_move(self):
        d = api.series(self.ctx(), {"metric": "temperature", "period": "24h"})
        rooms = self.by_name(d)
        self.assertEqual(sorted(rooms), ["방A", "방B", "방C"])
        b = d["buckets"]
        hour14 = b.index(MOVE - MOVE % HOUR_MS)
        a_vals = rooms["방A"]["avg"]
        self.assertEqual(a_vals[hour14 - 1], 20.0)
        self.assertEqual(a_vals[hour14], 22.5)  # 14:30 이동: 14시 칸(반은 25도)은 이전 방
        self.assertIsNone(a_vals[hour14 + 1])
        # 방B: 이동 전에는 th-2 의 18도, 이동 뒤에는 th-1 의 25도로 끊기지 않고 이어진다
        b_vals = rooms["방B"]["avg"]
        self.assertEqual(b_vals[hour14], 18.0)
        self.assertEqual(b_vals[hour14 + 1], 25.0)
        self.assertTrue(all(v is not None for v in b_vals[b.index(START):]))
        self.assertIsNone(rooms["방C"]["avg"][hour14])
        self.assertEqual(rooms["방C"]["avg"][hour14 + 1], 18.0)

    def test_day_bucket_with_boundary_is_split_by_hours(self):
        d = api.series(self.ctx(), {"metric": "temperature", "period": "month"})
        rooms = self.by_name(d)
        i = d["buckets"].index(DAY0 - DAY_MS)
        # 0~14시(15칸)는 방A, 15~23시(9칸)는 방B. coverage 는 하루 전체 대비라서 둘을 더하면 1
        self.assertEqual(rooms["방A"]["avg"][i], round((14 * 20 + 22.5) / 15, 1))
        self.assertEqual(rooms["방A"]["coverage"][i], round(15 / 24, 2))
        self.assertEqual((rooms["방A"]["min"][i], rooms["방A"]["max"][i]), (20.0, 25.0))
        # 방B 의 그날: th-2(0~14시, 18도)와 th-1(15~23시, 25도)이 이어져 한 칸이 된다
        self.assertEqual(rooms["방B"]["coverage"][i], 1.0)
        self.assertEqual(rooms["방B"]["avg"][i], round((15 * 18 + 9 * 25) / 24, 1))
        self.assertEqual(rooms["방A"]["avg"][i - 1], 20.0)  # 경계 없는 칸은 일 집계 그대로
        self.assertIsNone(rooms["방A"]["avg"][i + 1])

    def test_dewpoint_pairs_by_room_at_that_time(self):
        d = api.series(self.ctx(), {"metric": "dewpoint", "period": "24h"})
        rooms = self.by_name(d)
        self.assertEqual(sorted(rooms), ["방A", "방B"])  # 방C(th-2)는 습도가 없다
        hour14 = d["buckets"].index(MOVE - MOVE % HOUR_MS)
        self.assertIsNone(rooms["방B"]["avg"][hour14])  # 이동 전 방B 습도계 없음 (th-2 는 습도 없음)
        self.assertAlmostEqual(rooms["방B"]["avg"][hour14 + 1], round(api.dew_point(25.0, 50.0), 1))

    def test_missing_table_falls_back_to_current_room(self):
        with self.db.conn:
            self.db.conn.execute("DROP TABLE device_rooms")
        ctx = self.ctx()
        self.assertEqual(ctx.room_history.periods("th-1")[0][:3], (0, 1 << 62, "방B"))
        d = api.series(ctx, {"metric": "temperature", "period": "24h"})
        self.assertEqual(sorted(self.by_name(d)), ["방B", "방C"])
        self.assertEqual(ctx.rooms(), ["방B", "방C"])

    def test_device_without_rows_uses_current_room(self):
        with self.db.conn:
            self.db.conn.execute("DELETE FROM device_rooms WHERE device_id='th-2'")
        self.assertEqual(RoomHistory(self.db.conn).periods("th-2")[0][2], "방C")

    def test_rename_keeps_one_room(self):
        # 방 이름만 바뀐 경우: 같은 room_id 는 지금 이름 하나로 이어진다
        with self.db.conn:
            self.db.conn.execute("UPDATE devices SET room_name='새이름' WHERE room_id='방B'")
        h = RoomHistory(self.db.conn)
        self.assertEqual([p for _, _, p, _ in h.periods("th-1")], ["방A", "새이름"])
        self.assertEqual([p for _, _, p, _ in h.periods("th-2")], ["새이름", "방C"])

    def test_colors_include_past_rooms(self):
        ctx = self.ctx()
        self.assertEqual(ctx.rooms(), ["방A", "방B", "방C"])
        d = api.series(ctx, {"metric": "temperature", "period": "24h"})
        colors = {x["name"]: x["color"] for x in d["series"]}
        self.assertEqual(colors, {"방A": 0, "방B": 1, "방C": 2})
        cards = {c["name"]: c["color"] for c in api.summary(ctx, {})["rooms"]}
        self.assertEqual(cards, {"방B": 1, "방C": 2})  # 카드는 지금 방만, 색은 차트와 같다

    def test_other_rooms_listed_for_older_chunks(self):
        # 값이 없는 묶음에도 그 기기들이 있던 방을 싣는다 (범례·방 선택에 미리, 끌면 값이 나온다)
        d = api.series(self.ctx(), {"metric": "temperature", "period": "24h", "end": str(START)})
        self.assertFalse(any(v is not None for x in d["series"] for v in x["avg"]))
        self.assertEqual([(x["name"], x["color"]) for x in d["other_rooms"]], [("방A", 0), ("방B", 1), ("방C", 2)])
        now = {x["name"] for x in api.series(self.ctx(), {"metric": "temperature", "period": "24h"})["other_rooms"]}
        self.assertEqual(now, set())  # 최신 묶음에는 세 방 모두 값이 있다

    def test_today_range_only_since_move(self):
        # 오늘 아침에 옮겨 온 기기: 이 방의 오늘 최저·최고는 옮긴 뒤 값만
        moved = DAY0 + 5 * HOUR_MS
        self.set_history("th-2", [(0, "방B"), (moved, "방C")])
        with self.db.conn:
            self.db.conn.execute("UPDATE readings SET value_num=10 WHERE device_id='th-2' AND ts_ms<?", (moved,))
        run_rollup(self.db, RollupSettings(retention_days=0), now_ms=NOW, full=True)
        rooms = {c["name"]: c for c in api.summary(self.ctx(), {})["rooms"]}
        self.assertEqual(rooms["방C"]["temperature"]["today_min"], 18.0)

    def test_lux_occupancy_pairs_by_period(self):
        rows = self.db.conn.execute("SELECT DISTINCT bucket_start FROM lux_occ_hour WHERE occ_device_id='occ-1'").fetchall()
        self.assertTrue(rows)
        self.assertGreaterEqual(min(r[0] for r in rows), ceil_hour(MOVE))  # 조도 센서가 방B 로 온 뒤만 짝
        ctx = self.ctx()
        b = api.lux_dist(ctx, {"room": "방B", "period": "week", "scope": "occupied"})
        self.assertTrue(b["occupancy_available"])
        self.assertTrue(b["has_data"])
        a = api.lux_dist(ctx, {"room": "방A", "period": "week"})
        self.assertFalse(a["occupancy_available"])  # 방A 에는 재실 센서가 없었다
        # 방A 전체 시간 = 이동 전(14시 칸까지)만, 방B = 15시 칸부터
        a_hours = (ceil_hour(MOVE) - START) / HOUR_MS
        self.assertAlmostEqual(a["total_hours"], a_hours, places=0)
        all_b = api.lux_dist(ctx, {"room": "방B", "period": "week"})
        self.assertAlmostEqual(all_b["total_hours"], (ctx.closed_until - ceil_hour(MOVE)) / HOUR_MS, places=0)
        self.assertEqual(api.meta(ctx, {})["lux_rooms"], ["방A", "방B"])
        occ = {x["name"]: x for x in api.occupancy(ctx, {"period": "month"})["devices"]}
        self.assertEqual(occ["방B"]["lux_room"], "방B")

    def test_pairs_follow_history_change_on_full_rollup(self):
        # 나중에 이동 시각을 앞당겨 고치면 전체 집계 뒤 짝 행도 따라간다
        earlier = MOVE - 12 * HOUR_MS
        self.set_history("lx-1", [(0, "방A"), (earlier, "방B")])
        run_rollup(self.db, RollupSettings(retention_days=0), now_ms=NOW, full=True)
        first = self.db.conn.execute("SELECT MIN(bucket_start) FROM lux_occ_hour WHERE occ_device_id='occ-1'").fetchone()[0]
        self.assertEqual(first, ceil_hour(earlier))

    def test_device_screens_stay_device_based(self):
        devices = {d["id"]: d for d in api.status(self.ctx(), {})["devices"]}
        self.assertEqual(devices["th-1"]["room"], "방B")  # 지금 방만
        self.assertEqual(devices["th-2"]["room"], "방C")
        temps = [x["id"] for x in api.meta(self.ctx(), {})["sensors"]["temperature"]]
        self.assertEqual(sorted(temps), ["th-1", "th-2"])  # 시스템 탭 비교 센서는 기기 단위

    def test_unknown_room_is_rejected(self):
        with self.assertRaises(api.BadRequest):
            api.lux_dist(self.ctx(), {"room": "없는 방"})


if __name__ == "__main__":
    unittest.main()
