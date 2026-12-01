"""식물 탭: 조도(lux)로 하루 광량(DLI)을 계산하고, 식물 설정을 저장한다.

- 조도 → PPFD(µmol·m⁻²·s⁻¹): 식물마다 고른 "주 조명 종류"의 계수 하나를 하루 전체에 곱한다.
  다른 빛이 섞이면 그만큼 오차가 생긴다 (docs/PLANTS.md).
- DLI(mol·m⁻²·d⁻¹) = 하루(KST) 동안 PPFD 를 적분한 값. 시간 집계(rollup_hour)의 시간 가중
  평균을 그 시간 전체에 적용하고, 값이 없던 시간은 결측으로 둔다.
- 식물 설정은 수집 DB 와 다른 파일(plants/plants.db)에 둔다. 웹 서비스가 쓰는 곳은 이 파일뿐이다.

계수와 목표 범위의 근거는 docs/PLANTS.md 에 있다.
"""

from __future__ import annotations

import math
import os
import re
import sqlite3
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

HOUR_MS = 3_600_000
DAY_MS = 86_400_000
KST_OFFSET_MS = 9 * HOUR_MS

# ---- 주 조명 종류와 환산 계수 (µmol·m⁻²·s⁻¹ per lux) ------------------------------------
# key -> (화면 이름, 계수, 추정 여부). 근거는 docs/PLANTS.md
LIGHT_SOURCES: dict[str, tuple[str, float, bool]] = {
    "led_white": ("백색·주광색 LED (4000~6500K)", 0.0145, False),  # AGi32 표 4000K 14.3, 5000K 14.6 /klx
    "led_warm": ("전구색 LED (2700~3000K)", 0.0171, False),        # AGi32 표 3000K 17.1/klx
    "led_full": ("풀스펙트럼 LED (백색 계열 식물등)", 0.0160, True),  # 제품마다 다름. 백색 LED 값 사이로 추정
    "grow_rb": ("식물등 (적색·청색)", 0.089, True),               # Waveform Lighting 450+650nm 계산 (lux = 11.27 × PPFD)
    "sun": ("햇빛 (창가)", 0.0185, False),                        # Apogee 표 (PPFD 1 = 54 lux)
    "fluorescent": ("형광등 (주광색)", 0.0135, False),              # Apogee 표 cool white fluorescent
}
DEFAULT_LIGHT = "led_white"
# 이전 키 (저장된 값이 있으면 읽을 때만 바꿔 본다)
_LEGACY_LIGHT = {"led_daylight": "led_white", "led_neutral": "led_white"}

# ---- 식물 프리셋 (목표 DLI, mol·m⁻²·d⁻¹) ----------------------------------------------
# 단계마다 (key, 화면 이름, 하한, 상한, 추정 여부). 단계가 하나면 key "all".
# 하한 아래는 "부족", 상한 위는 "과다". 근거와 추정 표시는 docs/PLANTS.md.
PRESETS: dict[str, dict] = {
    "tulip": {"label": "튤립", "stages": [
        ("pre", "개화 전 (싹~꽃봉오리)", 6.0, 15.0, True),
        ("bloom", "개화 중", 4.0, 12.0, True),
        ("post", "개화 후 (구근 비대)", 12.0, 25.0, True),
    ]},
    "hyacinth": {"label": "히아신스·수선화", "stages": [("all", "전체", 4.0, 12.0, True)]},
    "foliage": {"label": "관엽식물 (그늘에 강한 종류)", "stages": [("all", "전체", 4.0, 10.0, True)]},
    "phalaenopsis": {"label": "호접란", "stages": [("all", "전체", 4.0, 10.0, True)]},
    "herb": {"label": "라벤더·타임 같은 허브", "stages": [("all", "전체", 12.0, 25.0, True)]},
    "geranium": {"label": "제라늄·페튜니아", "stages": [("all", "전체", 10.0, 25.0, True)]},
    "tomato": {"label": "토마토", "stages": [("all", "전체", 14.0, 30.0, True)]},
    "custom": {"label": "직접 입력", "stages": []},
}

DLI_MAX = 70.0          # 맑은 여름 바깥 햇빛도 약 65 를 넘지 않는다
MAX_PLANTS = 20
NAME_MAX = 40
COMPLETE_COVERAGE = 0.8  # 하루 중 이만큼 데이터가 있어야 평균·판단에 넣는다
AVERAGE_DAYS = 7


def light_key(light: str | None) -> str:
    light = _LEGACY_LIGHT.get(light, light)
    return light if light in LIGHT_SOURCES else DEFAULT_LIGHT


