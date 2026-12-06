"""SQLite 저장소."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterable
from pathlib import Path

SCHEMA_VERSION = "3"  # 3: device_rooms (기기 방 이력)
_SCHEMA = (Path(__file__).with_name("schema.sql")).read_text("utf-8")

# (device_id, component, capability, attribute, ts_ms, value_num, value_text, unit, source, event_hash)
Reading = tuple


def _now_ms() -> int:
    return int(time.time() * 1000)


class Database:
    def __init__(self, path: Path | str):
        path = Path(path) if str(path) != ":memory:" else path
        if isinstance(path, Path):
            path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(_SCHEMA)
        self._migrate_device_rooms()
        self.set_meta("schema_version", SCHEMA_VERSION)

    def _migrate_device_rooms(self) -> None:
        """방 이력이 없는 기기는 지금 방을 처음부터의 방으로 둔다 (지금까지의 데이터는 현재 방)."""
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO device_rooms(device_id, from_ms, room_id, room_name, source) "
                "SELECT device_id, 0, room_id, room_name, 'initial' FROM devices "
                "WHERE device_id NOT IN (SELECT device_id FROM device_rooms)"
            )

    def close(self) -> None:
        self.conn.close()

    # ---- meta -------------------------------------------------------------
    def set_meta(self, key: str, value: object) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, None if value is None else str(value)),
            )

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    # ---- devices ----------------------------------------------------------
    def upsert_devices(self, devices: Iterable[dict], now_ms: int | None = None) -> None:
        """기기 목록을 저장하고 방이 바뀐 기기는 방 이력(device_rooms)에 새 행을 더한다.

        - 처음 보는 기기: from_ms=0, 'initial' (백필로 받는 지난 값도 지금 방)
        - room_id 가 최신 행과 다름: from_ms=now_ms, 'refresh' (기기 목록 갱신 시각. 실제 이동은 그 전일 수 있음)
        - room_id 는 같고 방 이름만 다름: 새 행 없이 그 방(room_id)의 모든 행 이름을 고침
        """
        devices = list(devices)
        now = _now_ms() if now_ms is None else int(now_ms)
        with self.conn:
            for d in devices:
                self._track_room(d["device_id"], d.get("room_id"), d.get("room_name"), now)
            self.conn.executemany(
                """
                INSERT INTO devices(device_id, label, name, room_id, room_name, location_id,
                                    capabilities_json, updated_at_ms)
                VALUES(:device_id, :label, :name, :room_id, :room_name, :location_id,
                       :capabilities_json, :updated_at_ms)
                ON CONFLICT(device_id) DO UPDATE SET
                    label = excluded.label, name = excluded.name,
                    room_id = excluded.room_id, room_name = excluded.room_name,
                    location_id = excluded.location_id,
                    capabilities_json = excluded.capabilities_json,
                    updated_at_ms = excluded.updated_at_ms
                """,
                [
                    {**d, "capabilities_json": json.dumps(sorted(d["capabilities"])), "updated_at_ms": now}
                    for d in devices
                ],
            )

    def _track_room(self, device_id: str, room_id, room_name, now_ms: int) -> None:
        last = self.conn.execute(
            "SELECT from_ms, room_id, room_name FROM device_rooms WHERE device_id=? ORDER BY from_ms DESC LIMIT 1",
            (device_id,),
        ).fetchone()
        if last is None:
            self.conn.execute(
                "INSERT INTO device_rooms(device_id, from_ms, room_id, room_name, source) VALUES(?, 0, ?, ?, 'initial')",
                (device_id, room_id, room_name),
            )
        elif last["room_id"] != room_id:
            self.conn.execute(
                "INSERT OR REPLACE INTO device_rooms(device_id, from_ms, room_id, room_name, source) "
                "VALUES(?, ?, ?, ?, 'refresh')",
                (device_id, max(now_ms, last["from_ms"] + 1), room_id, room_name),
            )
        elif room_id is not None and last["room_name"] != room_name:
            self.conn.execute("UPDATE device_rooms SET room_name=? WHERE room_id=?", (room_name, room_id))

    def device_rooms(self, device_id: str | None = None) -> list[sqlite3.Row]:
        sql = "SELECT device_id, from_ms, room_id, room_name, source FROM device_rooms"
        args: tuple = ()
        if device_id is not None:
            sql += " WHERE device_id=?"
            args = (device_id,)
        return self.conn.execute(sql + " ORDER BY device_id, from_ms", args).fetchall()

    def device_labels(self) -> dict[str, str]:
        rows = self.conn.execute("SELECT device_id, label, room_name FROM devices").fetchall()
        return {
            r["device_id"]: f"{r['label']}" + (f" ({r['room_name']})" if r["room_name"] else "")
            for r in rows
        }

    # ---- readings ---------------------------------------------------------
    def insert_readings(self, rows: Iterable[Reading]) -> int:
        rows = list(rows)
        if not rows:
            return 0
        # total_changes 는 집계 트리거의 변경까지 세므로 rowcount 를 쓴다.
        with self.conn:
            cur = self.conn.executemany(
                "INSERT OR IGNORE INTO readings(device_id, component, capability, attribute, ts_ms, "
                "value_num, value_text, unit, source, event_hash) VALUES(?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
        return max(cur.rowcount, 0)

    # ---- cursors ----------------------------------------------------------
    def get_cursor(self, device_id: str) -> int | None:
        row = self.conn.execute(
            "SELECT last_epoch_ms FROM cursors WHERE device_id = ?", (device_id,)
        ).fetchone()
        return row["last_epoch_ms"] if row else None

    def set_cursor(self, device_id: str, epoch_ms: int) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO cursors(device_id, last_epoch_ms, updated_at_ms) VALUES(?, ?, ?) "
                "ON CONFLICT(device_id) DO UPDATE SET last_epoch_ms = excluded.last_epoch_ms, "
                "updated_at_ms = excluded.updated_at_ms",
                (device_id, int(epoch_ms), _now_ms()),
            )
