"""집계([rollup])와 대시보드([web]) 설정. 수집기 설정(config.py)과 같은 파일에서 읽는다."""

from __future__ import annotations

import ipaddress
import os
import tomllib
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

from .air import AIR_METRICS
from .config import ConfigError

DAY_S = 86_400

# 각 값을 다음 보고가 없을 때 최대 몇 초까지 유지된 것으로 볼지.
# 이 시간을 넘긴 구간은 "데이터 없음"이 되어 coverage 가 낮아진다.
# 재실·스위치는 상태가 바뀔 때만 보고하므로 길게 둔다.
DEFAULT_MAX_HOLD_S: dict[str, int] = {
    "temperature": 7_200,
    "humidity": 7_200,
    "illuminance": 7_200,
    "power": 7_200,
    "energy": 21_600,
    "motion": 7 * DAY_S,
    "presence": 7 * DAY_S,
    "switch": 365 * DAY_S,
    **{attr: 7_200 for attr in AIR_METRICS},  # 공기질 측정값
}
FALLBACK_MAX_HOLD_S = 7_200


@dataclass(frozen=True)
class RollupSettings:
    retention_days: int = 365
    max_hold_s: dict[str, int] | None = None

    def hold_ms(self, attribute: str) -> int:
        table = self.max_hold_s if self.max_hold_s is not None else DEFAULT_MAX_HOLD_S
        return table.get(attribute, DEFAULT_MAX_HOLD_S.get(attribute, FALLBACK_MAX_HOLD_S)) * 1000


@dataclass(frozen=True)
class WebSettings:
    host: str
    port: int
    password_hash: str
    allowed_networks: tuple
    session_days: int
    # SmartThings 허브가 /hub/status 를 읽을 수 있는 주소. 비어 있으면 그 경로를 닫는다.
    hub_status_allow: tuple = ()
    # [dashboard] 공기질 기기의 온습도를 방별 온습도(요약·추세)에 섞을지. 기본은 공기질 탭에서만 본다.
    air_quality_temp_in_rooms: bool = False


@dataclass(frozen=True)
class SysmonSettings:
    interval_s: int = 5
    flush_s: int = 600            # 1분 요약을 몇 초마다 저장할지 (이벤트는 즉시 저장)
    minute_retention_days: int = 14
    event_retention_days: int = 365
    overheat_c: float = 80.0
    runtime_file: str = "/run/stcollector-sysmon/current.json"


@dataclass(frozen=True)
class NetmonSettings:
    """[netmon] 공유기 인터넷 송수신량 (UPnP 읽기 액션만)."""
    enabled: bool = True
    router: str = "192.168.0.1"     # 공유기 IP. 이 주소와만 통신한다
    location: str = ""              # SSDP 로 못 찾을 때 쓸 장치 설명 URL (예: http://192.168.0.1:57078/rootDesc.xml)
    interval_s: int = 60
    flush_s: int = 600              # 1분 기록을 몇 초마다 저장할지
    minute_retention_days: int = 14
    max_mbps: int = 1000            # 공유기가 링크 속도를 알려 주지 않을 때 쓰는 상한 (불가능한 양 거르기)
    runtime_file: str = "/run/stcollector-netmon/current.json"


@dataclass(frozen=True)
class PlantSettings:
    """[plants] 식물 탭. 위도·경도는 일출·일몰 계산에만 쓴다. 없으면 KST 6~18시를 낮으로 본다."""
    latitude: float | None = None
    longitude: float | None = None


def netmon_db_path(db_path: str | os.PathLike) -> Path:
    """인터넷 사용량 DB. 수집 DB, sysmon.db 와 파일을 나눈다."""
    return Path(db_path).parent / "netmon" / "netmon.db"


def sysmon_db_path(db_path: str | os.PathLike) -> Path:
    """시스템 모니터 DB. 수집 DB 와 쓰기 경합이 없도록 파일을 나눈다."""
    return Path(db_path).parent / "sysmon" / "sysmon.db"


