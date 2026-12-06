"""대시보드 JSON API. 차트는 집계 표에서만 읽는다.

원본(readings)은 기기·속성별 최신값 조회와, 아직 집계되지 않은 최근 구간의
오늘 최대/최소 계산에만 쓴다. 둘 다 기본 키 범위 조회라서 표를 훑지 않는다.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
from bisect import bisect_right
import sqlite3
import time
from collections import defaultdict

from .. import __version__
from ..air import (AIR_GRADES, AIR_METRICS, AIR_SLOTS, CLIMATE_ATTRIBUTES, GRADE_TEXT, air_digits, capability_rank,
                   display_unit, is_air_device)
from pathlib import Path

from ..rollup import (
    DAY_MS, HOUR_MS, KST_OFFSET_MS, LUX_LABELS, OPEN_END_MS, WEEK_MS, RoomHistory, floor_hour, iter_segments,
    kst_day_start, kst_week_start,
)
from ..netmon import hour_rows
from .. import plants as plantmod
from ..rollup import Series as RollupSeries, aggregate_hours
from ..settings import RollupSettings

ROLLUP_TABLES = {"hour": "rollup_hour", "day": "rollup_day", "week": "rollup_week"}
STEP_MS = {"hour": HOUR_MS, "day": DAY_MS, "week": WEEK_MS}
TREND_PERIODS = {"24h": ("hour", 24), "month": ("day", 30), "year": ("week", 52)}  # (단위, 한 화면 구간 수)
# 한 번에 보내는 묶음 크기 (구간 수). 화면은 이 중 한 화면만큼 보여 주고, 끌면 이전 묶음을 더 받는다.
TREND_CHUNKS = {"24h": 72, "month": 90, "year": 156}  # 3일, 90일, 3년
TREND_METRICS = {"temperature", "humidity", "illuminance", "dewpoint", *AIR_METRICS}
DIST_PERIODS = {"week": 7, "month": 30, "year": 365}
OCC_PERIODS = {"month": 30, "year": 365}
PLUG_PERIODS = {"month", "year"}
_DEVICE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

ENV_ATTRIBUTES = ("temperature", "humidity", "illuminance")
SENSOR_ATTRIBUTES = (*ENV_ATTRIBUTES, "motion", "presence")
STALE_COLLECT_MS = 30 * 60 * 1000
# 이력 조회 실패가 한두 번의 일시 오류보다 오래 이어질 때만 경고한다 (수집 주기 5분의 2배).
STALE_HISTORY_MS = 10 * 60 * 1000
STALE_ROLLUP_MS = 2 * HOUR_MS + 10 * 60 * 1000
LOW_BATTERY = 20
LOW_DISK_BYTES = 1024**3
SYSMON_PERIODS = {"24h": (5 * 60 * 1000, 288), "1h": (60 * 1000, 60)}  # (구간 ms, 한 화면 구간 수)
SYSMON_CHUNKS = {"24h": 3 * DAY_MS, "1h": 3 * HOUR_MS}  # 한 번에 보내는 길이
_END_MAX = 10**15
SYSMON_STALE_MS = 30_000
SYSMON_EVENT_LIMIT = 100
SYSMON_ALERT_KINDS = {
    "undervoltage": ("critical", "Raspberry Pi 전압 부족이 감지되고 있습니다. 상태 탭에서 직전 작업을 볼 수 있습니다."),
    "throttled": ("warning", "Raspberry Pi CPU 클럭이 전원·온도 때문에 제한되고 있습니다."),
    "overheat": ("critical", "Raspberry Pi 온도가 과열 기준을 넘었습니다."),
}


class BadRequest(Exception):
    pass


def _r(value, digits=2):
    if value is None or not math.isfinite(value):
        return None
    return round(value, digits)


def _end_param(params: dict) -> int | None:
    """끝 시각 end (UTC ms, 이 시각 앞까지). 없으면 None = 최신."""
    raw = params.get("end")
    if raw is None or raw == "":
        return None
    if not raw.isdigit() or len(raw) > 15 or int(raw) >= _END_MAX:
        raise BadRequest("end 값이 올바르지 않습니다")
    return int(raw)


def _choice(params: dict, name: str, allowed, default=None) -> str:
    value = params.get(name, default)
    if value not in allowed:
        raise BadRequest(f"{name} 값이 올바르지 않습니다")
    return value


class Series:
    __slots__ = ("device_id", "component", "capability", "attribute", "unit", "label", "room", "room_id", "pending")

    def __init__(self, row, pending: bool = False):
        self.device_id, self.component, self.capability, self.attribute = row[0], row[1], row[2], row[3]
        self.unit, self.label, self.room, self.room_id = row[4], row[5] or row[0], row[6], row[7]
        self.pending = pending  # 아직 첫 집계 전 (rollup_series 에 없음). 현재값 화면에만 쓴다

    @property
    def key(self):
        return (self.device_id, self.component, self.capability, self.attribute)

    @property
    def place(self):
        return self.room or self.label


class Context:
    def __init__(self, conn, now_ms: int, db_path: Path, sysmon_db: Path | None = None,
                 sysmon_current: Path | None = None, air_temp_in_rooms: bool = False, netmon: dict | None = None,
                 plants=None, control=None):
        self.conn, self.now_ms, self.db_path = conn, now_ms, db_path
        self.sysmon_db, self.sysmon_current = sysmon_db, sysmon_current
        # 인터넷 사용량: {"enabled", "db", "current", "interval_s"} (server.App.netmon_view). 없으면 꺼진 것으로 본다
        self.netmon = netmon or {"enabled": False, "db": None, "current": None, "interval_s": 60}
        self.air_temp_in_rooms = air_temp_in_rooms
        self.plants = plants                  # plants.PlantStore (웹 서버만 넘긴다)
        self.control = control                # control.ControlFiles (수집기에 보내는 요청)
        self._index = None
        self._live_index = None
        self._room_history = None

    @property
    def room_history(self) -> RoomHistory:
        """기기별 방 기간 (device_rooms). 방 단위 화면이 값을 그 시점의 방으로 나눌 때 쓴다."""
        if self._room_history is None:
            self._room_history = RoomHistory(self.conn)
        return self._room_history

    def meta(self, key: str):
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def meta_int(self, key: str):
        value = self.meta(key)
        try:
            return int(value) if value is not None else None
        except ValueError:
            return None

    @property
    def closed_until(self):
        return self.meta_int("rollup_closed_until_ms")

    # 측정 항목 목록 두 가지
    #   index: 집계(rollup_series)가 아는 항목. 차트처럼 집계 테이블을 읽는 화면용
    #   live_index: index + 다음 집계가 등록할 항목(rollup_dirty·rollup_claimed 에만 있는 것).
    #     현재값 화면(요약 방 카드, 공기질 현재값, 상태 탭 센서 목록)용. 새 기기가 첫 집계(매시 2분) 전에도 보인다.
    #   고르는 규칙(_series_rank, 공기질 기기 온습도 제외)은 같다. 집계는 rollup_claimed 의 항목을 모두
    #   rollup_series 에 등록하므로(rollup._register_series), live_index 는 다음 집계 뒤의 index 와 같다.
    @property
    def index(self) -> dict[str, list[Series]]:
        if self._index is None:
            self._index = self._build_index(live=False)
        return self._index

    @property
    def live_index(self) -> dict[str, list[Series]]:
        if self._live_index is None:
            self._live_index = self._build_index(live=True)
        return self._live_index

    def _pending_series(self) -> list[tuple]:
        """집계 전 항목. rollup_dirty·rollup_claimed 는 집계 전 시간대만 담아 작고, 기본 키 순서로 읽는다."""
        keys = self.conn.execute(
            "SELECT device_id, component, capability, attribute FROM rollup_dirty "
            "UNION SELECT device_id, component, capability, attribute FROM rollup_claimed "
            "EXCEPT SELECT device_id, component, capability, attribute FROM rollup_series"
        ).fetchall()
        rows = []
        for k in keys:
            # 단위는 집계와 같이 최신 측정값의 단위 (readings 기본 키로 1건만 읽는다)
            unit = self.conn.execute(
                "SELECT unit FROM readings WHERE device_id=? AND component=? AND capability=? AND attribute=? "
                "ORDER BY ts_ms DESC LIMIT 1", tuple(k),
            ).fetchone()
            dev = self.conn.execute("SELECT label, room_name, room_id, capabilities_json FROM devices WHERE device_id=?",
                                    (k[0],)).fetchone()
            rows.append((*tuple(k), unit[0] if unit else None, *(tuple(dev) if dev else (None, None, None, None))))
        return rows

    def _build_index(self, live: bool) -> dict[str, list[Series]]:
        best: dict[tuple[str, str], Series] = {}
        air_devices = set()
        rows = [(r, False) for r in self.conn.execute(
            "SELECT s.device_id, s.component, s.capability, s.attribute, s.unit, d.label, d.room_name, d.room_id, "
            "d.capabilities_json FROM rollup_series s LEFT JOIN devices d USING(device_id)"
        )]
        if live:
            rows += [(r, True) for r in self._pending_series()]
        for row, pending in rows:
            s = Series(row, pending)
            if row[8] and is_air_device(_json_list(row[8])):
                air_devices.add(s.device_id)
            key = (s.device_id, s.attribute)
            cur = best.get(key)
            if cur is None or _series_rank(s) < _series_rank(cur):
                best[key] = s
        index: dict[str, list[Series]] = defaultdict(list)
        for (device_id, attr), s in best.items():
            if attr in CLIMATE_ATTRIBUTES and device_id in air_devices and not self.air_temp_in_rooms:
                continue  # 기본은 공기질 기기의 온습도를 방별 온습도에 섞지 않는다
            index[attr].append(s)
        for items in index.values():
            items.sort(key=lambda s: (s.place, s.label))
        return index

    def rooms(self) -> list[str]:
        """방 목록과 색 순서. 현재값 화면과 차트의 색이 같도록 live_index 기준.
        지금 방에 더해 그 기기들이 예전에 있던 방도 넣는다 (지난 차트의 방 색이 화면마다 같도록)."""
        items = [s for attr in (*SENSOR_ATTRIBUTES, *AIR_METRICS) for s in self.live_index.get(attr, [])]
        names = {s.place for s in items} | self.room_history.places({s.device_id for s in items})
        return sorted(names)

    def color(self, place: str, rooms: list[str] | None = None):
        rooms = rooms if rooms is not None else self.rooms()
        try:
            i = rooms.index(place)
        except ValueError:
            return None
        return i if i < 8 else None  # 범주 색은 8개까지만, 나머지는 회색

    def occupancy_series(self, live: bool = False) -> list[Series]:
        chosen: dict[str, Series] = {}
        index = self.live_index if live else self.index
        for attr in ("motion", "presence"):  # presence 가 나중에 덮어써서 우선한다
            for s in index.get(attr, []):
                chosen[s.device_id] = s
        return sorted(chosen.values(), key=lambda s: (s.place, s.label))

    def latest(self, s: Series):
        return self.conn.execute(
            "SELECT ts_ms, value_num, value_text FROM readings "
            "WHERE device_id=? AND component=? AND capability=? AND attribute=? ORDER BY ts_ms DESC LIMIT 1",
            s.key,
        ).fetchone()

    def device_param(self, params: dict, attr_candidates) -> Series | None:
        raw = params.get("device")
        if raw is None:
            return None
        if not _DEVICE_RE.match(raw):
            raise BadRequest("device 값이 올바르지 않습니다")
        for attr in attr_candidates:
            for s in self.index.get(attr, []):
                if s.device_id == raw:
                    return s
        raise BadRequest("알 수 없는 device 입니다")


def _series_rank(s: Series):
    """(기기, 속성)마다 하나 고르는 순서: main 컴포넌트, air.capability_rank, 이름순. rollup._primary_series 와 같다."""
    return (s.component != "main", s.component, capability_rank(s.capability), s.capability)


def _json_list(text: str) -> list:
    try:
        value = json.loads(text)
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def dew_point(temp_c: float, rh: float):
    if rh is None or rh <= 0:
        return None
    gamma = math.log(rh / 100) + 17.625 * temp_c / (243.04 + temp_c)
    return 243.04 * gamma / (17.625 - gamma)


def _to_celsius(value, unit):
    return (value - 32) * 5 / 9 if unit == "F" else value


# ---- /api/series ------------------------------------------------------------
def _buckets(ctx: Context, period: str, end: int | None = None) -> tuple[str, list[int]]:
    """묶음의 구간 시작 시각들. end 가 있으면 그 시각 앞에서 끝나는 묶음 (최신보다 뒤로는 가지 않는다)."""
    grain, _ = TREND_PERIODS[period]
    count = TREND_CHUNKS[period]
    now = ctx.now_ms
    if grain == "hour":
        step, latest = HOUR_MS, ctx.closed_until if ctx.closed_until is not None else floor_hour(now)
        stop = latest if end is None else min(latest, floor_hour(end))
    elif grain == "day":
        step, latest = DAY_MS, kst_day_start(now) + DAY_MS
        stop = latest if end is None else min(latest, kst_day_start(end))
    else:
        step, latest = WEEK_MS, kst_week_start(now) + WEEK_MS
        stop = latest if end is None else min(latest, kst_week_start(end))
    return grain, [stop - (count - i) * step for i in range(count)]


def _rows_by_bucket(ctx, table, device, attribute, start, last):
    return {
        r[0]: r for r in ctx.conn.execute(
            f"SELECT bucket_start, avg, min, max, coverage FROM {table} "
            "WHERE device_id=? AND attribute=? AND bucket_start>=? AND bucket_start<=? ORDER BY bucket_start",
            (device, attribute, start, last),
        )
    }


def _oldest(ctx, table, pairs) -> int | None:
    """(기기, 속성) 들 중 가장 이른 구간 시작. 기본 키 앞부분이라 표를 훑지 않는다."""
    found = [ctx.conn.execute(f"SELECT MIN(bucket_start) FROM {table} WHERE device_id=? AND attribute=?",
                              pair).fetchone()[0] for pair in pairs]
    found = [v for v in found if v is not None]
    return min(found) if found else None


def _room_windows(ctx: Context, items: list[Series], place: str, start: int, end: int) -> list[tuple[Series, int, int]]:
    """[start, end) 동안 그 장소에 있던 기기와 기간. 같은 때 둘 이상이면 items 앞쪽 기기만 (겹치지 않게)."""
    out = []
    taken: list[tuple[int, int]] = []
    for s in items:
        for a, b, p, _ in ctx.room_history.overlapping(s.device_id, start, end):
            if p != place:
                continue
            pieces = [(a, b)]
            for x, y in taken:
                pieces = [q for u, v in pieces for q in ((u, min(v, x)), (max(u, y), v)) if q[0] < q[1]]
            out.extend((s, u, v) for u, v in pieces)
            taken.append((a, b))
    return out


def _split_bucket(ctx: Context, device: str, attribute: str, start: int, end: int) -> dict[str, tuple]:
    """방 경계가 걸린 일·주 칸을 시간 칸으로 장소별로 다시 계산한다 (rollup._derive 와 같은 식).
    coverage 는 칸 전체(진행 중이면 지난 시간) 대비라서 장소별 조각을 더하면 원래 칸과 같다."""
    rows = ctx.conn.execute(
        "SELECT bucket_start, avg, min, max, coverage FROM rollup_hour "
        "WHERE device_id=? AND attribute=? AND bucket_start>=? AND bucket_start<?",
        (device, attribute, start, end),
    ).fetchall()
    groups: dict[str, list] = defaultdict(list)
    for r in rows:
        groups[ctx.room_history.place_at(device, r[0])].append(r)
    closed = ctx.closed_until if ctx.closed_until is not None else floor_hour(ctx.now_ms)
    elapsed = max(min(end, closed) - start, HOUR_MS)
    out = {}
    for place, rs in groups.items():
        covered = sum(r[4] for r in rs)
        lo, hi = min(r[2] for r in rs), max(r[3] for r in rs)
        avg = max(lo, min(hi, sum(r[1] * r[4] for r in rs) / covered)) if covered > 0 else None
        out[place] = (avg, lo, hi, min(1.0, covered * HOUR_MS / elapsed))
    return out


def _place_cells(ctx: Context, table: str, grain: str, device: str, attribute: str,
                 buckets: list[int]) -> dict[str, dict[int, tuple]]:
    """기기 한 개의 칸 값 (avg, min, max, coverage) 을 그 칸의 장소로 나눈다.
    시간 칸은 칸 시작 시각의 방. 일·주 칸 안에 방 경계가 있으면 _split_bucket."""
    step = STEP_MS[grain]
    periods = ctx.room_history.overlapping(device, buckets[0], buckets[-1] + step)
    out: dict[str, dict[int, tuple]] = defaultdict(dict)
    if not periods:
        return out
    rows = _rows_by_bucket(ctx, table, device, attribute, buckets[0], buckets[-1])
    if len(periods) == 1:
        out[periods[0][2]] = {b: tuple(r[1:5]) for b, r in rows.items()}
        return out
    for b, r in rows.items():
        inside = [p for p in periods if p[0] < b + step and p[1] > b]
        if len(inside) <= 1:
            out[inside[0][2] if inside else ctx.room_history.place_at(device, b)][b] = tuple(r[1:5])
        else:
            for place, cell in _split_bucket(ctx, device, attribute, b, b + step).items():
                out[place][b] = cell
    return out


def _merge_cells(cells: list[tuple]) -> tuple | None:
    """한 장소·한 칸에 기기가 여럿일 때: coverage 가중 평균, 최소의 최소, 최대의 최대, coverage 합(최대 1)."""
    cells = [c for c in cells if c[0] is not None]
    if not cells:
        return None
    if len(cells) == 1:
        return cells[0]
    cov = sum(c[3] for c in cells)
    avg = sum(c[0] * c[3] for c in cells) / cov if cov > 0 else sum(c[0] for c in cells) / len(cells)
    lows = [c[1] for c in cells if c[1] is not None]
    highs = [c[2] for c in cells if c[2] is not None]
    return (avg, min(lows) if lows else None, max(highs) if highs else None, min(1.0, cov))


def _room_cells(ctx: Context, table: str, grain: str, items: list[Series], attribute: str, buckets: list[int],
                convert=None) -> tuple[dict[str, dict[int, tuple]], dict[str, Series]]:
    """장소별 칸 값. 기기가 방을 옮기면 옮기기 전 값은 이전 방, 뒤 값은 새 방에 들어간다.
    두 번째 값은 장소마다 처음 기기 (단위 표시용). 범위 안에 그 장소에 있던 기기가 있으면 값이 없어도 담는다."""
    step = STEP_MS[grain]
    grouped: dict[str, dict[int, list]] = defaultdict(lambda: defaultdict(list))
    first: dict[str, Series] = {}
    for s in items:
        for _, _, place, _ in ctx.room_history.overlapping(s.device_id, buckets[0], buckets[-1] + step):
            grouped[place]
            first.setdefault(place, s)
        for place, cells in _place_cells(ctx, table, grain, s.device_id, attribute, buckets).items():
            for b, cell in cells.items():
                if convert is not None and cell[0] is not None:
                    cell = (convert(cell[0], s.unit), None, None, cell[3])
                grouped[place][b].append(cell)
    merged = {place: {b: _merge_cells(cs) for b, cs in by_b.items()} for place, by_b in grouped.items()}
    return {p: {b: c for b, c in v.items() if c is not None} for p, v in merged.items()}, first


def series(ctx: Context, params: dict) -> dict:
    """방(장소)별 추세. 계열 id 는 장소 이름이다. 집계 표는 기기 기준이고, 각 칸을 그 시점의 방으로 나눠 합친다."""
    metric = _choice(params, "metric", TREND_METRICS, "temperature")
    period = _choice(params, "period", TREND_PERIODS, "24h")
    grain, buckets = _buckets(ctx, period, _end_param(params))
    table = ROLLUP_TABLES[grain]
    start = buckets[0]
    pairs = []
    rooms = ctx.rooms()
    out = []
    digits = 0 if metric == "illuminance" else 1

    def entry(place, cells, d, with_band=True):
        avg, lo, hi, cov = [], [], [], []
        for b in buckets:
            c = cells.get(b)
            avg.append(_r(c[0], d) if c else None)
            lo.append(_r(c[1], d) if c else None)
            hi.append(_r(c[2], d) if c else None)
            cov.append(_r(c[3], 2) if c else None)
        return {"id": place, "name": place, "color": ctx.color(place, rooms),
                "avg": avg, "min": lo if with_band else None, "max": hi if with_band else None, "coverage": cov}

    if metric == "dewpoint":
        # 같은 때 같은 방의 온도와 습도로 이슬점을 낸다 (기기가 달라도, 옮겨 다녀도)
        temps_items = ctx.index.get("temperature", [])
        temps, _ = _room_cells(ctx, table, grain, temps_items, "temperature", buckets, convert=_to_celsius)
        hums, _ = _room_cells(ctx, table, grain, ctx.index.get("humidity", []), "humidity", buckets)
        pairs = [(t.device_id, "temperature") for t in temps_items]
        for place in sorted(set(temps) & set(hums)):
            cells = {}
            for b in buckets:
                t, h = temps[place].get(b), hums[place].get(b)
                if t and h:
                    cells[b] = (dew_point(t[0], h[0]), None, None, min(t[3], h[3]))
            out.append(entry(place, cells, 1, with_band=False))
        unit = "°C"
    else:
        items = ctx.index.get(metric, [])
        air = AIR_METRICS.get(metric)
        pairs = [(s.device_id, metric) for s in items]
        cells, first = _room_cells(ctx, table, grain, items, metric, buckets)
        for place in sorted(cells):
            # 공기질은 기기가 보낸 단위를 그대로 쓴다. 기기마다 단위가 다를 수 있어 계열마다 싣는다
            s_unit = display_unit(first[place].unit or air[1]) if air else None
            d = air_digits(metric, s_unit) if air else digits
            e = entry(place, cells[place], d)
            if air:
                e["unit"], e["digits"] = s_unit, d
            out.append(e)
        if air:
            units = {x["unit"] for x in out}
            unit = units.pop() if len(units) == 1 else (None if units else display_unit(air[1]))  # 여럿이면 계열별 unit
            digits = max((x["digits"] for x in out), default=air_digits(metric, air[1]))
        else:
            unit = {"temperature": "°C", "humidity": "%", "illuminance": "lx"}[metric]
    oldest = _oldest(ctx, table, pairs)
    # 이 묶음에는 값이 없지만 그 기기들이 있던 다른 방 (예전 방). 과거로 끌면 나오므로 범례·방 선택에 미리 싣는다
    shown = {x["name"] for x in out if any(v is not None for v in x["avg"])}
    others = sorted(ctx.room_history.places({d for d, _ in pairs}) - shown)
    # 현재값에는 보이지만 아직 첫 집계 전이라 차트에 없는 방 (화면 안내용)
    pending_attrs = ("temperature",) if metric == "dewpoint" else (metric,)
    pending = sorted({s.place for a in pending_attrs for s in ctx.live_index.get(a, []) if s.pending})
    return {"metric": metric, "period": period, "grain": grain, "unit": unit, "digits": digits, "pending": pending,
            "view": TREND_PERIODS[period][1], "buckets": buckets, "closed_until": ctx.closed_until,
            "oldest_ms": oldest, "has_older": oldest is not None and oldest < start, "series": out,
            "other_rooms": [{"name": n, "color": ctx.color(n, rooms)} for n in others]}


# ---- /api/lux-dist ----------------------------------------------------------
def most_time_range(values: list[float], share: float = 0.8):
    """share 이상을 담는 가장 좁은 연속 구간. 폭이 같으면 더 많이 담는 쪽."""
    total = sum(values)
    if total <= 0:
        return None
    best = None
    for i in range(len(values)):
        acc = 0.0
        for j in range(i, len(values)):
            acc += values[j]
            if acc >= share * total - 1e-9:
                key = (j - i, -acc)
                if best is None or key < best[0]:
                    best = (key, i, j, acc)
                break
    return {"from": best[1], "to": best[2], "share": _r(best[3] / total, 3)}


def lux_rooms(ctx: Context) -> list[str]:
    """조도 화면에서 고를 수 있는 장소: 조도 센서가 지금 있거나 예전에 있던 방."""
    return sorted(ctx.room_history.places({s.device_id for s in ctx.index.get("illuminance", [])}))


def _room_param(params: dict, allowed: list[str]) -> str | None:
    raw = params.get("room")
    if raw is None:
        return allowed[0] if allowed else None
    if raw not in allowed:
        raise BadRequest("알 수 없는 room 입니다")
    return raw


def lux_dist(ctx: Context, params: dict) -> dict:
    """장소(방)별 조도 분포. 조도 센서가 그 방에 있던 기간의 시간 칸만 모은다 (칸 시작 시각의 방 기준).
    재실 중만: 그 방에 있던 재실 센서의 재실 중 조도(lux_occ_hour, 집계가 그 시점 같은 방의 조도와 짝지음)."""
    period = _choice(params, "period", DIST_PERIODS, "month")
    scope = _choice(params, "scope", {"all", "occupied"}, "all")
    room = _room_param(params, lux_rooms(ctx))
    if room is None:
        return {"period": period, "scope": scope, "bins": LUX_LABELS, "room": None, "has_data": False}
    days = DIST_PERIODS[period]
    today = kst_day_start(ctx.now_ms)
    start = today - (days - 1) * DAY_MS
    # 날짜 × 시각: 7·30일은 날짜별, 1년은 주별로 묶는다.
    weekly = period == "year"
    if weekly:
        week = kst_week_start(ctx.now_ms)
        columns = [week - (51 - i) * WEEK_MS for i in range(52)]
        first = columns[0]
    else:
        columns = [today - (days - 1 - i) * DAY_MS for i in range(days)]
        first = start
    lux_windows = _room_windows(ctx, ctx.index.get("illuminance", []), room, min(start, first), OPEN_END_MS)
    occ_windows = _room_windows(ctx, ctx.occupancy_series(), room, start, OPEN_END_MS)

    rows = []
    if scope == "occupied":
        for o, a, b in occ_windows:
            rows += ctx.conn.execute(
                "SELECT ((bucket_start+?)%86400000)/3600000 AS h, lux_bin, SUM(seconds) FROM lux_occ_hour "
                "WHERE occ_device_id=? AND bucket_start>=? AND bucket_start<? GROUP BY h, lux_bin",
                (KST_OFFSET_MS, o.device_id, max(a, start), b),
            ).fetchall()
    else:
        for s, a, b in lux_windows:
            rows += ctx.conn.execute(
                "SELECT ((bucket_start+?)%86400000)/3600000 AS h, lux_bin, SUM(seconds) FROM lux_hist_hour "
                "WHERE device_id=? AND bucket_start>=? AND bucket_start<? GROUP BY h, lux_bin",
                (KST_OFFSET_MS, s.device_id, max(a, start), b),
            ).fetchall()

    matrix = [[0.0] * 24 for _ in LUX_LABELS]
    totals = [0.0] * len(LUX_LABELS)
    for hour, bin_no, seconds in rows:
        hours = seconds / 3600
        matrix[bin_no][hour] += hours
        totals[bin_no] += hours
    matrix = [[_r(v, 2) for v in row] for row in matrix]
    sum_hours = sum(totals)
    mode = max(range(len(totals)), key=totals.__getitem__) if sum_hours > 0 else None

    # 평균·최소·최대: 시간 집계로 (일 칸 중간의 방 경계도 칸 시작 기준으로 자를 수 있게). 평균은 coverage 가중
    lo = hi = None
    weighted = covered = 0.0
    column_ms = WEEK_MS if weekly else DAY_MS
    grid = [[[0.0, 0.0] for _ in range(24)] for _ in columns]
    for s, a, b in lux_windows:
        for bucket, avg, mn, mx, cov in ctx.conn.execute(
            "SELECT bucket_start, avg, min, max, coverage FROM rollup_hour "
            "WHERE device_id=? AND attribute='illuminance' AND bucket_start>=? AND bucket_start<?",
            (s.device_id, max(a, first), b),
        ):
            if bucket >= start:
                lo = mn if lo is None else min(lo, mn)
                hi = mx if hi is None else max(hi, mx)
                weighted += avg * cov
                covered += cov
            c = (bucket - first) // column_ms
            if 0 <= c < len(columns):
                h = ((bucket + KST_OFFSET_MS) % DAY_MS) // HOUR_MS
                grid[c][h][0] += avg * cov
                grid[c][h][1] += cov
    dates = [[_r(a / w, 1) if w > 0 else None for a, w in col] for col in grid]

    return {
        "period": period, "scope": scope, "bins": LUX_LABELS,
        "room": room,
        "occupancy_available": bool(occ_windows),
        "has_data": sum_hours > 0,
        "totals_hours": [_r(v, 2) for v in totals],
        "total_hours": _r(sum_hours, 1),
        "mode_bin": mode,
        "range80": most_time_range(totals),
        "matrix": matrix,
        "avg": _r(weighted / covered if covered else None, 1), "min": _r(lo, 1), "max": _r(hi, 1),
        "date_columns": columns, "date_grain": "week" if weekly else "day", "dates": dates,
    }


# ---- /api/occupancy ----------------------------------------------------------
def occupancy(ctx: Context, params: dict) -> dict:
    """장소(방)별 재실 비율. 재실 센서가 그 방에 있던 기간의 시간 칸만 모은다."""
    period = _choice(params, "period", OCC_PERIODS, "month")
    start = kst_day_start(ctx.now_ms) - (OCC_PERIODS[period] - 1) * DAY_MS
    occ_series = ctx.occupancy_series()
    places = sorted({p for s in occ_series for _, _, p, _ in ctx.room_history.overlapping(s.device_id, start, OPEN_END_MS)})
    lux_places = set(lux_rooms(ctx))
    devices = []
    for place in places:
        cells: dict[tuple[int, int], list[float]] = defaultdict(lambda: [0.0, 0.0])
        for s, a, b in _room_windows(ctx, occ_series, place, start, OPEN_END_MS):
            for wd, h, occ, kn in ctx.conn.execute(
                "SELECT ((((bucket_start+?)/86400000)+3)%7) AS wd, ((bucket_start+?)%86400000)/3600000 AS h, "
                "SUM(occupied_seconds), SUM(known_seconds) FROM occupancy_hour "
                "WHERE device_id=? AND bucket_start>=? AND bucket_start<? GROUP BY wd, h",
                (KST_OFFSET_MS, KST_OFFSET_MS, s.device_id, a, b),
            ):
                cells[(wd, h)][0] += occ
                cells[(wd, h)][1] += kn
        matrix = [[None] * 24 for _ in range(7)]
        occupied = known = 0.0
        peak, best = None, None
        for (wd, h), (occ, kn) in sorted(cells.items()):
            ratio = occ / kn if kn > 0 else None
            matrix[wd][h] = _r(ratio, 3)
            occupied += occ
            known += kn
            if ratio is not None and (best is None or ratio > best):
                best, peak = ratio, {"weekday": wd, "hour": h, "ratio": _r(ratio, 3)}
        devices.append({
            "id": place, "name": place, "matrix": matrix, "peak": peak,
            "ratio": _r(occupied / known, 3) if known > 0 else None,
            "known_hours": _r(known / 3600, 1),
            "lux_room": place if place in lux_places else None,
        })
    return {"period": period, "devices": devices}


# ---- /api/plugs ---------------------------------------------------------------
def _month_start(day_ms: int) -> int:
    """day_ms 가 속한 KST 달의 시작."""
    days = (day_ms + KST_OFFSET_MS) // DAY_MS
    y, m, d = _civil(days)
    return (days - d + 1) * DAY_MS - KST_OFFSET_MS


def _civil(days: int) -> tuple[int, int, int]:
    from datetime import date, timedelta
    day = date(1970, 1, 1) + timedelta(days=days)
    return day.year, day.month, day.day


def _prev_months(month_ms: int, count: int) -> list[int]:
    out = [month_ms]
    for _ in range(count - 1):
        out.append(_month_start(out[-1] - DAY_MS))
    return list(reversed(out))


def _to_kwh(value: float, unit) -> float:
    return value / 1000 if unit == "Wh" else value


def plugs(ctx: Context, params: dict) -> dict:
    period = _choice(params, "period", PLUG_PERIODS, "month")
    today = kst_day_start(ctx.now_ms)
    if period == "month":
        buckets = [today - (29 - i) * DAY_MS for i in range(30)]
        key_of = lambda d: d  # noqa: E731
    else:
        buckets = _prev_months(_month_start(today), 12)
        key_of = _month_start
    start = buckets[0]
    pos = {b: i for i, b in enumerate(buckets)}
    closed = ctx.closed_until or floor_hour(ctx.now_ms)
    energy_by_id = {s.device_id: s for s in ctx.index.get("energy", [])}
    power_by_id = {s.device_id: s for s in ctx.index.get("power", [])}

    def day_hours(day):
        return max(min(day + DAY_MS, closed) - day, 0) / HOUR_MS

    result = []
    total_kwh = [0.0] * len(buckets)
    any_energy = False
    for s in ctx.index.get("switch", []):
        on_hours = [0.0] * len(buckets)
        for day, avg, cov in ctx.conn.execute(
            "SELECT bucket_start, avg, coverage FROM rollup_day WHERE device_id=? AND attribute='switch' AND bucket_start>=?",
            (s.device_id, start),
        ):
            i = pos.get(key_of(day))
            if i is not None:
                on_hours[i] += avg * cov * day_hours(day)

        kwh = None
        estimated = False
        if s.device_id in energy_by_id:
            meter = energy_by_id[s.device_id]
            kwh = [0.0] * len(buckets)
            prev = ctx.conn.execute(
                "SELECT last_val FROM rollup_day WHERE device_id=? AND attribute='energy' AND bucket_start<? "
                "ORDER BY bucket_start DESC LIMIT 1", (s.device_id, start),
            ).fetchone()
            prev_last = prev[0] if prev else None
            for day, lo, last in ctx.conn.execute(
                "SELECT bucket_start, min, last_val FROM rollup_day WHERE device_id=? AND attribute='energy' "
                "AND bucket_start>=? ORDER BY bucket_start", (s.device_id, start),
            ):
                delta = last - prev_last if prev_last is not None else last - lo
                if delta < 0:  # 계량기 초기화
                    delta = last - lo
                prev_last = last
                i = pos.get(key_of(day))
                if i is not None:
                    kwh[i] += _to_kwh(delta, meter.unit)
        elif s.device_id in power_by_id:
            estimated = True
            kwh = [0.0] * len(buckets)
            for day, avg, cov in ctx.conn.execute(
                "SELECT bucket_start, avg, coverage FROM rollup_day WHERE device_id=? AND attribute='power' AND bucket_start>=?",
                (s.device_id, start),
            ):
                i = pos.get(key_of(day))
                if i is not None:
                    kwh[i] += avg * cov * day_hours(day) / 1000

        if kwh is not None:
            any_energy = True
            for i, v in enumerate(kwh):
                total_kwh[i] += v

        state = ctx.latest(s)
        power_now = None
        if s.device_id in power_by_id:
            latest_power = ctx.latest(power_by_id[s.device_id])
            power_now = _r(latest_power[1], 1) if latest_power else None
        today_on = ctx.conn.execute(
            "SELECT SUM(avg*coverage) FROM rollup_hour WHERE device_id=? AND attribute='switch' AND bucket_start>=?",
            (s.device_id, today),
        ).fetchone()[0]
        result.append({
            "id": s.device_id, "name": s.label, "room": s.room,
            "state": state[2] if state else None,
            "power_w": power_now,
            "today_on_hours": _r(today_on or 0.0, 1),
            "on_hours_total": _r(sum(on_hours), 1),
            "kwh_total": _r(sum(kwh), 2) if kwh is not None else None,
            "kwh": [_r(v, 3) for v in kwh] if kwh is not None else None,
            "estimated": estimated,
        })
    result.sort(key=lambda p: (-(p["kwh_total"] if p["kwh_total"] is not None else -1), -p["on_hours_total"]))
    return {"period": period, "buckets": buckets, "grain": "day" if period == "month" else "month",
            "plugs": result, "total_kwh": [_r(v, 3) for v in total_kwh] if any_energy else None}


# ---- /api/summary -------------------------------------------------------------
def _today_range(ctx: Context, s: Series, today: int):
    # 오늘 이 방으로 옮겨 왔으면 옮긴 뒤(칸 시작 기준)만 이 방의 오늘 범위다
    today = max(today, ctx.room_history.periods(s.device_id)[-1][0])
    row = ctx.conn.execute(
        "SELECT MIN(min), MAX(max) FROM rollup_hour WHERE device_id=? AND attribute=? AND bucket_start>=?",
        (s.device_id, s.attribute, today),
    ).fetchone()
    lo, hi = row[0], row[1]
    since = max(ctx.closed_until or today, today)
    fresh = ctx.conn.execute(
        "SELECT MIN(value_num), MAX(value_num) FROM readings "
        "WHERE device_id=? AND component=? AND capability=? AND attribute=? AND ts_ms>=?",
        (*s.key, since),
    ).fetchone()
    if fresh[0] is not None:
        lo = fresh[0] if lo is None else min(lo, fresh[0])
        hi = fresh[1] if hi is None else max(hi, fresh[1])
    return lo, hi


def summary(ctx: Context, params: dict) -> dict:
    today = kst_day_start(ctx.now_ms)
    rooms = ctx.rooms()
    # 카드는 지금 방만 (예전에만 있던 방은 차트 색 순서에만 들어간다)
    current = {s.place for attr in (*SENSOR_ATTRIBUTES, *AIR_METRICS) for s in ctx.live_index.get(attr, [])}
    cards: dict[str, dict] = {r: {"name": r, "color": ctx.color(r, rooms)} for r in rooms if r in current}
    for attr in ENV_ATTRIBUTES:
        for s in ctx.live_index.get(attr, []):
            latest = ctx.latest(s)
            if latest is None or latest[1] is None:
                continue
            lo, hi = _today_range(ctx, s, today)
            digits = 0 if attr == "illuminance" else 1
            card = cards[s.place]
            card[attr] = {"now": _r(latest[1], digits), "ts": latest[0],
                          "today_min": _r(lo, digits), "today_max": _r(hi, digits)}
    for s in ctx.occupancy_series(live=True):
        latest = ctx.latest(s)
        if latest is not None:
            cards[s.place]["occupancy"] = {
                "occupied": latest[2] in ("active", "present"), "ts": latest[0],
            }
    for attr in SUMMARY_AIR:  # 공기질은 데이터가 있을 때만 카드에 더한다
        for s in ctx.live_index.get(attr, []):
            cur = _air_now(ctx, s)
            if cur is not None:
                cards[s.place].setdefault("air", {})[attr] = cur
    out = []
    for card in cards.values():
        t, h = card.get("temperature"), card.get("humidity")
        if t and h:
            card["dew_point"] = _r(dew_point(t["now"], h["now"]), 1)
        out.append(card)
    return {"rooms": out, "closed_until": ctx.closed_until, "has_data": bool(out)}


# ---- /api/air: 공기질 현재값과 있는 항목 ----------------------------------------------
SUMMARY_AIR = ("fineDustLevel", "carbonDioxide")


def _air_grade(ctx: Context, s: Series) -> str | None:
    """같은 기기가 주는 등급의 최신값 (없으면 None)."""
    for grade_attr, metric in AIR_GRADES.items():
        if metric != s.attribute:
            continue
        for g in ctx.live_index.get(grade_attr, []):
            if g.device_id == s.device_id:
                row = ctx.latest(g)
                if row is not None and row[2] in GRADE_TEXT:
                    return row[2]
    return None


def _air_now(ctx: Context, s: Series) -> dict | None:
    latest = ctx.latest(s)
    if latest is None or latest[1] is None or not math.isfinite(latest[1]):
        return None
    unit = display_unit(s.unit or AIR_METRICS[s.attribute][1])
    digits = air_digits(s.attribute, unit)
    return {"now": _r(latest[1], digits), "unit": unit, "digits": digits, "ts": latest[0],
            "grade": _air_grade(ctx, s)}


def air(ctx: Context, params: dict) -> dict:
    """공기질 탭의 틀: 데이터가 있는 항목(단위별)과 방별 현재값. 차트는 /api/series 로 받는다."""
    rooms = ctx.rooms()
    metrics, cards = [], {}
    for attr, (label, default_unit, note) in AIR_METRICS.items():
        items = ctx.live_index.get(attr, [])
        if not items:
            continue  # 데이터가 없는 항목은 숨긴다 (집계 전 항목도 현재값은 보인다. 차트는 첫 집계 뒤)
        units = sorted({display_unit(s.unit or default_unit) for s in items}, key=lambda u: u or "")
        metrics.append({"key": attr, "label": label, "units": units, "note": note})
        for s in items:
            card = cards.setdefault(s.place, {"name": s.place, "color": ctx.color(s.place, rooms), "values": {}})
            cur = _air_now(ctx, s)
            if cur is not None:
                card["values"][attr] = cur
    # 데이터가 없는 항목은 자리만 둔다 (표의 "—", 차트 자리의 "측정기 없음"). 공기질 기기가 하나도 없으면 두지 않는다
    order = {key: i for i, (key, _) in enumerate(AIR_SLOTS)}
    present = {m["key"] for m in metrics}
    reserved = [{"key": key, "label": label, "pending": key not in AIR_METRICS, "order": order[key]}
                for key, label in AIR_SLOTS if metrics and key not in present]
    for m in metrics:
        m["order"] = order.get(m["key"], len(AIR_SLOTS))
    metrics.sort(key=lambda m: m["order"])
    return {"metrics": metrics, **({"reserved": reserved} if metrics else {}),
            "rooms": sorted(cards.values(), key=lambda c: c["name"]),
            "grades": GRADE_TEXT, "closed_until": ctx.closed_until}


# ---- /api/status, 경고 -----------------------------------------------------------
def _disk(ctx: Context) -> dict:
    usage = shutil.disk_usage(ctx.db_path.parent)
    size = 0
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(ctx.db_path) + suffix)
        if p.exists():
            size += p.stat().st_size
    return {"total": usage.total, "used": usage.used, "free": usage.free, "db_bytes": size}


def _batteries(ctx: Context) -> list[dict]:
    out = []
    for s in ctx.live_index.get("battery", []):
        latest = ctx.latest(s)
        if latest is not None and latest[1] is not None:
            out.append({"device_id": s.device_id, "name": s.label, "room": s.room,
                        "level": _r(latest[1], 0), "ts": latest[0]})
    return sorted(out, key=lambda b: b["level"])


def alerts(ctx: Context, disk: dict | None = None, batteries: list | None = None) -> list[dict]:
    out = []
    now = ctx.now_ms
    if ctx.meta("auth_state") == "reauth_required":
        out.append({"level": "critical", "text": "SmartThings 재인증이 필요합니다. RPi에서 stcollector auth 를 실행하세요."})
    last_ok = ctx.meta_int("last_ok_ms")
    if last_ok is not None and now - last_ok > STALE_COLLECT_MS:
        minutes = (now - last_ok) // 60000
        out.append({"level": "critical", "text": f"수집이 {minutes}분째 멈췄습니다."})
    fail_since = ctx.meta_int("history_fail_since_ms")
    if fail_since is not None and now - fail_since > STALE_HISTORY_MS:
        minutes = (now - fail_since) // 60000
        text = f"SmartThings 이력 조회가 {minutes}분째 실패하고 있습니다."
        fallback = ctx.meta_int("status_fallback_ms")
        if fallback is not None and fallback >= fail_since:
            text += " 그동안 현재값만 임시로 받고, 회복되면 밀린 이력을 다시 받습니다."
        out.append({"level": "warning", "text": text})
    finished = ctx.meta_int("rollup_finished_ms")
    if finished is not None and now - finished > STALE_ROLLUP_MS:
        out.append({"level": "warning", "text": "집계 작업이 2시간 넘게 실행되지 않았습니다."})
    disk = disk if disk is not None else _disk(ctx)
    if disk["free"] < LOW_DISK_BYTES:
        out.append({"level": "critical", "text": f"디스크 여유 공간이 {disk['free'] / 1024**3:.1f}GB 남았습니다."})
    for b in (batteries if batteries is not None else _batteries(ctx)):
        if b["level"] < LOW_BATTERY:
            out.append({"level": "warning", "text": f"{b['name']} 배터리 {b['level']:.0f}%"})
    current = _sysmon_current(ctx)
    if current is not None and now - int(current.get("ts_ms", 0)) <= SYSMON_STALE_MS:
        for kind in current.get("active") or []:
            if kind in SYSMON_ALERT_KINDS:
                level, text = SYSMON_ALERT_KINDS[kind]
                out.append({"level": level, "text": text})
    return out


def _gaps(ctx: Context, days: int = 14) -> list[dict]:
    """온습도·조도 센서가 모두 조용했던 시간 구간."""
    closed = ctx.closed_until
    if closed is None:
        return []
    start = closed - days * DAY_MS
    covered: set[int] = set()
    first = None
    for attr in ENV_ATTRIBUTES:
        for s in ctx.index.get(attr, []):
            for bucket, cov in ctx.conn.execute(
                "SELECT bucket_start, coverage FROM rollup_hour WHERE device_id=? AND attribute=? AND bucket_start>=?",
                (s.device_id, attr, start),
            ):
                if cov >= 0.5:
                    covered.add(bucket)
                    first = bucket if first is None else min(first, bucket)
    if first is None:
        return []
    gaps, run = [], None
    for hour in range(first, closed, HOUR_MS):
        if hour in covered:
            if run is not None:
                gaps.append({"start": run, "end": hour, "hours": (hour - run) // HOUR_MS})
                run = None
        elif run is None:
            run = hour
    if run is not None:
        gaps.append({"start": run, "end": closed, "hours": (closed - run) // HOUR_MS})
    return sorted(gaps, key=lambda g: -g["start"])[:10]


def status(ctx: Context, params: dict) -> dict:
    disk = _disk(ctx)
    batteries = _batteries(ctx)
    devices: dict[str, dict] = {}
    for attr, items in ctx.live_index.items():
        for s in items:
            latest = ctx.latest(s)
            if latest is None:
                continue
            d = devices.setdefault(s.device_id, {"id": s.device_id, "name": s.label, "room": s.room,
                                                 "last_ms": 0, "attributes": [], "pending": True})
            d["last_ms"] = max(d["last_ms"], latest[0])
            d["attributes"].append(attr)
            d["pending"] = d["pending"] and s.pending  # 모든 항목이 첫 집계 전이면 True
    battery_of = {b["device_id"]: b["level"] for b in batteries}
    for d in devices.values():
        d["battery"] = battery_of.get(d["id"])
        d["attributes"].sort()
    return {
        "mode": ctx.meta("mode"),
        "auth_state": ctx.meta("auth_state"),
        "last_ok_ms": ctx.meta_int("last_ok_ms"),
        "last_error": ctx.meta("last_error"),
        "last_error_ms": ctx.meta_int("last_error_ms"),
        "history_fail_since_ms": ctx.meta_int("history_fail_since_ms"),
        "history_failures": ctx.meta_int("history_failures"),
        "status_fallback_ms": ctx.meta_int("status_fallback_ms"),
        "rollup_finished_ms": ctx.meta_int("rollup_finished_ms"),
        "closed_until": ctx.closed_until,
        "disk": disk,
        "devices": sorted(devices.values(), key=lambda d: (d["room"] or "", d["name"])),
        "gaps": _gaps(ctx),
        "alerts": alerts(ctx, disk, batteries),
    }


# ---- /api/system: RPi 상태 ----------------------------------------------------
def _sysmon_current(ctx: Context) -> dict | None:
    """모니터가 tmpfs 에 쓴 현재값. 없거나 깨졌으면 None."""
    if ctx.sysmon_current is None:
        return None
    try:
        data = json.loads(Path(ctx.sysmon_current).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


_SYSMON_COLS = ("ts_ms", "temp_avg", "temp_min", "temp_max", "freq_avg", "load_avg", "undervolt_s", "overheat_s",
                "cpu_avg", "cpu_cores")


def _sysmon_rows(ctx: Context, start: int, end: int, with_hours: bool) -> dict | None:
    """sysmon.db 에서 [start, end) 의 1분·1시간 요약과 최근 이벤트. 모니터를 켠 적이 없으면 None.

    행은 _SYSMON_COLS 순서에 '분 수'(1분 요약은 1)를 붙인 튜플이다.
    """
    path = ctx.sysmon_db
    if path is None or not Path(path).exists():
        return None
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        # cpu_avg, cpu_cores, hours 는 모니터가 새 판으로 재시작해야 생긴다. 웹은 읽기 전용이라 없으면 비워 읽는다.
        cols = {r[1] for r in conn.execute("PRAGMA table_info(minutes)")}
        names = ", ".join(c if c in cols else "NULL" for c in _SYSMON_COLS)
        minutes = conn.execute(f"SELECT {names}, 1 FROM minutes WHERE ts_ms>=? AND ts_ms<? ORDER BY ts_ms",
                               (start, end)).fetchall()
        oldest_minute = conn.execute("SELECT MIN(ts_ms) FROM minutes").fetchone()[0]
        hours, oldest_hour = [], None
        if with_hours and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='hours'").fetchone():
            hours = conn.execute(f"SELECT {', '.join(_SYSMON_COLS)}, minutes FROM hours WHERE ts_ms>=? AND ts_ms<? "
                                 "ORDER BY ts_ms", (start - start % HOUR_MS, end)).fetchall()
            oldest_hour = conn.execute("SELECT MIN(ts_ms) FROM hours").fetchone()[0]
        events = conn.execute(
            "SELECT id, kind, start_ms, end_ms, seconds, interrupted, temp_c, freq_mhz, load1, procs_json "
            "FROM events ORDER BY start_ms DESC, id DESC LIMIT ?", (SYSMON_EVENT_LIMIT,),
        ).fetchall()
    except sqlite3.OperationalError:  # 모니터가 표를 만들기 전
        return None
    finally:
        conn.close()
    return {"minutes": minutes, "hours": hours, "events": events,
            "oldest_minute": oldest_minute, "oldest_hour": oldest_hour}


def _cpu_count() -> int:
    """load 를 % 로 바꿀 때 나눌 코어 수.

    Linux 의 os.cpu_count() 는 켜져 있는 코어 수(_SC_NPROCESSORS_ONLN)라서
    maxcpus=1 로 부팅한 RPi 에서는 1 이 된다. 알 수 없으면 1 로 둔다.
    """
    return os.cpu_count() or 1


def _cores(raw) -> dict[str, float]:
    """minutes.cpu_cores JSON 을 {코어 번호: 사용률}로. 깨졌거나 없으면 빈 dict."""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): float(v) for k, v in data.items()
            if str(k).isdigit() and isinstance(v, (int, float)) and not isinstance(v, bool)}


def _mean(values: list):
    return sum(values) / len(values) if values else None


def _sysmon_grid(period: str, start: int, end: int, minute_from: int | None,
                 hour_from: int | None) -> tuple[list[int], int | None]:
    """구간 시작 시각들과, 그 앞은 1시간 구간인 경계 (없으면 None).

    24시간 보기는 1분 요약이 있는 동안 5분, 그 앞은 1시간 요약으로 1시간 구간이다.
    경계는 1분 요약의 첫 정시라서 두 구간이 겹치거나 비지 않는다.
    1분 요약보다 이른 1시간 요약이 없으면(보관 기간이 아직 안 지남) 나누지 않는다.
    """
    bucket_ms = SYSMON_PERIODS[period][0]
    if minute_from is None:
        minute_from = end
    split = minute_from + (-minute_from) % HOUR_MS
    if period != "24h" or hour_from is None or hour_from >= split - HOUR_MS or split <= start:
        return list(range(start, end, bucket_ms)), None
    split = min(split, end)
    hourly = list(range(start - start % HOUR_MS, split, HOUR_MS))
    return hourly + list(range(split, end, bucket_ms)), split


def _ref_series(ctx: Context, params: dict) -> Series | None:
    """상태 탭에서 CPU 온도와 견줄 온도 센서 (ref=기기 id). 없으면 None."""
    raw = params.get("ref")
    if not raw:
        return None
    if not _DEVICE_RE.match(raw):
        raise BadRequest("ref 값이 올바르지 않습니다")
    for s in ctx.index.get("temperature", []):
        if s.device_id == raw:
            return s
    raise BadRequest("알 수 없는 ref 입니다")


def _ref_values(ctx: Context, s: Series, buckets: list[int], end: int) -> list[float | None]:
    """구간마다 비교 온도의 시간 가중 평균 (°C). 센서는 바뀔 때만 보고하므로 값을 유지 시간만큼 이어 본다."""
    count = len(buckets)
    if not count:
        return []
    ends = buckets[1:] + [end]
    weight, total = [0] * count, [0.0] * count
    hold = RollupSettings().hold_ms("temperature")
    for a, b, value, _ in iter_segments(ctx.conn, s, buckets[0], end, hold):
        i = max(0, bisect_right(buckets, a) - 1)
        while i < count and buckets[i] < b:
            lo, hi = max(a, buckets[i]), min(b, ends[i])
            if hi > lo:
                weight[i] += hi - lo
                total[i] += value * (hi - lo)
            i += 1
    return [_r(_to_celsius(t / w, s.unit), 1) if w else None for t, w in zip(total, weight)]


def _ref_current(ctx: Context, s: Series) -> dict:
    row = ctx.latest(s)
    hold = RollupSettings().hold_ms("temperature")
    temp = None
    if row is not None and row[1] is not None and ctx.now_ms - row[0] <= hold:
        temp = _r(_to_celsius(row[1], s.unit), 1)
    return {"id": s.device_id, "name": s.place, "temp_c": temp, "ts_ms": row[0] if row else None}


def system(ctx: Context, params: dict) -> dict:
    now = ctx.now_ms
    period = _choice(params, "period", SYSMON_PERIODS, "24h")
    bucket_ms, _ = SYSMON_PERIODS[period]
    # 1시간 보기는 끝난 분까지만 쓴다. 진행 중인 분은 아직 1분 요약이 없어 끝이 늘 비기 때문이다.
    latest = now - now % bucket_ms + (bucket_ms if period == "24h" else 0)
    asked = _end_param(params)
    end = latest if asked is None else min(latest, asked - asked % bucket_ms)
    start = end - SYSMON_CHUNKS[period]
    ref = _ref_series(ctx, params)
    current = _sysmon_current(ctx)
    data = _sysmon_rows(ctx, start, end, period == "24h")
    has_db = data is not None
    data = data or {"minutes": [], "hours": [], "events": [], "oldest_minute": None, "oldest_hour": None}

    by_minute = {r[0]: r for r in data["minutes"]}
    for p in (current or {}).get("pending") or []:  # 아직 DB에 저장되지 않은 최근 분
        if isinstance(p, dict) and isinstance(p.get("ts_ms"), int) and start <= p["ts_ms"] < end:
            by_minute[p["ts_ms"]] = (p["ts_ms"], p.get("temp_avg"), p.get("temp_min"), p.get("temp_max"),
                                     p.get("freq_avg"), p.get("load_avg"), p.get("undervolt_s", 0), p.get("overheat_s", 0),
                                     p.get("cpu_avg"), p.get("cpu_cores"), 1)
    minute_from = data["oldest_minute"]
    if by_minute:
        minute_from = min(by_minute) if minute_from is None else min(minute_from, min(by_minute))
    buckets, split = _sysmon_grid(period, start, end, minute_from, data["oldest_hour"])
    count = len(buckets)
    ends = buckets[1:] + [end]

    groups: list[list[tuple]] = [[] for _ in range(count)]
    for ts, row in by_minute.items():
        if split is not None and ts < split:
            continue  # 경계 앞은 1시간 요약을 쓴다
        i = bisect_right(buckets, ts) - 1
        if i >= 0:
            groups[i].append(row)
    for row in data["hours"]:
        if split is not None and row[0] < split:
            i = bisect_right(buckets, row[0]) - 1
            if i >= 0 and buckets[i] == row[0]:
                groups[i].append(row)

    def column(index, fn, digits):
        out = []
        for rows in groups:
            values = [r[index] for r in rows if r[index] is not None]
            out.append(_r(fn(values), digits) if values else None)
        return out

    # 코어별: {"0": [구간별 평균 또는 null, ...], "1": [...]}. 코어 번호는 숫자 순서
    core_values: dict[str, list[list[float]]] = {}
    for i, rows in enumerate(groups):
        for r in rows:
            for core, pct in _cores(r[9]).items():
                core_values.setdefault(core, [[] for _ in range(count)])[i].append(pct)
    cpu_cores = {core: [_r(_mean(v), 1) if v else None for v in core_values[core]]
                 for core in sorted(core_values, key=int)}

    oldest = [v for v in (data["oldest_minute"], data["oldest_hour"] if period == "24h" else None) if v is not None]
    oldest_ms = min(oldest) if oldest else (min(by_minute) if by_minute else None)
    series = {
        "buckets": buckets,
        "temp_avg": column(1, _mean, 1), "temp_min": column(2, min, 1), "temp_max": column(3, max, 1),
        "freq": column(4, _mean, 0), "load": column(5, _mean, 2), "cpu": column(8, _mean, 1),
        "cpu_cores": cpu_cores,
        "undervolt_s": [sum(r[6] or 0 for r in rows) for rows in groups],
        "overheat_s": [sum(r[7] or 0 for r in rows) for rows in groups],
        "coverage": [_r(min(1.0, sum(r[10] for r in rows) * 60000 / (e - b)), 2) if rows else None
                     for rows, b, e in zip(groups, buckets, ends)],
    }
    if ref is not None:
        series["ref_temp"] = _ref_values(ctx, ref, buckets, end)
    events = data["events"]

    out_events = []
    for r in events:
        try:
            procs = json.loads(r[9]) if r[9] else []
        except ValueError:
            procs = []
        out_events.append({"id": r[0], "kind": r[1], "start": r[2], "end": r[3], "seconds": r[4],
                           "interrupted": bool(r[5]), "temp_c": _r(r[6], 1), "freq_mhz": _r(r[7], 0),
                           "load1": _r(r[8], 2), "procs": procs})

    view = None
    if current is not None:
        ts = int(current.get("ts_ms", 0))
        view = {k: current.get(k) for k in ("ts_ms", "temp_c", "freq_mhz", "load1", "cpu_pct", "cpu_pct_1m", "cpu_cores", "mem_total_mb", "mem_avail_mb",
                                            "uptime_s", "undervoltage", "disk_free_gb", "disk_total_gb", "capabilities")}
        view["active"] = current.get("active") or []
        view["top"] = current.get("top") or []
        view["stale"] = now - ts > SYSMON_STALE_MS
    return {"available": has_db or current is not None, "cpu_count": _cpu_count(), "current": view,
            "period": period, "bucket_ms": bucket_ms, "view_ms": SYSMON_PERIODS[period][0] * SYSMON_PERIODS[period][1],
            "end": end, "hourly_until": split, "oldest_ms": oldest_ms,
            "has_older": oldest_ms is not None and oldest_ms < buckets[0],
            "series": series, "events": out_events,
            "ref": _ref_current(ctx, ref) if ref is not None else None}


# ---- /api/network: 공유기 인터넷 송수신량 ------------------------------------------------
def _net_current(ctx: Context) -> dict | None:
    path = ctx.netmon.get("current")
    if path is None:
        return None
    try:
        data = json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _net_hours(ctx: Context, start: int, end: int, current: dict | None) -> tuple[dict[int, list], int | None, bool]:
    """[start, end) 의 시간별 [받기, 보내기, 기록 길이 ms, 받기 최대 bps, 보내기 최대 bps], 첫 기록 시각, DB 유무.

    hours_done 앞은 1시간 요약, 그 뒤(아직 묶지 않은 시간)는 1분 기록과 현재값 파일의 저장 전 기록으로 계산한다.
    """
    pending = []
    for r in (current or {}).get("pending") or []:
        if isinstance(r, list) and len(r) == 4 and all(isinstance(v, int) and not isinstance(v, bool) for v in r) \
                and r[1] > 0:
            pending.append(tuple(r))
    path = ctx.netmon.get("db")
    hours: dict[int, list] = {}
    oldest = min((r[0] for r in pending), default=None)
    if path is None or not Path(path).exists():
        minutes = [r for r in pending if start <= r[0] < end]
        for row in hour_rows(minutes):
            hours[row[0]] = list(row[1:6])
        return hours, (oldest - oldest % HOUR_MS if oldest is not None else None), False
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='hours_done'").fetchone()
        done = int(row[0]) if row and str(row[0]).isdigit() else None
        first = start - start % HOUR_MS
        if done is not None:
            for r in conn.execute("SELECT ts_ms, rx_bytes, tx_bytes, covered_ms, rx_max_bps, tx_max_bps FROM hours "
                                  "WHERE ts_ms>=? AND ts_ms<? ORDER BY ts_ms", (first, min(end, done))):
                hours[r[0]] = list(r[1:])
        lo = max(first, done or 0)
        minutes = {r[0]: r for r in conn.execute(
            "SELECT ts_ms, span_ms, rx_bytes, tx_bytes FROM minutes WHERE ts_ms>=? AND ts_ms<?", (lo, end))}
        firsts = [conn.execute("SELECT MIN(ts_ms) FROM hours").fetchone()[0],
                  conn.execute("SELECT MIN(ts_ms) FROM minutes").fetchone()[0], oldest]
    except sqlite3.OperationalError:  # 모니터가 표를 만들기 전
        return {}, None, False
    finally:
        conn.close()
    for r in pending:
        if lo <= r[0] < end:
            minutes.setdefault(r[0], r)
    for row in hour_rows(sorted(minutes.values())):
        hours[row[0]] = list(row[1:6])
    firsts = [v for v in firsts if v is not None]
    oldest = min(firsts) if firsts else None
    return hours, (oldest - oldest % HOUR_MS if oldest is not None else None), True


def _net_buckets(ctx: Context, period: str, end: int | None) -> tuple[str, list[int], int]:
    """구간 시작 시각들과 마지막 구간의 끝. 진행 중인 시·일·주도 넣는다 (1분 기록으로 바로 보인다)."""
    grain, _ = TREND_PERIODS[period]
    now = ctx.now_ms
    step, start_of = {"hour": (HOUR_MS, floor_hour), "day": (DAY_MS, kst_day_start),
                      "week": (WEEK_MS, kst_week_start)}[grain]
    latest = start_of(now) + step
    stop = latest if end is None else min(latest, start_of(end))
    count = TREND_CHUNKS[period]
    return grain, [stop - (count - i) * step for i in range(count)], stop


def network(ctx: Context, params: dict) -> dict:
    period = _choice(params, "period", TREND_PERIODS, "24h")
    grain, buckets, stop = _net_buckets(ctx, period, _end_param(params))
    current = _net_current(ctx) if ctx.netmon.get("enabled") else None
    hours, oldest, has_db = _net_hours(ctx, buckets[0], stop, current) if ctx.netmon.get("enabled") else ({}, None, False)
    count, now = len(buckets), ctx.now_ms
    ends = buckets[1:] + [stop]
    sums = [[0, 0, 0, None, None] for _ in range(count)]
    for hour, (rx, tx, covered, rx_max, tx_max) in hours.items():
        i = bisect_right(buckets, hour) - 1
        if i < 0 or hour >= stop:
            continue
        g = sums[i]
        g[0] += rx
        g[1] += tx
        g[2] += covered
        for k, v in ((3, rx_max), (4, tx_max)):
            if v is not None:
                g[k] = v if g[k] is None else max(g[k], v)
    cov, gb_rx, gb_tx, avg_rx, avg_tx, max_rx, max_tx = [], [], [], [], [], [], []
    for g, b, e in zip(sums, buckets, ends):
        length = min(e, now) - b
        if not g[2] or length <= 0:
            for col in (cov, gb_rx, gb_tx, avg_rx, avg_tx, max_rx, max_tx):
                col.append(None)
            continue
        cov.append(_r(min(1.0, g[2] / length), 2))
        gb_rx.append(_r(g[0] / 1e9, 6))
        gb_tx.append(_r(g[1] / 1e9, 6))
        avg_rx.append(_r(g[0] * 8000 / g[2] / 1e6, 2))
        avg_tx.append(_r(g[1] * 8000 / g[2] / 1e6, 2))
        max_rx.append(_r(g[3] / 1e6, 2) if g[3] is not None else None)
        max_tx.append(_r(g[4] / 1e6, 2) if g[4] is not None else None)
    # 색은 범주 색 순서 (0 받기, 1 보내기). 속도 띠는 평균~최대 (약 1분 평균 속도의 최댓값)
    volume = [{"id": "rx", "name": "받기", "color": 0, "avg": gb_rx, "min": None, "max": None, "coverage": cov},
              {"id": "tx", "name": "보내기", "color": 1, "avg": gb_tx, "min": None, "max": None, "coverage": cov}]
    speed = [{"id": "rx", "name": "받기", "color": 0, "avg": avg_rx, "min": avg_rx, "max": max_rx, "coverage": cov},
             {"id": "tx", "name": "보내기", "color": 1, "avg": avg_tx, "min": avg_tx, "max": max_tx, "coverage": cov}]

    view = None
    if current is not None:
        ts = current.get("ts_ms") if isinstance(current.get("ts_ms"), int) else 0
        interval_ms = max(1, int(current.get("interval_s") or ctx.netmon.get("interval_s") or 60)) * 1000
        last = current.get("last") if isinstance(current.get("last"), dict) else None
        fresh_last = last is not None and isinstance(last.get("ts_ms"), int) and now - last["ts_ms"] <= 3 * interval_ms
        link = current.get("link") if isinstance(current.get("link"), dict) else {}
        today = kst_day_start(now)
        day_hours = hours if buckets[0] <= today and stop >= now else _net_hours(ctx, today, now + 1, current)[0]
        rx_today = sum(v[0] for h, v in day_hours.items() if h >= today)
        tx_today = sum(v[1] for h, v in day_hours.items() if h >= today)

        def mbps(value, digits):
            n = _number(value)
            return _r(n / 1e6, digits) if n is not None else None

        view = {
            "ts_ms": ts, "stale": now - ts > 3 * interval_ms,
            "rx_mbps": mbps(last.get("rx_bps"), 2) if fresh_last else None,
            "tx_mbps": mbps(last.get("tx_bps"), 2) if fresh_last else None,
            "today_rx_gb": _r(rx_today / 1e9, 3), "today_tx_gb": _r(tx_today / 1e9, 3),
            "link_down_mbps": mbps(link.get("down_bps"), 0), "link_up_mbps": mbps(link.get("up_bps"), 0),
            "link_status": link.get("status") if isinstance(link.get("status"), str) else None,
            "error": current.get("error") if isinstance(current.get("error"), str) else None,
            "error_since": current.get("error_since") if isinstance(current.get("error_since"), int) else None,
        }
    return {"enabled": bool(ctx.netmon.get("enabled")), "available": has_db or current is not None,
            "period": period, "grain": grain, "view": TREND_PERIODS[period][1], "buckets": buckets,
            "oldest_ms": oldest, "has_older": oldest is not None and oldest < buckets[0],
            "volume": {"unit": "GB", "digits": 2, "series": volume},
            "speed": {"unit": "Mbps", "digits": 1, "series": speed},
            "current": view}


def meta(ctx: Context, params: dict) -> dict:
    rooms = ctx.rooms()

    def listing(items):
        return [{"id": s.device_id, "name": s.place, "color": ctx.color(s.place, rooms)} for s in items]

    return {
        "now": ctx.now_ms,
        "version": __version__,
        "closed_until": ctx.closed_until,
        "rooms": rooms,
        "sensors": {
            "temperature": listing(ctx.index.get("temperature", [])),
            "humidity": listing(ctx.index.get("humidity", [])),
            "illuminance": listing(ctx.index.get("illuminance", [])),
            "occupancy": listing(ctx.occupancy_series()),
        },
        "lux_rooms": lux_rooms(ctx),
        "bins": LUX_LABELS,
        "alerts": alerts(ctx),
    }



# ---- /hub/status: SmartThings 허브용 요약 -----------------------------------------
# 허브의 Edge 드라이버가 60초마다 읽는다. 로그인 없이 허용 주소에서만 열리므로
# 기기·방 이름, 오류 문구, 비밀값을 넣지 않는다. 새로 측정하지 않고 저장된 최근 값만 읽는다.
# 수집 판정 (contact 이상 = open 은 ok=false 일 때):
#   reauth   SmartThings 재인증 필요                     -> 이상
#   unknown  수집이 한 번도 성공한 적 없음               -> 이상
#   stopped  마지막 수집 성공이 30분(STALE_COLLECT_MS) 넘음 -> 이상
#   history  이력 조회가 10분 넘게 연속 실패 (현재값 임시 수집 중일 수 있음)
#            -> 60분(HUB_HISTORY_ALERT_MS)을 넘기면 이상, 그 전에는 정상으로 둔다
#   ok       그 밖
HUB_HISTORY_ALERT_MS = 60 * 60 * 1000
HUB_STATE_TEXT = {
    "ok": "정상", "history": "이력 지연", "stopped": "수집 멈춤", "reauth": "재인증 필요", "unknown": "수집 기록 없음",
}


def _kst_text(ms: int | None) -> str | None:
    if ms is None:
        return None
    t = time.gmtime((ms + KST_OFFSET_MS) // 1000)
    return f"{t.tm_mon:02d}-{t.tm_mday:02d} {t.tm_hour:02d}:{t.tm_min:02d}"


def collect_health(ctx: Context) -> tuple[str, bool, int | None]:
    """(상태, 정상 여부, 지속 분). 판정 기준은 위 주석."""
    now = ctx.now_ms
    if ctx.meta("auth_state") == "reauth_required":
        return "reauth", False, None
    last_ok = ctx.meta_int("last_ok_ms")
    if last_ok is None:
        return "unknown", False, None
    if now - last_ok > STALE_COLLECT_MS:
        return "stopped", False, (now - last_ok) // 60000
    fail_since = ctx.meta_int("history_fail_since_ms")
    if fail_since is not None and now - fail_since > STALE_HISTORY_MS:
        return "history", now - fail_since <= HUB_HISTORY_ALERT_MS, (now - fail_since) // 60000
    return "ok", True, None


HUB_CPU_WINDOW_MIN = 5  # CPU 사용률: 끝난 1분 요약 최근 5개의 평균
HUB_TEMP_MAX_AGE_MS = 3 * 60_000  # CPU 온도 1분 평균으로 쓸 끝난 분의 최대 나이 (분 시작 기준)


def _hub_minutes(ctx: Context, current: dict | None) -> dict[int, tuple]:
    """허브용 최근 끝난 분들의 {ts_ms: (temp_avg, cpu_avg)}. 진행 중인 분은 뺀다.

    DB 에 아직 안 들어간 분은 현재값 파일의 pending 에서 가져온다 (pending 끝에는 진행 중인 분도 있다).
    """
    end = ctx.now_ms - ctx.now_ms % 60_000
    start = end - HUB_CPU_WINDOW_MIN * 60_000
    rows: dict[int, tuple] = {}
    path = ctx.sysmon_db
    if path is not None and Path(path).exists():
        try:
            conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            conn = None
        if conn is not None:
            try:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(minutes)")}
                cpu = "cpu_avg" if "cpu_avg" in cols else "NULL"
                for ts, temp, cpu_avg in conn.execute(
                        f"SELECT ts_ms, temp_avg, {cpu} FROM minutes WHERE ts_ms>=? AND ts_ms<?", (start, end)):
                    rows[ts] = (temp, cpu_avg)
            except sqlite3.Error:  # 모니터가 표를 만들기 전
                pass
            finally:
                conn.close()
    for p in (current or {}).get("pending") or []:
        ts = p.get("ts_ms") if isinstance(p, dict) else None
        if isinstance(ts, int) and start <= ts < end:
            rows[ts] = (p.get("temp_avg"), p.get("cpu_avg"))
    return rows


def _number(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def hub_status(ctx: Context) -> dict:
    state, ok, minutes = collect_health(ctx)
    text = HUB_STATE_TEXT[state] + (f" {minutes}분" if minutes is not None else "")
    last_ok = ctx.meta_int("last_ok_ms")
    current = _sysmon_current(ctx)
    fresh = current is not None and ctx.now_ms - int(current.get("ts_ms", 0) or 0) <= SYSMON_STALE_MS

    def num(key, digits):
        value = current.get(key) if fresh else None
        return _r(float(value), digits) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    try:
        disk = shutil.disk_usage(ctx.db_path.parent)
        disk_pct = _r(disk.used / disk.total * 100, 1) if disk.total else None
    except OSError:
        disk_pct = None

    # 앱 기록을 줄이려고 순간값 대신 평균을 보낸다. 분 기록이 아직 없으면(모니터 막 시작) 예전처럼 현재값.
    temp_c = num("temp_c", 1)
    cpu_pct = num("cpu_pct_1m", 1) if num("cpu_pct_1m", 1) is not None else num("cpu_pct", 1)
    if fresh:
        recent = _hub_minutes(ctx, current)
        temps = [(ts, t) for ts, (t, _) in recent.items() if _number(t) is not None]
        if temps:
            ts, t = max(temps)
            if ctx.now_ms - ts <= HUB_TEMP_MAX_AGE_MS:
                temp_c = _r(float(t), 1)
        cpus = [_number(c) for _, c in recent.values() if _number(c) is not None]
        if cpus:
            cpu_pct = _r(sum(cpus) / len(cpus), 1)
    return {
        "now_ms": ctx.now_ms,
        "collect_ok": ok,
        "collect_state": state,
        "collect_text": text,
        "last_ok_ms": last_ok,
        "last_ok_text": _kst_text(last_ok),
        "cpu_temp_c": temp_c,  # 가장 최근 끝난 1분의 평균
        "cpu_mhz": num("freq_mhz", 0),
        "cpu_pct": cpu_pct,  # 끝난 1분 요약 최근 5개(cpu_avg)의 평균
        "disk_used_pct": disk_pct,
        "sysmon_fresh": fresh,
    }

# 집계가 바뀌어야 결과가 바뀌는 API (rollup 완료 시각으로 캐시)
# ---- /api/plants, /api/plant-dli: 식물 탭 ----------------------------------------------
PLANT_DAYS = {"14": 14, "30": 30, "90": 90}


def _illum(ctx: Context, device_id: str | None) -> Series | None:
    return next((s for s in ctx.index.get("illuminance", []) if s.device_id == device_id), None)


def _plant_view(ctx: Context, p: dict) -> dict:
    stage = plantmod.stage_of(p["preset"], p["stage"])
    sensor = _illum(ctx, p["device_id"])
    light_key = plantmod.light_key(p["light"])
    light = plantmod.LIGHT_SOURCES[light_key]
    preset_values = stage is not None and (stage[2], stage[3]) == (p["target_low"], p["target_high"])
    return {
        **{k: p[k] for k in ("id", "name", "preset", "stage", "target_low", "target_high", "device_id",
                             "watts", "lamp_count")},
        "light": light_key,
        "preset_label": plantmod.PRESETS[p["preset"]]["label"] if p["preset"] in plantmod.PRESETS else p["preset"],
        "stage_label": stage[1] if stage and p["stage"] else None,
        # 프리셋 값을 그대로 쓰면 그 값의 추정 여부, 사용자가 고친 값이면 "직접 입력"
        "target_source": ("estimated" if stage[4] else "reference") if preset_values else "user",
        "sensor_name": sensor.place if sensor else None,
        "light_label": light[0],
        "light_factor": light[1],
        "light_estimated": light[2],
    }


def plants_info(ctx: Context, params: dict) -> dict:
    store = ctx.plants
    return {
        "plants": [_plant_view(ctx, p) for p in (store.list() if store else [])],
        "presets": [{"key": k, "label": v["label"], "stages": [
            {"key": st[0], "label": st[1], "low": st[2], "high": st[3], "estimated": st[4]} for st in v["stages"]]}
            for k, v in plantmod.PRESETS.items()],
        "lights": [{"key": k, "label": v[0], "factor": v[1], "estimated": v[2]} for k, v in plantmod.LIGHT_SOURCES.items()],
        "sensors": [{"id": s.device_id, "name": s.place} for s in ctx.index.get("illuminance", [])],
        "max_plants": plantmod.MAX_PLANTS,
    }


def _plant_hours(ctx: Context, s: Series, start: int) -> dict[int, tuple[float, int, int]]:
    """[start, 지금) 의 시간별 (평균 lux, 데이터 ms, 길이 ms). 집계된 시간은 rollup_hour, 그 뒤는 원본."""
    now = ctx.now_ms
    closed = ctx.closed_until
    live_from = max(start, closed if closed is not None else floor_hour(now) - 2 * DAY_MS)
    hours: dict[int, tuple[float, int, int]] = {}
    for b, avg, cov in ctx.conn.execute(
        "SELECT bucket_start, avg, coverage FROM rollup_hour WHERE device_id=? AND attribute='illuminance' "
        "AND bucket_start>=? AND bucket_start<?", (s.device_id, start, live_from),
    ):
        hours[b] = (avg, int(round(cov * HOUR_MS)), HOUR_MS)
    if live_from < now:
        hold = RollupSettings().hold_ms("illuminance")
        segs = iter_segments(ctx.conn, RollupSeries(*s.key), live_from, now, hold)
        for h, b in aggregate_hours(segs).items():
            if b[0] > 0:
                hours[h] = (b[1] / b[0], b[0], min(HOUR_MS, now - h))
    return hours


def plant_dli(ctx: Context, params: dict) -> dict:
    raw = params.get("id", "")
    if not raw.isdigit() or len(raw) > 9:
        raise BadRequest("id 값이 올바르지 않습니다")
    days_n = PLANT_DAYS[_choice(params, "days", PLANT_DAYS, "30")]
    p = ctx.plants.get(int(raw)) if ctx.plants else None
    if p is None:
        raise BadRequest("없는 식물입니다")
    view = _plant_view(ctx, p)
    s = _illum(ctx, p["device_id"])
    now = ctx.now_ms
    today = kst_day_start(now)
    out = {"plant": view, "days": days_n, "has_data": False}
    if s is None:
        return out
    first = today - (days_n - 1) * DAY_MS
    since = min(first, today - plantmod.AVERAGE_DAYS * DAY_MS)
    hours = _plant_hours(ctx, s, since)
    factor = plantmod.light_factor(p["light"])
    all_days = list(range(since, today + DAY_MS, DAY_MS))
    dli = plantmod.daily_dli(hours, all_days, factor)
    td = dli[today]
    profile = plantmod.hour_profile(hours, today - plantmod.AVERAGE_DAYS * DAY_MS, today, factor)
    fc = plantmod.forecast(td, now, profile)
    recent = [dli[d] for d in range(today - plantmod.AVERAGE_DAYS * DAY_MS, today, DAY_MS)]
    complete = [x for x in recent if x.coverage >= plantmod.COMPLETE_COVERAGE]
    avg7 = sum(x.total for x in complete) / len(complete) if len(complete) >= 3 else None
    oldest = ctx.conn.execute("SELECT MIN(bucket_start) FROM rollup_hour WHERE device_id=? AND attribute='illuminance'",
                              (s.device_id,)).fetchone()[0]
    elapsed = max(1, now - today)
    shown = [dli[d] for d in range(first, today + DAY_MS, DAY_MS)]
    out.update({
        "has_data": any(x.covered_ms for x in shown) or bool(td.covered_ms),
        "factor": factor,
        "oldest_ms": oldest,
        "complete_coverage": plantmod.COMPLETE_COVERAGE,
        "bars": [{"day": x.day, "total": _r(x.total, 3),
                  "coverage": _r(min(1.0, x.coverage), 3), "today": x.day == today} for x in shown],
        "today": {"so_far": _r(td.total, 3), "coverage": _r(min(1.0, td.covered_ms / elapsed), 3), "forecast": _r(fc, 3)},
        "recent": {"days": len(complete), "of": plantmod.AVERAGE_DAYS, "avg": _r(avg7, 3),
                   "verdict": plantmod.verdict(avg7, p["target_low"], p["target_high"])},
    })
    return out


def plant_write(ctx: Context, path: str, data) -> dict:
    """식물 저장·삭제 (POST). 검사는 plants.validate, 쓰기는 PlantStore 만 한다."""
    store = ctx.plants
    if not isinstance(data, dict):
        raise plantmod.PlantError("요청 형식이 올바르지 않습니다")
    raw_id = data.get("id")
    if raw_id is not None and (isinstance(raw_id, bool) or not isinstance(raw_id, int) or not 0 < raw_id < 10**9):
        raise plantmod.PlantError("id 값이 올바르지 않습니다")
    if path.endswith("/delete"):
        if raw_id is None or not store.delete(raw_id):
            raise plantmod.PlantError("없는 식물입니다")
        return {"ok": True}
    values = plantmod.validate(data, {s.device_id for s in ctx.index.get("illuminance", [])})
    saved = store.save(values, raw_id)
    return {"ok": True, "plant": _plant_view(ctx, saved)}


# ---- /api/collect-now: 기기 목록 새로고침, 측정값 지금 가져오기 -------------------------------
def collect_now(ctx: Context, params: dict) -> dict:
    """요청 가능 여부와 지난 결과. 처리는 수집기가 한다 (control.py)."""
    if ctx.control is None:
        return {"available": False}
    out = ctx.control.status(ctx.now_ms)
    out.update({"available": True, "now_ms": ctx.now_ms, "mode": ctx.meta("mode"),
                "last_ok_ms": ctx.meta_int("last_ok_ms")})
    return out


ROLLUP_ROUTES = {"/api/series": series, "/api/lux-dist": lux_dist, "/api/occupancy": occupancy, "/api/plugs": plugs}
# 현재값을 포함하는 API (짧게만 캐시)
LIVE_ROUTES = {"/api/summary": summary, "/api/status": status, "/api/meta": meta, "/api/system": system, "/api/air": air,
               "/api/network": network, "/api/plants": plants_info, "/api/plant-dli": plant_dli,
               "/api/collect-now": collect_now}