def light_factor(light: str | None) -> float:
    return LIGHT_SOURCES[light_key(light)][1]


def stage_of(preset: str, stage: str | None):
    stages = PRESETS.get(preset, {}).get("stages", [])
    for item in stages:
        if item[0] == stage:
            return item
    return stages[0] if stages else None


def kst_day_start(ms: int) -> int:
    return ms - (ms + KST_OFFSET_MS) % DAY_MS


# ---- DLI ---------------------------------------------------------------------------
# hours: {시작 ms: (평균 lux, 데이터가 있던 ms, 적용할 길이 ms)}
#   끝난 시간은 길이 1시간, 지금 진행 중인 시간은 지금까지의 길이.

def hour_mol(avg_lux: float, span_ms: int, factor: float) -> float:
    """한 시간 조각의 mol. lux·ms × (µmol/s per lux) → mol : /1000 (ms→s) /1e6 (µmol→mol)"""
    return avg_lux * factor * span_ms * 1e-9


@dataclass
class DayDli:
    day: int
    total: float = 0.0
    covered_ms: int = 0
    span_ms: int = 0   # 계산에 쓴 길이 (오늘은 지금까지)

    @property
    def coverage(self) -> float:
        return self.covered_ms / DAY_MS


def daily_dli(hours: dict[int, tuple[float, int, int]], days: list[int], factor: float) -> dict[int, DayDli]:
    out = {d: DayDli(d) for d in days}
    for start, (avg, covered, span) in hours.items():
        item = out.get(kst_day_start(start))
        if item is None or avg is None or covered <= 0:
            continue
        item.total += hour_mol(max(0.0, avg), span, factor)
        item.covered_ms += covered
        item.span_ms += span
    return out


