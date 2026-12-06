"""기기 방 이력(device_rooms): 이전, 기기 목록 갱신 때 기록, 사람이 넣는 지난 이동(rooms 명령)."""

import contextlib
import io
import sqlite3
import unittest
from unittest import mock

from stcollector import __main__ as cli
from stcollector import rooms as R
from stcollector.collector import Collector
from stcollector.db import Database

from .helpers import TempDirMixin, make_config

NOW = 1_800_000_000.0
NOW_MS = int(NOW * 1000)
T_MOVE = R.parse_kst("2026-11-24 22:00")


def dev(device_id="d1", room_id="rB", room_name="방B", label="가짜 온습도"):
    return {"device_id": device_id, "label": label, "name": "fake", "room_id": room_id, "room_name": room_name,
            "location_id": "loc-1", "capabilities": {"temperatureMeasurement"}}


def rows(db, device_id="d1"):
    return [(r["from_ms"], r["room_id"], r["room_name"], r["source"]) for r in db.device_rooms(device_id)]


class TimeTest(unittest.TestCase):
    def test_parse_and_format_kst(self):
        self.assertEqual(T_MOVE, 1_795_525_200_000)  # 2026-11-24 13:00 UTC
        self.assertEqual(R.parse_kst("2026-11-24T22:00"), T_MOVE)
        self.assertEqual(R.format_kst(T_MOVE), "2026-11-24 22:00")
        self.assertEqual(R.format_kst(0), "처음부터")
        for bad in ("2026-11-24", "11-24 22:00", "2026-02-30 10:00"):
            with self.assertRaises(R.RoomsError):
                R.parse_kst(bad)


class MigrationTest(TempDirMixin, unittest.TestCase):
    def test_existing_devices_get_current_room_from_start(self):
        path = self.tmp / "s.db"
        db = Database(path)
        db.upsert_devices([dev(), dev("d2", "rA", "방A")], now_ms=NOW_MS)
        db.conn.execute("DELETE FROM device_rooms")  # 표가 생기기 전의 DB
        db.conn.commit()
        db.close()
        db = Database(path)
        try:
            self.assertEqual(rows(db), [(0, "rB", "방B", "initial")])
            self.assertEqual(rows(db, "d2"), [(0, "rA", "방A", "initial")])
            self.assertEqual(db.get_meta("schema_version"), "3")
            Database(path).close()  # 다시 열어도 그대로
            self.assertEqual(len(db.device_rooms()), 2)
        finally:
            db.close()