def _read(path: str | os.PathLike) -> dict:
    try:
        return tomllib.loads(Path(path).read_text("utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"설정 파일이 없습니다: {path}") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"설정 파일 문법 오류: {e}") from None


def load_rollup_settings(path: str | os.PathLike) -> RollupSettings:
    raw = _read(path).get("rollup", {})
    retention = raw.get("retention_days", 365)
    if not isinstance(retention, int) or isinstance(retention, bool) or retention < 0:
        raise ConfigError(f"rollup.retention_days 는 0 이상의 정수여야 합니다 (현재: {retention!r}, 0은 삭제 안 함)")
    holds = raw.get("max_hold_s", {})
    if not all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in holds.values()):
        raise ConfigError("rollup.max_hold_s 의 값은 1 이상의 정수(초)여야 합니다")
    return RollupSettings(retention_days=retention, max_hold_s={**DEFAULT_MAX_HOLD_S, **holds})


def load_sysmon_settings(path: str | os.PathLike) -> SysmonSettings:
    raw = _read(path).get("sysmon", {})

    def positive(key: str, default: int, minimum: int) -> int:
        value = raw.get(key, default)
        if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
            raise ConfigError(f"sysmon.{key} 는 {minimum} 이상의 정수여야 합니다 (현재: {value!r})")
        return value

    overheat = raw.get("overheat_c", 80.0)
    if isinstance(overheat, bool) or not isinstance(overheat, (int, float)) or not 40 <= overheat <= 100:
        raise ConfigError(f"sysmon.overheat_c 는 40~100 이어야 합니다 (현재: {overheat!r})")
    return SysmonSettings(
        interval_s=positive("interval_s", 5, 1),
        flush_s=positive("flush_s", 600, 60),
        minute_retention_days=positive("minute_retention_days", 14, 1),
        event_retention_days=positive("event_retention_days", 365, 1),
        overheat_c=float(overheat),
        runtime_file=str(raw.get("runtime_file", SysmonSettings.runtime_file)),
    )


def load_web_settings(path: str | os.PathLike) -> WebSettings:
    data = _read(path)
    raw = data.get("web", {})
    port = raw.get("port", 8080)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ConfigError(f"web.port 는 1~65535 정수여야 합니다 (현재: {port!r})")
    days = raw.get("session_days", 30)
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 365:
        raise ConfigError(f"web.session_days 는 1~365 정수여야 합니다 (현재: {days!r})")
    try:
        nets = tuple(ipaddress.ip_network(n) for n in raw.get("allowed_networks", ["192.168.0.0/24"]))
    except (TypeError, ValueError) as e:
        raise ConfigError(f"web.allowed_networks 형식 오류: {e}") from None
    hub = raw.get("hub_status_allow", [])
    if not isinstance(hub, list):
        raise ConfigError("web.hub_status_allow 는 IP 주소 목록이어야 합니다 (예: [\"192.168.0.20\"])")
    try:
        hub_addrs = tuple(ipaddress.ip_address(a) for a in hub)
    except (TypeError, ValueError) as e:
        raise ConfigError(f"web.hub_status_allow 형식 오류 (대역이 아니라 주소 하나씩 적습니다): {e}") from None
    air_temp = data.get("dashboard", {}).get("air_quality_temp_in_rooms", False)
    if not isinstance(air_temp, bool):
        raise ConfigError("dashboard.air_quality_temp_in_rooms 는 true 또는 false 여야 합니다")
    return WebSettings(
        host=str(raw.get("host", "0.0.0.0")),
        port=port,
        password_hash=str(raw.get("password_hash", "")),
        allowed_networks=nets,
        session_days=days,
        hub_status_allow=hub_addrs,
        air_quality_temp_in_rooms=air_temp,
    )


def load_netmon_settings(path: str | os.PathLike) -> NetmonSettings:
    raw = _read(path).get("netmon", {})
    d = NetmonSettings()

    def integer(key: str, minimum: int) -> int:
        value = raw.get(key, getattr(d, key))
        if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
            raise ConfigError(f"netmon.{key} 는 {minimum} 이상의 정수여야 합니다 (현재: {value!r})")
        return value

    enabled = raw.get("enabled", d.enabled)
    if not isinstance(enabled, bool):
        raise ConfigError("netmon.enabled 는 true 또는 false 여야 합니다")
    router = raw.get("router", d.router)
    try:
        addr = ipaddress.ip_address(router)
    except (TypeError, ValueError):
        raise ConfigError(f"netmon.router 는 공유기 IP 주소여야 합니다 (현재: {router!r})") from None
    if not addr.is_private or addr.version != 4:
        raise ConfigError("netmon.router 는 집 안 네트워크의 IPv4 주소여야 합니다")
    location = raw.get("location", d.location)
    if not isinstance(location, str):
        raise ConfigError("netmon.location 은 문자열이어야 합니다")
    if location:
        parts = urllib.parse.urlsplit(location)
        if parts.scheme != "http" or parts.hostname != str(addr):
            raise ConfigError("netmon.location 은 공유기 주소의 http URL 이어야 합니다")
    return NetmonSettings(
        enabled=enabled, router=str(addr), location=location,
        interval_s=integer("interval_s", 30), flush_s=integer("flush_s", 60),
        minute_retention_days=integer("minute_retention_days", 2), max_mbps=integer("max_mbps", 1),
        runtime_file=str(raw.get("runtime_file", d.runtime_file)),
    )


def load_plant_settings(path: str | os.PathLike) -> PlantSettings:
    raw = _read(path).get("plants", {})
    lat, lon = raw.get("latitude"), raw.get("longitude")
    if lat is None and lon is None:
        return PlantSettings()
    for name, value, limit in (("latitude", lat, 90), ("longitude", lon, 180)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not -limit <= value <= limit:
            raise ConfigError(f"plants.{name} 는 -{limit}~{limit} 사이의 숫자여야 합니다 (위도·경도는 둘 다 적거나 둘 다 비웁니다)")
    return PlantSettings(latitude=float(lat), longitude=float(lon))