def hour_profile(hours: dict[int, tuple[float, int, int]], since: int, until: int, factor: float) -> dict[int, float]:
    """[since, until) 의 끝난 시간들로 시각(KST 0~23시)별 평균 mol (오늘 예상치 계산용)."""
    sums: dict[int, list[float]] = {}
    for start, (avg, covered, span) in hours.items():
        if not since <= start < until or avg is None or covered < HOUR_MS // 2 or span < HOUR_MS:
            continue
        acc = sums.setdefault(((start + KST_OFFSET_MS) % DAY_MS) // HOUR_MS, [0.0, 0])
        acc[0] += hour_mol(max(0.0, avg), HOUR_MS, factor)
        acc[1] += 1
    return {h: s / n for h, (s, n) in sums.items()}


def forecast(today: DayDli, now_ms: int, profile: dict[int, float]) -> float | None:
    """오늘 지금까지 + 남은 시간의 최근 평균. 남은 시간 중 평균이 없는 시각이 있으면 None."""
    hour_now = now_ms - now_ms % HOUR_MS
    rest = 0.0
    t = hour_now
    end = today.day + DAY_MS
    while t < end:
        h = ((t + KST_OFFSET_MS) % DAY_MS) // HOUR_MS
        if h not in profile:
            return None
        share = (t + HOUR_MS - max(t, now_ms)) / HOUR_MS
        rest += profile[h] * share
        t += HOUR_MS
    return today.total + rest


def verdict(avg: float | None, low: float, high: float) -> str | None:
    if avg is None:
        return None
    if avg < low:
        return "low"
    if avg > high:
        return "high"
    return "ok"


# ---- 저장소 (plants/plants.db) ------------------------------------------------------
_SCHEMA = """
CREATE TABLE IF NOT EXISTS plants (
    id          INTEGER PRIMARY KEY,
    name        TEXT    NOT NULL,
    preset      TEXT    NOT NULL,
    stage       TEXT,
    target_low  REAL    NOT NULL,
    target_high REAL    NOT NULL,
    device_id   TEXT,
    light       TEXT    NOT NULL,
    watts       REAL,
    lamp_count  INTEGER,
    updated_ms  INTEGER NOT NULL
);
"""
_COLUMNS = ("id", "name", "preset", "stage", "target_low", "target_high", "device_id", "light", "watts",
            "lamp_count", "updated_ms")
_DEVICE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class PlantError(ValueError):
    """사용자에게 그대로 보여 줄 수 있는 입력 오류."""


def plants_db_path(db_path: str | os.PathLike) -> Path:
    return Path(db_path).parent / "plants" / "plants.db"


def _number(raw, name: str, lo: float, hi: float, *, integer=False, optional=False):
    if raw is None or raw == "":
        if optional:
            return None
        raise PlantError(f"{name}을(를) 입력해 주세요")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise PlantError(f"{name}은(는) 숫자여야 합니다")
    value = float(raw)
    if not math.isfinite(value) or not lo <= value <= hi:
        raise PlantError(f"{name}은(는) {lo:g}~{hi:g} 사이여야 합니다")
    if integer:
        if value != int(value):
            raise PlantError(f"{name}은(는) 정수여야 합니다")
        return int(value)
    return round(value, 2)


def clean_name(raw) -> str:
    if not isinstance(raw, str):
        raise PlantError("이름을 입력해 주세요")
    # 제어 문자는 공백으로 바꾼 뒤 연속 공백을 하나로 줄인다 (줄바꿈이 단어를 붙이지 않게)
    text = "".join(" " if unicodedata.category(ch)[0] == "C" else ch for ch in unicodedata.normalize("NFC", raw))
    text = " ".join(text.split())
    if not text:
        raise PlantError("이름을 입력해 주세요")
    if len(text) > NAME_MAX:
        raise PlantError(f"이름은 {NAME_MAX}자까지입니다")
    return text


def validate(data, devices: set[str]) -> dict:
    """화면에서 온 값을 검사해 저장할 값으로 바꾼다. devices: 고를 수 있는 조도 센서 ID."""
    if not isinstance(data, dict):
        raise PlantError("요청 형식이 올바르지 않습니다")
    preset = data.get("preset")
    if preset not in PRESETS:
        raise PlantError("식물 종류를 골라 주세요")
    stages = PRESETS[preset]["stages"]
    stage = data.get("stage")
    if stages:
        if stage not in {s[0] for s in stages}:
            raise PlantError("생육 단계를 골라 주세요")
    else:
        stage = None
    low = _number(data.get("target_low"), "목표 하한", 0.1, DLI_MAX)
    high = _number(data.get("target_high"), "목표 상한", 0.1, DLI_MAX)
    if low >= high:
        raise PlantError("목표 하한은 상한보다 작아야 합니다")
    device = data.get("device_id")
    if device in (None, ""):
        device = None
    elif not isinstance(device, str) or not _DEVICE_RE.match(device) or device not in devices:
        raise PlantError("조도 센서를 다시 골라 주세요")
    light = data.get("light")
    if light not in LIGHT_SOURCES:
        raise PlantError("조명 종류를 골라 주세요")
    return {
        "name": clean_name(data.get("name")),
        "preset": preset,
        "stage": stage,
        "target_low": low,
        "target_high": high,
        "device_id": device,
        "light": light,
        "watts": _number(data.get("watts"), "와트", 0, 2000, optional=True),
        "lamp_count": _number(data.get("lamp_count"), "개수", 0, 100, integer=True, optional=True),
    }


class PlantStore:
    """식물 설정 저장소. 쓰기는 이 클래스의 save/delete 로만 한다."""

    def __init__(self, path: str | os.PathLike, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.version = 0  # 쓸 때마다 올린다 (API 캐시 무효화)
        self._lock = threading.Lock()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
        conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5)
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def list(self) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM plants ORDER BY id").fetchall()
        finally:
            conn.close()
        return [dict(zip(_COLUMNS, r)) for r in rows]

    def get(self, plant_id: int) -> dict | None:
        return next((p for p in self.list() if p["id"] == plant_id), None)

    def save(self, values: dict, plant_id: int | None = None) -> dict:
        now = int(self.clock() * 1000)
        cols = [c for c in _COLUMNS if c not in ("id", "updated_ms")]
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    if plant_id is None:
                        count = conn.execute("SELECT COUNT(*) FROM plants").fetchone()[0]
                        if count >= MAX_PLANTS:
                            raise PlantError(f"식물은 {MAX_PLANTS}개까지 등록할 수 있습니다")
                        cur = conn.execute(
                            f"INSERT INTO plants ({', '.join(cols)}, updated_ms) VALUES ({', '.join('?' * len(cols))}, ?)",
                            (*[values[c] for c in cols], now))
                        plant_id = cur.lastrowid
                    else:
                        cur = conn.execute(
                            f"UPDATE plants SET {', '.join(c + '=?' for c in cols)}, updated_ms=? WHERE id=?",
                            (*[values[c] for c in cols], now, plant_id))
                        if cur.rowcount == 0:
                            raise PlantError("없는 식물입니다")
            finally:
                conn.close()
            self.version += 1
        return self.get(plant_id)

    def delete(self, plant_id: int) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    gone = conn.execute("DELETE FROM plants WHERE id=?", (plant_id,)).rowcount > 0
            finally:
                conn.close()
            self.version += 1
        return gone
