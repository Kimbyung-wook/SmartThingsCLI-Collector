#!/usr/bin/env python3
"""개발·성능 측정용 가짜 데이터 생성기. 실제 RPi의 DB에 절대 쓰지 마세요.

    python tools/generate_fake_data.py --db <경로> [--days 400] [--seed 7]

온습도 5, 조도 5, 재실 2, 플러그 10기(그중 6기는 전력 측정), 공기질 측정기 2기를 흉내 낸다.
방 이동 사례: 20일 전 14:30(KST)에 작은방과 베란다의 온습도·조도 센서를 맞바꿔 달았다(방 이력 device_rooms).
대시보드의 방 단위 화면에서 이동 전 값은 이전 방, 뒤 값은 새 방에 보이고, 두 방 모두 끊기지 않고 이어진다.
공기질 2기는 PM2.5 를 서로 다른 capability 로, TVOC 를 서로 다른 단위로 보낸다 (묶기·단위 확인용).
센서처럼 값이 일정 이상 변하거나 일정 시간이 지났을 때만 보고한다.
수집 중단 구간도 넣어서 coverage 표시를 확인할 수 있다.
DB 옆 sysmon/ 폴더에 시스템 모니터의 가짜 기록(sysmon.db, current.json)도 만든다.
DB 옆 netmon/ 폴더에 공유기 인터넷 송수신량의 가짜 기록(netmon.db, current.json)도 만든다.
32비트 카운터가 도는 것과 공유기 재부팅(0으로 돌아감)을 넣어 실제 모니터 계산을 거친다.
DB 옆 plants/ 폴더에 식물 탭 예시(plants.db, 예시 식물 2개)도 만든다.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stcollector.db import Database  # noqa: E402
from stcollector.netmon import COUNTER_MOD, NetMonitor, NetStore, Reading  # noqa: E402
from stcollector.netmon import write_runtime as write_net_runtime  # noqa: E402
from stcollector.plants import PlantStore, plants_db_path, validate  # noqa: E402
from stcollector.settings import NetmonSettings, netmon_db_path, sysmon_db_path  # noqa: E402
from stcollector.sysmon import Sample, SysmonStore, write_runtime  # noqa: E402

MIN = 60_000
HOUR = 60 * MIN
DAY = 24 * HOUR
KST = 9 * HOUR

ROOMS = [
    {"id": "living", "name": "거실", "t": 23.6, "h": 47, "sun": 1150, "lamp": 210},
    {"id": "bed", "name": "안방", "t": 22.2, "h": 52, "sun": 420, "lamp": 90},
    {"id": "small", "name": "작은방", "t": 21.3, "h": 55, "sun": 260, "lamp": 130},
    {"id": "study", "name": "서재", "t": 22.8, "h": 44, "sun": 640, "lamp": 320},
    {"id": "veranda", "name": "베란다", "t": 16.5, "h": 63, "sun": 2600, "lamp": 40},
]
# 방 이동 사례: 이 두 방(ROOMS 번호)의 온습도·조도 센서를 MOVE_DAYS 일 전 14:30 에 맞바꿨다.
# 센서 i 는 지금 ROOMS[i] 에 있고, 옮기기 전에는 짝 방에 있었다.
SWAP = (2, 4)
MOVE_DAYS = 20
PLUGS = [  # (이름, 방, 전력 W(0=측정 안 됨), 켜지는 시각, 꺼지는 시각, 사용 확률)
    ("거실 보조등", "living", 9, 18, 23, 0.9),
    ("안방 보조등", "bed", 7, 21, 24, 0.8),
    ("공기청정기", "living", 28, 8, 22, 0.8),
    ("가습기", "bed", 35, 22, 7, 0.4),
    ("TV", "living", 95, 19, 23, 0.7),
    ("전기요", "bed", 0, 22, 6, 0.4),
    ("서재 스탠드", "study", 0, 20, 23, 0.6),
    ("정수기", "small", 45, 0, 24, 1.0),
    ("제습기", "small", 0, 12, 18, 0.2),
    ("충전 스테이션", "study", 0, 21, 8, 0.7),
]
# 공기질 측정기 (PV28-CW 형태): (방, 온도 보정값 °C). CO·공기질 지수·등급은 보내지 않는다 (화면에서 숨김 확인용)
AIR = [("living", 1), ("bed", -1)]
AIR_CAPS = {"carbonDioxideMeasurement", "fineDustSensor", "dustSensor", "veryFineDustSensor",
            "formaldehydeMeasurement", "tvocMeasurement", "temperatureMeasurement", "relativeHumidityMeasurement",
            "battery"}


def outages(now_ms: int) -> list[tuple[int, int]]:
    # 24시간 보기에서 짧은 공백(4시간, 점선으로 이어짐)과 긴 공백(10시간, 끊김)이 함께 보이게 한다
    return [(now_ms - 120 * DAY, now_ms - 117 * DAY), (now_ms - 5 * DAY - 6 * HOUR, now_ms - 5 * DAY),
            (now_ms - 24 * HOUR, now_ms - 20 * HOUR), (now_ms - 16 * HOUR, now_ms - 6 * HOUR)]


def move_ms(now_ms: int) -> int:
    today = (now_ms + KST) // DAY * DAY - KST
    return today - MOVE_DAYS * DAY + 14 * HOUR + 30 * MIN


def room_at(i: int, t: int, move: int) -> int:
    """센서 i 가 t 에 있던 방 (ROOMS 번호)."""
    if i in SWAP and t < move:
        return SWAP[1 - SWAP.index(i)]
    return i


def write_room_history(db: Database, move: int) -> None:
    """맞바꾼 센서의 방 이력. 기기 목록 갱신이 처음 본 방(지금 방)으로 넣은 행을 사람이 고친 것처럼."""
    rows = []
    for i in SWAP:
        before = ROOMS[room_at(i, move - 1, move)]
        for kind in ("clim", "luxx"):
            dev = device_id(kind, i)
            rows += [(dev, 0, before["id"], before["name"], "initial"),
                     (dev, move, ROOMS[i]["id"], ROOMS[i]["name"], "manual")]
    with db.conn:
        db.conn.executemany("DELETE FROM device_rooms WHERE device_id=?", [(r[0],) for r in rows])
        db.conn.executemany("INSERT OR REPLACE INTO device_rooms(device_id, from_ms, room_id, room_name, source) "
                            "VALUES(?,?,?,?,?)", rows)


def device_id(kind: str, i: int) -> str:
    return f"{kind}-0000-4000-8000-{i:012d}"


def outdoor(ms: int) -> float:
    day = (ms + KST) // DAY
    return 13 + 13 * math.sin(2 * math.pi * (day % 365 - 105) / 365)


def hour_of_day(ms: int) -> float:
    return ((ms + KST) % DAY) / HOUR


def weekday(ms: int) -> int:
    return (((ms + KST) // DAY) + 3) % 7


def occupied_probability(room: str, hod: float, wd: int) -> float:
    if room == "living":
        if wd >= 5:
            return 0.75 if 10 <= hod < 23 else 0.04
        return 0.85 if 18.5 <= hod < 23 else 0.5 if 7 <= hod < 8.5 else 0.04
    return 0.7 if wd < 5 and hod >= 20 else 0.55 if wd >= 5 and 13 <= hod < 18 else 0.06


class Reporter:
    """값이 임계값 이상 변하거나 최대 간격이 지나면 보고한다."""

    def __init__(self, threshold, max_interval_ms, relative=False):
        self.threshold, self.max_interval_ms, self.relative = threshold, max_interval_ms, relative
        self.last_value = None
        self.last_ts = 0

    def should_report(self, ts, value) -> bool:
        if self.last_value is None or ts - self.last_ts >= self.max_interval_ms:
            return True
        delta = abs(value - self.last_value)
        limit = self.threshold * max(self.last_value, 1) if self.relative else self.threshold
        return delta >= limit

    def mark(self, ts, value):
        self.last_ts, self.last_value = ts, value


def devices():
    out = []
    for i, r in enumerate(ROOMS):
        out.append({"device_id": device_id("clim", i), "label": f"{r['name']} 온습도", "name": "온습도 센서",
                    "room_id": r["id"], "room_name": r["name"], "location_id": "fake",
                    "capabilities": {"temperatureMeasurement", "relativeHumidityMeasurement", "battery"}})
        out.append({"device_id": device_id("luxx", i), "label": f"{r['name']} 조도", "name": "조도 센서",
                    "room_id": r["id"], "room_name": r["name"], "location_id": "fake",
                    "capabilities": {"illuminanceMeasurement", "battery"}})
    for i, room in enumerate(("living", "study")):
        name = next(r["name"] for r in ROOMS if r["id"] == room)
        out.append({"device_id": device_id("occp", i), "label": f"{name} 재실", "name": "재실 센서",
                    "room_id": room, "room_name": name, "location_id": "fake",
                    "capabilities": {"motionSensor", "battery"}})
    for i, (label, room, watt, *_rest) in enumerate(PLUGS):
        name = next(r["name"] for r in ROOMS if r["id"] == room)
        caps = {"switch"} | ({"powerMeter", "energyMeter"} if watt else set())
        out.append({"device_id": device_id("plug", i), "label": label, "name": "스마트플러그",
                    "room_id": room, "room_name": name, "location_id": "fake", "capabilities": caps})
    for i, (room, _offset) in enumerate(AIR):
        name = next(r["name"] for r in ROOMS if r["id"] == room)
        caps = set(AIR_CAPS)
        out.append({"device_id": device_id("airq", i), "label": f"{name} 공기질", "name": "공기질 측정기",
                    "room_id": room, "room_name": name, "location_id": "fake", "capabilities": caps})
    return out


def row(dev, cap, attr, ts, num=None, text=None, unit=None):
    return (dev, "main", cap, attr, ts, num, text, unit, "history", None)


def generate(db: Database, days: int, seed: int, now_ms: int) -> int:
    rng = random.Random(seed)
    step = 5 * MIN
    start = (now_ms - days * DAY) // (6 * HOUR) * (6 * HOUR)  # 보고 주기 계산이 맞도록 정렬
    gaps = outages(now_ms)
    in_outage = lambda t: any(a <= t < b for a, b in gaps)  # noqa: E731

    db.upsert_devices(devices())
    move = move_ms(now_ms)
    write_room_history(db, move)
    climate = [(Reporter(0.2, 45 * MIN), Reporter(1.5, 45 * MIN)) for _ in ROOMS]
    light = [Reporter(0.2, 30 * MIN, relative=True) for _ in ROOMS]
    occ = [{"state": False, "next": start} for _ in range(2)]
    plug_state = [False] * len(PLUGS)
    energy = [rng.uniform(5, 40) for _ in PLUGS]
    power_rep = [Reporter(3, 30 * MIN) for _ in PLUGS]
    cloud = 1.0
    drift = [0.0, 0.0]
    buf = []
    total = 0
    t = start
    today = None
    lamp_on = [False] * len(ROOMS)

    while t < now_ms:
        day = (t + KST) // DAY
        if day != today:
            today = day
            cloud = 0.25 + 0.75 * rng.random()
        hod, wd = hour_of_day(t), weekday(t)
        drift[0] = max(-1, min(1, drift[0] + rng.gauss(0, 0.04)))
        drift[1] = max(-5, min(5, drift[1] + rng.gauss(0, 0.25)))
        out = outdoor(t)
        down = in_outage(t)

        for i in range(len(ROOMS)):
            room_no = room_at(i, t, move)  # 센서가 그때 있던 방의 환경
            r = ROOMS[room_no]
            jitter = rng.randint(0, 120_000)
            temp = round(r["t"] + 0.07 * (out - 13) + 0.8 * math.sin(2 * math.pi * (hod - 10) / 24) + drift[0], 1)
            hum = round(max(22, min(88, r["h"] + 0.75 * (out - 13) - 2.2 * math.sin(2 * math.pi * (hod - 10) / 24)
                                    + drift[1])), 0)
            tr, hr = climate[i]
            if not down:
                if tr.should_report(t, temp):
                    buf.append(row(device_id("clim", i), "temperatureMeasurement", "temperature", t + jitter, temp, unit="C"))
                    tr.mark(t, temp)
                if hr.should_report(t, hum):
                    buf.append(row(device_id("clim", i), "relativeHumidityMeasurement", "humidity", t + jitter + 7, hum, unit="%"))
                    hr.mark(t, hum)
            daylight = math.sin(math.pi * (hod - 6.8) / 11.4) ** 1.6 if 6.8 < hod < 18.2 else 0
            sun = r["sun"] * daylight * cloud * (1 + 0.15 * rng.gauss(0, 1))
            if rng.random() < 0.03:
                evening = hod >= 17.5 or hod < 1
                lamp_on[room_no] = evening and rng.random() < 0.8
            if hod >= 1 and hod < 17:
                lamp_on[room_no] = False
            lamp = r["lamp"] * (0.9 + 0.1 * rng.random()) if lamp_on[room_no] else 0
            lux = max(0.0, round(sun + lamp + rng.uniform(0, 0.4), 1))
            if not down and light[i].should_report(t, lux):
                buf.append(row(device_id("luxx", i), "illuminanceMeasurement", "illuminance", t + jitter + 13, lux, unit="lux"))
                light[i].mark(t, lux)

        for i, room in enumerate(("living", "study")):
            o = occ[i]
            if t >= o["next"]:
                want = rng.random() < occupied_probability(room, hod, wd)
                if want != o["state"]:
                    o["state"] = want
                    if not down:
                        buf.append(row(device_id("occp", i), "motionSensor", "motion", t + rng.randint(0, 60_000),
                                       text="active" if want else "inactive"))
                o["next"] = t + rng.randint(10, 40) * MIN

        for i, (label, _room, watt, on_h, off_h, prob) in enumerate(PLUGS):
            active = (on_h <= hod < off_h) if on_h < off_h else (hod >= on_h or hod < off_h)
            desired = active and (((day * 7919 + i * 104729) % 1000) / 1000 < prob)
            if desired != plug_state[i]:
                plug_state[i] = desired
                if not down:
                    buf.append(row(device_id("plug", i), "switch", "switch", t + 31, text="on" if desired else "off"))
            if watt:
                draw = watt * (0.9 + 0.2 * rng.random()) if plug_state[i] else 0.3
                energy[i] += draw * step / HOUR / 1000
                if not down and power_rep[i].should_report(t, draw):
                    buf.append(row(device_id("plug", i), "powerMeter", "power", t + 37, round(draw, 1), unit="W"))
                    power_rep[i].mark(t, draw)
                if not down and t % (30 * MIN) == 0:
                    buf.append(row(device_id("plug", i), "energyMeter", "energy", t + 41, round(energy[i], 3), unit="kWh"))

        if t % (6 * HOUR) == 0:
            for kind, n, base in (("clim", len(ROOMS), 92), ("luxx", len(ROOMS), 80), ("occp", 2, 70)):
                for i in range(n):
                    level = base - i * 12 - (t - start) / DAY * 0.08
                    if kind == "clim" and i == 3:
                        level = 18
                    buf.append(row(device_id(kind, i), "battery", "battery", t + 3, max(1, round(level)), unit="%"))

        if len(buf) >= 20_000:
            total += db.insert_readings(buf)
            buf.clear()
        t += step

    total += db.insert_readings(buf)
    db.set_meta("mode", "history")
    db.set_meta("auth_state", "ok")
    db.set_meta("last_ok_ms", now_ms - 2 * MIN)
    return total


def generate_sysmon(db_path: Path, seed: int, now_ms: int, days: int = 14, minute_days: int = 14) -> int:
    """RPi 상태의 가짜 기록. 프로세스 이름은 일반적인 값만 쓴다.

    days 동안의 1분 요약을 만들어 1시간 요약(hours)으로 묶은 뒤, 실제 모니터처럼
    minute_days 보다 오래된 1분 요약은 지운다. 코어는 화면 확인용으로 4개를 둔다.
    """
    rng = random.Random(seed + 1)
    path = sysmon_db_path(db_path)
    store = SysmonStore(path)
    minute_now = now_ms - now_ms % MIN
    start = minute_now - days * DAY
    # (시작까지 남은 분, 지속 분): 전압 부족 구간
    undervolt = [(95, 3), (410, 1), (760, 2), (2600, 4), (9000, 2)]
    uv_minutes = {minute_now - (ago - i) * MIN for ago, length in undervolt for i in range(length)}
    rows, total = [], 0
    for ts in range(start, minute_now, MIN):
        hod = hour_of_day(ts)
        collect = ts % (5 * MIN) < MIN
        rollup = int((ts / MIN) % 60) == 2
        temp = 47 + 4 * math.sin(2 * math.pi * (hod - 15) / 24) + (5 if collect else 0) + (8 if rollup else 0) + rng.gauss(0, 0.5)
        load = max(0.02, 0.15 + (0.7 if collect else 0) + (1.1 if rollup else 0) + rng.gauss(0, 0.05))
        uv = 25 if ts in uv_minutes else 0
        cpu = min(100.0, max(1.0, 6 + (55 if collect else 0) + (70 if rollup else 0) + rng.gauss(0, 2)))
        cores = {str(c): round(min(100.0, max(0.0, cpu * (1.6 if c == 0 else 0.8 - c * 0.15) + rng.gauss(0, 2))), 1) for c in range(4)}
        rows.append({
            "ts_ms": ts, "temp_avg": round(temp, 1), "temp_min": round(temp - 0.6, 1), "temp_max": round(temp + 1.1, 1),
            "freq_avg": 900.0 if collect or rollup else 700.0 + rng.randint(0, 50), "load_avg": round(load, 2),
            "mem_avail_mb": 620 - (130 if collect else 0), "disk_free_gb": 24.8,
            "undervolt_s": uv, "overheat_s": 0, "throttle_s": 0, "samples": 12,
            "cpu_avg": round(cpu, 1), "cpu_cores": json.dumps(cores, separators=(",", ":")),
        })
        if len(rows) >= 20_000:
            store.add_minutes(rows)
            total += len(rows)
            rows = []
    store.add_minutes(rows)
    total += len(rows)
    store.rollup_hours(minute_now)
    store.apply_retention(now_ms, minute_days, 365)
    procs = [
        {"name": "smartthings", "cpu_s": 31.4, "pct": 52.3},
        {"name": "python3 (수집)", "cpu_s": 4.2, "pct": 7.0},
        {"name": "python3 (모니터)", "cpu_s": 0.6, "pct": 1.0},
        {"name": "sshd", "cpu_s": 0.2, "pct": 0.3},
    ]
    rollup_procs = [{"name": "python3 (집계)", "cpu_s": 22.5, "pct": 37.5}, *procs[1:]]
    for i, (ago, length) in enumerate(undervolt):
        at = minute_now - ago * MIN + 7000
        sample = Sample(ts_ms=at, temp_c=54.0 + i, freq_mhz=900.0, load1=1.2 + i / 10)
        store.end_event(store.start_event("undervoltage", at, sample, rollup_procs if i == 1 else procs), at + (length * 25 + 3) * 1000, length * 25)
    hot = minute_now - 300 * MIN
    store.end_event(store.start_event("overheat", hot, Sample(ts_ms=hot, temp_c=80.4, freq_mhz=900.0, load1=2.4), rollup_procs), hot + 45_000, 45)
    cut = minute_now - 1700 * MIN
    store.start_event("undervoltage", cut, Sample(ts_ms=cut, temp_c=58.1, freq_mhz=900.0, load1=1.9), procs)
    store.close_open_events()
    boot = minute_now - 1695 * MIN
    store.end_event(store.start_event("boot", boot, None, []), boot, 0)
    store.close()
    write_runtime(path.parent / "current.json", {
        "ts_ms": now_ms, "temp_c": 51.2, "freq_mhz": 900.0, "load1": 0.42, "mem_total_mb": 905, "mem_avail_mb": 588,
        "uptime_s": 1695 * 60, "undervoltage": False, "freq_capped": None, "throttled": None, "soft_temp": None,
        "active": [], "top": procs[:3], "disk_free_gb": 24.8, "disk_total_gb": 29.0,
        "capabilities": {"undervoltage": True, "throttle_bits": False}, "pending": [],
    })
    return total


def generate_air(db: Database, days: int, seed: int, now_ms: int) -> int:
    """공기질 측정기 2기 (PV28-CW 형태). 기존 측정값과 난수를 나누지 않아 다른 기기의 가짜 값은 그대로다.

    드라이버처럼 30초마다 읽어 바뀐 값만 보내고(허용 오차 없음), 공백 뒤 다시 시작하면 모든 값을 한 번 보낸다.
    PM2.5 의 중복(dustSensor.fineDustLevel)은 수집 필터가 버린 뒤의 모습으로 저장한다.
    """
    rng = random.Random(seed + 2)
    step = 5 * MIN  # 30초 폴링을 5분 간격으로 줄여 만든다 (CO2 는 거의 매번 바뀐다)
    start = (now_ms - days * DAY) // (6 * HOUR) * (6 * HOUR)
    gaps = outages(now_ms)
    rows, total = [], 0
    for i, (room, temp_offset) in enumerate(AIR):
        dev = device_id("airq", i)
        last: dict[str, object] = {}
        outdoor_pm, co2, spike, battery = 10.0, 450.0, 0.0, 100
        t = start
        while t < now_ms:
            hod = hour_of_day(t)
            outdoor_pm = max(2.0, min(60.0, outdoor_pm + rng.gauss(0, 0.35)))
            if room == "living" and 18 <= hod < 20 and rng.random() < 0.03:
                spike = rng.uniform(15, 45)  # 요리
            spike *= 0.9
            pm25 = max(1.0, 0.45 * outdoor_pm + spike + rng.gauss(0, 0.8))
            asleep = hod >= 23 or hod < 7
            target = (1250 if asleep else 520) if room == "bed" else (950 if 18.5 <= hod < 23 else 480)
            co2 = max(400.0, co2 + (target - co2) * 0.12 + rng.gauss(0, 8))
            tvoc = max(20.0, 250 + 6 * spike + (150 if room == "bed" and asleep else 0) + rng.gauss(0, 25))
            hcho = max(0.0, 0.018 + 0.006 * math.sin(2 * math.pi * (hod - 15) / 24) + rng.gauss(0, 0.002))
            temp = 22 + 2 * math.sin(2 * math.pi * (hod - 9) / 24) + rng.gauss(0, 0.3) + temp_offset
            if rng.random() < 0.0005:
                battery = max(5, battery - 1)
            values = {  # (capability, 속성, 값, 단위) — PV28-CW 드라이버가 보내는 단위 그대로
                "co2": ("carbonDioxideMeasurement", "carbonDioxide", round(co2), "ppm"),
                "pm25": ("fineDustSensor", "fineDustLevel", round(pm25), "μg/m^3"),
                "pm1": ("veryFineDustSensor", "veryFineDustLevel", round(pm25 * 0.68), "μg/m^3"),
                "pm10": ("dustSensor", "dustLevel", round(pm25 * 1.45 + rng.uniform(0, 3)), "μg/m^3"),
                "hcho": ("formaldehydeMeasurement", "formaldehydeLevel", round(hcho, 3), "mg/m^3"),
                "tvoc": ("tvocMeasurement", "tvocLevel", round(tvoc), "ug/m3"),
                "temp": ("temperatureMeasurement", "temperature", round(temp), "C"),
                "hum": ("relativeHumidityMeasurement", "humidity", round(48 + 6 * math.sin(2 * math.pi * hod / 24)
                                                                          + rng.gauss(0, 1)), "%"),
                "bat": ("battery", "battery", battery, "%"),
            }
            if any(a <= t < b for a, b in gaps):
                last.clear()  # 꺼짐. 다시 켜지면 드라이버가 모든 값을 다시 보낸다
            else:
                jitter = rng.randint(0, 25_000)
                for n, (key, (cap, attr, value, unit)) in enumerate(values.items()):
                    if last.get(key) != value:
                        rows.append(row(dev, cap, attr, t + jitter + n, value, unit=unit))
                        last[key] = value
            if len(rows) >= 20_000:
                total += db.insert_readings(rows)
                rows = []
            t += step
    total += db.insert_readings(rows)
    return total


def generate_netmon(db_path: Path, days: int, seed: int, now_ms: int) -> int:
    """공유기 누적 바이트를 1분마다 읽은 것처럼 만들어 실제 NetMonitor 로 1분 기록·1시간 요약을 만든다."""
    rng = random.Random(seed + 3)
    path = netmon_db_path(db_path)
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    store = NetStore(path)
    settings = NetmonSettings(flush_s=10**9)
    monitor = NetMonitor(store, settings)
    link = {"down_bps": 100_000_000, "up_bps": 100_000_000, "status": "Up"}
    gaps = outages(now_ms)
    reboots = {now_ms - d * DAY - 3 * HOUR for d in (9, 40, 75, 200)}  # 공유기 재부팅 (카운터가 0으로)
    rx = tx = 0
    rx_mbps = 0.3
    t = now_ms - days * DAY
    t -= t % MIN
    cut = now_ms - 6 * MIN  # 이 뒤는 저장 전 기록으로 현재값 파일에 남긴다
    flushed = False
    while t < now_ms:
        hod = hour_of_day(t)
        evening = 19 <= hod < 24
        base = 9.0 if evening else 2.0 if 7 <= hod < 19 else 0.3
        rx_mbps = max(0.05, rx_mbps + (base - rx_mbps) * 0.2 + rng.gauss(0, base * 0.15))
        burst = rng.uniform(40, 92) if rng.random() < 0.004 else 0.0  # 내려받기
        down = rx_mbps + burst
        up = 0.08 * down + (rng.uniform(1.5, 4) if 10 <= hod < 18 and rng.random() < 0.05 else 0.05)
        rx = (rx + int(down * 1e6 / 8 * 60)) % COUNTER_MOD
        tx = (tx + int(up * 1e6 / 8 * 60)) % COUNTER_MOD
        if any(r <= t < r + MIN for r in reboots):
            rx, tx = rng.randint(0, 5_000_000), rng.randint(0, 1_000_000)
        if t >= cut and not flushed:
            monitor.flush(t)
            flushed = True
        ts = t + rng.randint(0, 1500)
        if any(a <= t < b for a, b in gaps):
            monitor.step(ts, None, link, "공유기 연결 실패: timed out")
        else:
            monitor.step(ts, Reading(ts, rx, tx), link)
        t += MIN
    total = store.conn.execute("SELECT COUNT(*) FROM minutes").fetchone()[0] + len(monitor.pending)
    store.apply_retention(now_ms, settings.minute_retention_days)
    write_net_runtime(path.parent / "current.json", monitor.snapshot(now_ms, link))
    store.close()
    return total


def generate_plants(db_path: Path) -> int:
    """식물 탭 예시. 실제 식물·조명 값이 아니라 화면 확인용이다."""
    path = plants_db_path(db_path)
    if path.exists():
        path.unlink()
    store = PlantStore(path)
    lux = {device_id("luxx", i) for i in range(4)}
    examples = [
        {"name": "예시 관엽식물", "preset": "foliage", "stage": "all", "target_low": 4.0, "target_high": 10.0,
         "device_id": device_id("luxx", 0), "light": "led_white", "watts": 18, "lamp_count": 2},
        {"name": "예시 허브", "preset": "herb", "stage": "all", "target_low": 12.0, "target_high": 25.0,
         "device_id": device_id("luxx", 1), "light": "led_full", "watts": None, "lamp_count": None},
    ]
    for item in examples:
        store.save(validate(item, lux))
    return len(examples)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", required=True)
    p.add_argument("--days", type=int, default=400)
    p.add_argument("--seed", type=int, default=7)
    args = p.parse_args()
    path = Path(args.db)
    if str(path).startswith("/var/lib/stcollector"):
        print("실제 수집 DB에는 가짜 데이터를 넣지 않습니다.", file=sys.stderr)
        return 2
    db = Database(path)
    begin = time.time()
    now_ms = int(time.time() * 1000)
    n = generate(db, args.days, args.seed, now_ms)
    n += generate_air(db, args.days, args.seed, now_ms)
    db.close()
    generate_sysmon(path, args.seed, now_ms, days=args.days)
    generate_netmon(path, args.days, args.seed, now_ms)
    generate_plants(path)
    print(f"측정값 {n:,}건 생성, {time.time() - begin:.1f}초, 파일 {path.stat().st_size / 1e6:.1f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