class RefreshTest(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.db = Database(self.tmp / "s.db")

    def tearDown(self):
        self.db.close()
        super().tearDown()

    def test_new_device_starts_from_zero(self):
        self.db.upsert_devices([dev()], now_ms=NOW_MS)
        self.assertEqual(rows(self.db), [(0, "rB", "방B", "initial")])

    def test_same_room_adds_nothing(self):
        self.db.upsert_devices([dev()], now_ms=NOW_MS)
        self.db.upsert_devices([dev()], now_ms=NOW_MS + 1000)
        self.assertEqual(len(rows(self.db)), 1)

    def test_room_change_adds_refresh_row_and_keeps_current_room(self):
        self.db.upsert_devices([dev()], now_ms=NOW_MS)
        self.db.upsert_devices([dev(room_id="rC", room_name="방C")], now_ms=NOW_MS + 5000)
        self.assertEqual(rows(self.db), [(0, "rB", "방B", "initial"), (NOW_MS + 5000, "rC", "방C", "refresh")])
        cur = self.db.conn.execute("SELECT room_id, room_name FROM devices WHERE device_id='d1'").fetchone()
        self.assertEqual(tuple(cur), ("rC", "방C"))

    def test_rename_only_updates_names_without_new_row(self):
        self.db.upsert_devices([dev(), dev("d2", "rB", "방B")], now_ms=NOW_MS)
        self.db.upsert_devices([dev(room_name="새 이름")], now_ms=NOW_MS + 1)
        self.assertEqual(rows(self.db), [(0, "rB", "새 이름", "initial")])
        self.assertEqual(rows(self.db, "d2"), [(0, "rB", "새 이름", "initial")])  # 같은 방이면 다른 기기 행도

    def test_device_without_room(self):
        self.db.upsert_devices([dev(room_id=None, room_name=None)], now_ms=NOW_MS)
        self.db.upsert_devices([dev()], now_ms=NOW_MS + 1)
        self.assertEqual(rows(self.db), [(0, None, None, "initial"), (NOW_MS + 1, "rB", "방B", "refresh")])

    def test_collector_refresh_uses_its_clock(self):
        state = {"room": "rB"}

        class Client:
            def rooms(self, loc):
                return [{"roomId": "rB", "name": "방B"}, {"roomId": "rC", "name": "방C"}]

            def devices(self, loc):
                return [{"deviceId": "d1", "label": "가짜", "roomId": state["room"],
                         "components": [{"id": "main", "capabilities": [{"id": "temperatureMeasurement"}]}]}]

        now = [NOW]
        c = Collector(make_config(self.tmp), Client(), self.db, clock=lambda: now[0])
        c.refresh_devices()
        state["room"] = "rC"
        now[0] += 86400
        c.refresh_devices()
        self.assertEqual(rows(self.db), [(0, "rB", "방B", "initial"),
                                         (NOW_MS + 86_400_000, "rC", "방C", "refresh")])


class MoveTest(TempDirMixin, unittest.TestCase):
    """요청 사례: 지금 방B(욕실 자리)에 있는 기기가 11-24 22:00 전에는 방A(베란다 자리)에 있었다."""

    def setUp(self):
        super().setUp()
        self.db = Database(self.tmp / "s.db")
        self.db.upsert_devices([dev(), dev("d2", "rA", "방A", label="다른 기기")], now_ms=NOW_MS)

    def tearDown(self):
        self.db.close()
        super().tearDown()

    def test_past_move_with_previous_room(self):
        R.move(self.db, "d1", T_MOVE, NOW_MS, previous=("rA", "방A"))
        self.assertEqual(rows(self.db), [(0, "rA", "방A", "initial"), (T_MOVE, "rB", "방B", "manual")])
        self.assertEqual(rows(self.db, "d2"), [(0, "rA", "방A", "initial")])  # 다른 기기는 그대로

    def test_move_twice_is_idempotent(self):
        R.move(self.db, "d1", T_MOVE, NOW_MS, previous=("rA", "방A"))
        R.move(self.db, "d1", T_MOVE, NOW_MS, previous=("rA", "방A"))
        self.assertEqual(rows(self.db), [(0, "rA", "방A", "initial"), (T_MOVE, "rB", "방B", "manual")])

    def test_manual_move_before_later_refresh_drops_redundant_row(self):
        later = NOW_MS + 86_400_000
        self.db.upsert_devices([dev(room_id="rC", room_name="방C")], now_ms=later)
        # 실제로는 하루 전에 옮겼다 → refresh 행은 같은 방이 이어지는 것이라 지운다
        R.move(self.db, "d1", later - 3_600_000, later, room=("rC", "방C"))
        self.assertEqual(rows(self.db), [(0, "rB", "방B", "initial"), (later - 3_600_000, "rC", "방C", "manual")])

    def test_move_without_change_leaves_nothing(self):
        R.move(self.db, "d1", T_MOVE, NOW_MS)  # 이미 그 방 → 이동 아님
        self.assertEqual(rows(self.db), [(0, "rB", "방B", "initial")])

    def test_invalid_moves(self):
        with self.assertRaises(R.RoomsError):
            R.move(self.db, "d1", 0, NOW_MS, previous=("rA", "방A"))
        with self.assertRaises(R.RoomsError):
            R.move(self.db, "d1", NOW_MS + 1, NOW_MS)
        with self.assertRaises(R.RoomsError):
            R.move(self.db, "d1", T_MOVE, NOW_MS, previous=("rB", "방B"))
        self.assertEqual(rows(self.db), [(0, "rB", "방B", "initial")])

    def test_remove(self):
        R.move(self.db, "d1", T_MOVE, NOW_MS, room=("rA", "방A"))
        R.remove(self.db, "d1", T_MOVE)
        self.assertEqual(rows(self.db), [(0, "rB", "방B", "initial")])
        with self.assertRaises(R.RoomsError):
            R.remove(self.db, "d1", 0)
        with self.assertRaises(R.RoomsError):
            R.remove(self.db, "d1", T_MOVE)

    def test_resolve_device_by_id_or_label(self):
        self.assertEqual(R.resolve_device(self.db, "d1"), "d1")
        self.assertEqual(R.resolve_device(self.db, "가짜 온습도"), "d1")
        self.db.upsert_devices([dev("d3", label="가짜 온습도")], now_ms=NOW_MS)
        with self.assertRaises(R.RoomsError):
            R.resolve_device(self.db, "가짜 온습도")
        with self.assertRaises(R.RoomsError):
            R.resolve_device(self.db, "없음")


CONFIG = """
[smartthings]
backend = "cli"
cli_path = "/fake/smartthings"
cli_home = "{home}"
location_id = "loc-1"

[paths]
db = "{db}"
token = "{token}"
"""


class CommandTest(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.db_path = self.tmp / "s.db"
        db = Database(self.db_path)
        db.upsert_devices([dev()], now_ms=NOW_MS)
        db.close()
        self.config = self.tmp / "config.toml"
        self.config.write_text(CONFIG.format(home=(self.tmp / "home").as_posix(), db=self.db_path.as_posix(),
                                             token=(self.tmp / "t.json").as_posix()), "utf-8")

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--config", str(self.config), "rooms", *argv])
        return code, out.getvalue(), err.getvalue()

    def stored(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute("SELECT from_ms, room_id, room_name, source FROM device_rooms "
                                "ORDER BY from_ms").fetchall()
        finally:
            conn.close()

    def test_move_with_room_only_known_to_smartthings(self):
        """이전 방에 지금 다른 기기가 없으면 DB 가 모른다 → 방 목록을 CLI 로 1회 읽어 이름을 찾는다."""
        client = mock.Mock()
        client.rooms.return_value = [{"roomId": "rA", "name": "방A"}, {"roomId": "rB", "name": "방B"}]
        with mock.patch.object(cli, "_build", return_value=(None, client)):
            code, out, err = self.run_cli("move", "가짜 온습도", "--from", "2026-11-24 22:00",
                                          "--previous-room-id", "rA")
        self.assertEqual(code, 0, err)
        client.rooms.assert_called_once_with("loc-1")
        self.assertEqual(self.stored(), [(0, "rA", "방A", "initial"), (T_MOVE, "rB", "방B", "manual")])
        self.assertIn("2026-11-24 22:00", out)

    def test_list_reads_smartthings_only_when_asked(self):
        with mock.patch.object(cli, "_build") as build:
            code, out, _ = self.run_cli("list")
        self.assertEqual(code, 0)
        build.assert_not_called()
        self.assertIn("처음부터", out)
        self.assertIn("(rB)", out)

    def test_unknown_room_is_an_error(self):
        client = mock.Mock()
        client.rooms.return_value = [{"roomId": "rB", "name": "방B"}]
        with mock.patch.object(cli, "_build", return_value=(None, client)):
            code, _, err = self.run_cli("move", "d1", "--from", "2026-11-24 22:00", "--previous-room-id", "zz")
        self.assertEqual(code, 1)
        self.assertIn("방 ID", err)
        self.assertEqual(self.stored(), [(0, "rB", "방B", "initial")])

    def test_remove_command(self):
        with mock.patch.object(cli, "_build") as build:
            self.run_cli("move", "d1", "--from", "2026-11-24 22:00", "--room-id", "rB")  # 변화 없음
            code, _, err = self.run_cli("remove", "d1", "--from", "2026-11-24 22:00")
        build.assert_not_called()
        self.assertEqual(code, 1)  # 지울 행 없음
        self.assertIn("행이 없습니다", err)


if __name__ == "__main__":
    unittest.main()
