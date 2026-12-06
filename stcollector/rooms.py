"""기기 방 이력(device_rooms)을 사람이 보고 고치는 명령 (`stcollector rooms ...`).

기기 목록 갱신은 방이 바뀐 것을 갱신 시각(하루 1회 또는 새로고침 버튼)에야 알아채고, 이 표가
생기기 전의 이동은 전혀 모른다. 실제 이동 시각과 이전 방을 사람이 넣을 수 있게 한다.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone

from .db import Database

KST = timezone(timedelta(hours=9))
_TIME_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?\Z")


class RoomsError(ValueError):
    pass


def parse_kst(text: str) -> int:
    """'YYYY-MM-DD HH:MM'(KST)을 UTC epoch ms 로."""
    m = _TIME_RE.match(text.strip())
    if not m:
        raise RoomsError(f"시각 형식이 올바르지 않습니다 (예: 2026-11-24 22:00, KST): {text!r}")
    y, mo, d, h, mi, s = (int(g) if g else 0 for g in m.groups())
    try:
        return int(datetime(y, mo, d, h, mi, s, tzinfo=KST).timestamp() * 1000)
    except ValueError as e:
        raise RoomsError(f"없는 날짜·시각입니다: {text!r}") from e


def format_kst(ms: int) -> str:
    if ms <= 0:
        return "처음부터"
    return datetime.fromtimestamp(ms / 1000, KST).strftime("%Y-%m-%d %H:%M")


def resolve_device(db: Database, key: str) -> str:
    """기기 ID 그대로, 아니면 라벨(대시보드에 보이는 이름)이 정확히 같은 기기 하나."""
    if db.conn.execute("SELECT 1 FROM devices WHERE device_id=?", (key,)).fetchone():
        return key
    rows = db.conn.execute("SELECT device_id FROM devices WHERE label=?", (key,)).fetchall()
    if len(rows) == 1:
        return rows[0]["device_id"]
    if rows:
        raise RoomsError(f"라벨이 같은 기기가 {len(rows)}개입니다. 기기 ID로 지정하세요 (stcollector rooms list)")
    raise RoomsError("그런 기기 ID나 라벨이 없습니다 (stcollector rooms list 로 확인)")


def known_rooms(db: Database) -> dict[str, str | None]:
    """DB 가 아는 방: 지금 기기들이 있는 방과 방 이력에 나온 방."""
    rooms: dict[str, str | None] = {}
    for sql in ("SELECT room_id, room_name FROM device_rooms ORDER BY from_ms",
                "SELECT room_id, room_name FROM devices"):
        for r in db.conn.execute(sql):
            if r["room_id"] is not None:
                rooms[r["room_id"]] = r["room_name"] or rooms.get(r["room_id"])
    return rooms


def _rows(db: Database, device_id: str) -> list[sqlite3.Row]:
    return db.device_rooms(device_id)


def _normalize(db: Database, device_id: str) -> int:
    """앞 행과 방이 같은 행(처음 행 제외)은 이동이 아니므로 지운다. 지운 수를 돌려준다."""
    removed = 0
    prev = None
    for r in _rows(db, device_id):
        if prev is not None and r["from_ms"] > 0 and r["room_id"] == prev["room_id"]:
            db.conn.execute("DELETE FROM device_rooms WHERE device_id=? AND from_ms=?", (device_id, r["from_ms"]))
            removed += 1
            continue
        prev = r
    return removed


def move(db: Database, device_id: str, from_ms: int, now_ms: int, room: tuple[str, str | None] | None = None,
         previous: tuple[str, str | None] | None = None) -> list[sqlite3.Row]:
    """기기가 from_ms 부터 room 에 있었다고 기록한다 (source='manual').

    - room 을 주지 않으면 from_ms 시점에 지금 기록된 방(대개 현재 방)을 쓴다. "이 시각에 지금 방으로 옮겼다"
    - previous 를 주면 from_ms 바로 앞 구간(처음 행 포함)의 방을 previous 로 고친다. "그 전에는 이 방에 있었다"
    - 앞 행과 방이 같아진 행은 지운다 (이동이 아님)
    """
    if from_ms <= 0:
        raise RoomsError("이동 시각은 처음(0)보다 뒤여야 합니다")
    if from_ms > now_ms:
        raise RoomsError("이동 시각이 지금보다 뒤입니다")
    rows = _rows(db, device_id)
    if not rows:
        raise RoomsError("이 기기의 방 이력이 없습니다 (수집기가 기기 목록을 한 번 읽어야 생깁니다)")
    before = [r for r in rows if r["from_ms"] < from_ms]
    covering = [r for r in rows if r["from_ms"] <= from_ms][-1]
    room_id, room_name = room if room is not None else (covering["room_id"], covering["room_name"])
    if previous is not None and not before:
        raise RoomsError("이동 시각 앞에 고칠 구간이 없습니다")
    if previous is not None and previous[0] == room_id:
        raise RoomsError("이전 방과 옮긴 방이 같습니다")
    with db.conn:
        if previous is not None:
            prev_row = before[-1]
            db.conn.execute(
                "UPDATE device_rooms SET room_id=?, room_name=? WHERE device_id=? AND from_ms=?",
                (previous[0], previous[1], device_id, prev_row["from_ms"]),
            )
        db.conn.execute(
            "INSERT OR REPLACE INTO device_rooms(device_id, from_ms, room_id, room_name, source) "
            "VALUES(?, ?, ?, ?, 'manual')",
            (device_id, from_ms, room_id, room_name),
        )
        _normalize(db, device_id)
    return _rows(db, device_id)


def remove(db: Database, device_id: str, from_ms: int) -> list[sqlite3.Row]:
    """잘못 넣은 이동 한 행을 지운다. 처음 행(from_ms=0)은 지우지 않는다."""
    if from_ms <= 0:
        raise RoomsError("처음 행은 지울 수 없습니다. 방을 바꾸려면 move 에 --previous-room-id 를 쓰세요")
    with db.conn:
        cur = db.conn.execute("DELETE FROM device_rooms WHERE device_id=? AND from_ms=?", (device_id, from_ms))
        if cur.rowcount == 0:
            raise RoomsError("그 시각에 시작하는 행이 없습니다 (stcollector rooms list 로 확인)")
        _normalize(db, device_id)
    return _rows(db, device_id)


def format_history(db: Database, device_id: str | None = None) -> str:
    labels = {r["device_id"]: (r["label"], r["room_name"]) for r in
              db.conn.execute("SELECT device_id, label, room_name FROM devices")}
    lines: list[str] = []
    current = None
    for r in db.device_rooms(device_id):
        if r["device_id"] != current:
            current = r["device_id"]
            label, now_room = labels.get(current, (None, None))
            lines.append(f"{label or '(이름 없음)'}  [{current}]  현재 방: {now_room or '-'}")
        lines.append(f"    {format_kst(r['from_ms']):<16}  {r['room_name'] or '-'}  ({r['room_id'] or '-'}, {r['source']})")
    return "\n".join(lines) if lines else "방 이력이 없습니다."


def format_rooms(rooms: dict[str, str | None], title: str) -> str:
    lines = [f"[{title}]"]
    for rid, name in sorted(rooms.items(), key=lambda kv: (kv[1] or "", kv[0])):
        lines.append(f"    {name or '-'}  ({rid})")
    if len(lines) == 1:
        lines.append("    (없음)")
    return "\n".join(lines)
