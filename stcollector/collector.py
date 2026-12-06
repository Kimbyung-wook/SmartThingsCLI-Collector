"""수집 루프: 기기 목록 갱신, 이벤트 이력(우선) 또는 상태 조회(대안) 수집."""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from .air import keep_reading
from .auth import ReauthRequired
from .cli_client import SmartThingsCliClient
from .client import SmartThingsClient
from .config import Config, ConfigError
from .control import KINDS as CONTROL_KINDS, POLL_S as CONTROL_POLL_S, ControlFiles
from .db import Database, Reading
from .transport import HttpError, TransportError

log = logging.getLogger(__name__)

DAY_MS = 86_400_000
# 이력이 늦게 도착하는 경우를 대비해 매번 10분 겹쳐서 조회한다 (중복은 DB가 걸러낸다).
HISTORY_OVERLAP_MS = 10 * 60 * 1000
# 오류 뒤 재시도 간격은 30초에서 두 배씩 늘리되 수집 주기(history_interval_s)를 넘기지 않는다.
# 서버가 회복되면 다음 수집 주기 안에 다시 이어 받기 위해서다.
MIN_RETRY_S = 30.0
# 이력 조회가 이만큼 연속으로 실패하면 기다리는 동안 현재값만 상태 조회로 임시 수집한다.
# 한 번은 일시적인 500 으로 보고 넘긴다 (실측: 한 번 실패 후 1분 안에 성공한 경우가 있었다).
HISTORY_FALLBACK_AFTER = 2
# 이력 커서가 이 시간 동안 그대로이고 새 측정값도 없으면 정체로 보고 경고한다.
# 조용한 밤에도 스마트플러그가 수 분마다 보고하므로 1시간 무소식은 이상 신호다.
HISTORY_STALL_WARN_MS = 60 * 60 * 1000
# 위치 이력에 이벤트가 남지 않는 capability. 이력 방식에서도 상태 조회로 따로 읽는다.
# RPi 실측(2026-12-02): battery 는 값이 바뀌어도 위치 이력에 한 건도 없었다.
STATUS_SWEEP_CAPABILITIES = ("battery",)
# 상태 일괄 조회가 실패하면 이 간격(또는 그 주기 중 짧은 쪽) 뒤에 다시 시도한다.
STATUS_SWEEP_RETRY_S = 3600


# ---- 값 변환 ---------------------------------------------------------------
def split_value(value: object) -> tuple[float | None, str | None] | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return (None, "true" if value else "false")
    if isinstance(value, (int, float)):
        return (float(value), None)
    if isinstance(value, str):
        return (None, value)
    return (None, json.dumps(value, ensure_ascii=False, sort_keys=True))


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def iso_to_ms(text: str) -> int:
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt - _EPOCH) // timedelta(milliseconds=1)  # 정수 연산: 부동소수점 오차 없음


def is_tracked(attributes: dict[str, list[str]], capability: str, attribute: str) -> bool:
    return attribute in attributes.get(capability, ())


def history_item_to_row(item: dict, attributes: dict[str, list[str]]) -> Reading | None:
    cap, attr = item.get("capability"), item.get("attribute")
    if not is_tracked(attributes, cap, attr):
        return None
    split = split_value(item.get("value"))
    if split is None:
        return None
    return (
        item["deviceId"],
        item.get("component") or "main",
        cap,
        attr,
        int(item["epoch"]),
        split[0],
        split[1],
        item.get("unit"),
        "history",
        item.get("hash"),
    )


def status_to_rows(device_id: str, status: dict, attributes: dict[str, list[str]]) -> list[Reading]:
    rows: list[Reading] = []
    for component, caps in (status.get("components") or {}).items():
        for cap, attrs in (caps or {}).items():
            for attr, state in (attrs or {}).items():
                if not is_tracked(attributes, cap, attr) or not isinstance(state, dict):
                    continue
                ts = state.get("timestamp")
                split = split_value(state.get("value"))
                if not ts or split is None:
                    continue
                rows.append(
                    (device_id, component, cap, attr, iso_to_ms(ts), split[0], split[1],
                     state.get("unit"), "status", None)
                )
    return rows


def device_capabilities(device: dict) -> set[str]:
    caps: set[str] = set()
    for comp in device.get("components") or []:
        for cap in comp.get("capabilities") or []:
            if cap.get("id"):
                caps.add(cap["id"])
    return caps


# ---- 수집기 ----------------------------------------------------------------
class Collector:
    def __init__(
        self, cfg: Config, client: SmartThingsClient | SmartThingsCliClient, db: Database, clock=time.time,
        control: ControlFiles | None = None,
    ):
        self.cfg = cfg
        self.client = client
        self.db = db
        self.clock = clock
        self.location_id = cfg.location_id
        self.devices: list[dict] = []
        self._caps: dict[str, set] = {}
        self._caps_of: list | None = None
        self.mode: str | None = None if cfg.mode == "auto" else cfg.mode
        self._next_status: dict[str, float] = {}
        self._next_sweep = 0.0  # 이력 방식에서 battery 등을 상태 조회로 읽을 다음 시각
        self._stop: threading.Event | None = None
        self._history_failures = 0
        self._stall_warned_ms: int | None = None
        self.control = control  # 대시보드 요청 (control.py). None 이면 확인하지 않는다

    def _keep(self, row: Reading) -> bool:
        """기기별로 버릴 측정값 (같은 PM2.5 중복, 공기질 기기의 설정용 switch). air.keep_reading 참고."""
        if self._caps_of is not self.devices:  # 기기 목록이 바뀌면 다시 만든다
            self._caps = {d["device_id"]: d["capabilities"] for d in self.devices}
            self._caps_of = self.devices
        return keep_reading(self._caps.get(row[0]), row[1], row[2], row[3])

    def _uses_cli(self) -> bool:
        return self.cfg.backend == "cli"

    def _now_ms(self) -> int:
        return int(self.clock() * 1000)

    # ---- 기기 -------------------------------------------------------------
    def resolve_location(self) -> str:
        """수집할 위치. 설정값이 먼저이고, 비어 있으면 지난번에 수집한 위치(meta)를 이어서 쓴다.

        계정에 위치가 새로 늘어도(공유받은 집 등) 수집이 멈추지 않게 한다. 지난번 위치가 계정에서
        사라졌으면 남은 위치로 몰래 바꾸지 않고 설정 오류로 멈춘다 (다른 집 데이터가 섞이지 않게).
        """
        if self.location_id:
            if self.db.get_meta("location_id") != self.location_id:
                self.db.set_meta("location_id", self.location_id)
            return self.location_id
        locations = self.client.locations()
        ids = [l.get("locationId") for l in locations]
        choices = ", ".join(f"{l.get('name')}={l.get('locationId')}" for l in locations)
        saved = self.db.get_meta("location_id")
        if saved:
            if saved not in ids:
                raise ConfigError(f"지난번에 수집한 위치({saved})가 계정에 없습니다. "
                                  f"설정의 location_id 를 지정하세요: {choices}")
            if len(ids) > 1:
                log.warning("위치가 %d개라 지난번에 수집한 위치를 이어서 씁니다 (%s). "
                            "설정에 location_id 를 지정하면 이 경고가 사라집니다: %s", len(ids), saved, choices)
            self.location_id = saved
            return saved
        if len(locations) != 1:
            raise ConfigError(f"위치가 {len(locations)}개입니다. 설정의 location_id 를 지정하세요: {choices}")
        self.location_id = ids[0]
        self.db.set_meta("location_id", self.location_id)
        return self.location_id

    def refresh_devices(self) -> list[dict]:
        loc = self.resolve_location()
        rooms = {r.get("roomId"): r.get("name") for r in self.client.rooms(loc)}
        tracked_caps = set(self.cfg.attributes)
        devices = []
        for d in self.client.devices(loc):
            caps = device_capabilities(d) & tracked_caps
            if not caps:
                continue
            devices.append(
                {
                    "device_id": d["deviceId"],
                    "label": d.get("label") or d.get("name"),
                    "name": d.get("name"),
                    "room_id": d.get("roomId"),
                    "room_name": rooms.get(d.get("roomId")),
                    "location_id": loc,
                    "capabilities": caps,
                }
            )
        self.db.upsert_devices(devices, now_ms=self._now_ms())
        self.devices = devices
        log.info("수집 대상 기기 %d개", len(devices))
        return devices

    # ---- 방식 결정 ----------------------------------------------------------
    def detect_mode(self) -> str:
        if self.cfg.mode != "auto":
            self.mode = self.cfg.mode
        elif not self.devices:
            self.mode = "status"
        else:
            probe = self.devices[0]["device_id"]
            try:
                if self._uses_cli():
                    pages = self.client.location_history_pages(self.location_id, limit=1)
                else:
                    pages = self.client.device_history_pages(self.location_id, probe, limit=1)
                next(iter(pages), None)
                self.mode = "history"
            except HttpError as e:
                if e.status in (400, 403, 404):
                    log.warning("이벤트 이력 API 사용 불가 (HTTP %s) → 상태 조회 방식으로 수집합니다", e.status)
                    self.mode = "status"
                else:
                    raise
        self.db.set_meta("mode", self.mode)
        log.info("수집 방식: %s", self.mode)
        return self.mode

    # ---- 이벤트 이력 ---------------------------------------------------------
    def poll_history(self) -> int:
        now_ms = self._now_ms()
        if self._uses_cli():
            return self._poll_history_location(now_ms)
        total = 0
        for dev in self.devices:
            total += self._poll_history_device(dev["device_id"], now_ms)
        return total

    def _poll_history_location(self, now_ms: int) -> int:
        """위치 단위 이력을 과거→최신 방향으로 읽는다. 시작점은 위치 커서 하나로 정한다.

        기기별 커서로 정하면 이벤트가 드문 기기 때문에 조회 범위가 계속 넓어진다.
        페이지마다 커서를 옮기므로 실패하거나 페이지 한도에 닿아도 다음 주기에 그 지점부터 잇는다.
        """
        key = f"history_cursor:{self.location_id}"
        stored = self.db.get_meta(key)
        cursor = int(stored) if stored is not None else None
        first = cursor is None
        since = now_ms - self.cfg.backfill_days * DAY_MS if first else cursor - HISTORY_OVERLAP_MS
        known = {dev["device_id"] for dev in self.devices}
        if first:
            # 백필이 중간에 끊겨도 다음 주기에 이 기기들을 새 기기로 오인하지 않게 한다.
            for device_id in known:
                if self.db.get_cursor(device_id) is None:
                    self.db.set_cursor(device_id, since)
        # 커서가 없는 기기는 아래에서 기기별로 백필한다. 위치 이력에 그 기기 이벤트가 있어도 여기서
        # 커서를 만들면 백필이 건너뛰어지므로 커서는 백필이 만든다 (값은 그대로 저장, 중복은 기본 키로 걸러짐).
        needs_backfill = {d for d in known if self.db.get_cursor(d) is None}
        newest = max(cursor or 0, since if first else 0)
        total = 0
        pages = 0
        max_pages = self.cfg.history_backfill_max_pages if first else self.cfg.history_max_pages
        for items in self.client.location_history_pages(
            self.location_id, limit=self.cfg.history_page_limit, after_ms=since
        ):
            pages += 1
            rows: list[Reading] = []
            newest_by_device: dict[str, int] = {}
            for item in items:
                epoch = int(item["epoch"])
                if epoch < since:
                    continue
                newest = max(newest, epoch)
                device_id = item.get("deviceId")
                if device_id not in known:
                    continue
                if device_id not in needs_backfill:
                    newest_by_device[device_id] = max(newest_by_device.get(device_id, 0), epoch)
                row = history_item_to_row(item, self.cfg.attributes)
                if row and self._keep(row):
                    rows.append(row)
            total += self.db.insert_readings(rows)
            self.db.set_meta(key, newest)
            for device_id, epoch in newest_by_device.items():
                self.db.set_cursor(device_id, max(epoch, self.db.get_cursor(device_id) or 0))
            if self._stop is not None and self._stop.is_set():
                return total
            if pages >= max_pages:
                log.info("위치 이력 %d페이지 한도에 도달 — 나머지는 다음 주기에 이어서 받습니다", max_pages)
                break

        for device_id in known:
            if self.db.get_cursor(device_id) is None:
                # 새로 추가된 기기만 기기별로 백필한다 (기기당 CLI 몇 회).
                total += self._poll_history_device(device_id, now_ms)
        self._check_stall(cursor, newest, total, now_ms)
        return total

    def _check_stall(self, before: int | None, after: int, inserted: int, now_ms: int) -> None:
        """커서가 그대로이고 저장 0건인 주기가 이어지면 경고한다 (meta history_stalled_since_ms)."""
        if before is None or after > before or inserted:
            if self.db.get_meta("history_stalled_since_ms") is not None:
                log.info("이력 커서가 다시 움직입니다")
                self.db.set_meta("history_stalled_since_ms", None)
            self._stall_warned_ms = None
            return
        stored = self.db.get_meta("history_stalled_since_ms")
        if stored is None:
            self.db.set_meta("history_stalled_since_ms", now_ms)
            return
        since = int(stored)
        if now_ms - since < HISTORY_STALL_WARN_MS:
            return
        if self._stall_warned_ms is None or now_ms - self._stall_warned_ms >= HISTORY_STALL_WARN_MS:
            self._stall_warned_ms = now_ms
            log.warning(
                "이력 커서가 %.1f시간째 그대로이고 새 측정값이 없습니다 (커서 %s) — 수집 정체 의심",
                (now_ms - since) / 3_600_000, time.strftime("%m-%d %H:%M", time.localtime(before / 1000)),
            )

    def _poll_history_device(self, device_id: str, now_ms: int) -> int:
        cursor = self.db.get_cursor(device_id)
        first = cursor is None
        since = now_ms - self.cfg.backfill_days * DAY_MS if first else cursor - HISTORY_OVERLAP_MS
        max_pages = self.cfg.history_backfill_max_pages if first else self.cfg.history_max_pages

        rows: list[Reading] = []
        newest = cursor or 0
        pages = 0
        reached = False
        for items in self.client.device_history_pages(
            self.location_id, device_id, limit=self.cfg.history_page_limit
        ):
            pages += 1
            for item in items:
                epoch = int(item["epoch"])
                if epoch < since:
                    reached = True
                    continue
                newest = max(newest, epoch)
                row = history_item_to_row(item, self.cfg.attributes)
                if row and self._keep(row):
                    rows.append(row)
            if reached:
                break
            if pages >= max_pages:
                log.warning(
                    "%s: 이력 %d페이지 한도에 도달 — 그 이전 이벤트는 받지 못했을 수 있습니다",
                    device_id, max_pages,
                )
                break

        inserted = self.db.insert_readings(rows)
        self.db.set_cursor(device_id, max(newest, cursor or 0, since if first else 0))
        if inserted:
            log.debug("%s: 이력 %d건 추가", device_id, inserted)
        return inserted

    # ---- 상태 조회 ----------------------------------------------------------
    def status_interval(self, dev: dict) -> int:
        return min(self.cfg.status_intervals.get(c, 300) for c in dev["capabilities"])

    def _poll_status_bulk(self, now: float) -> int:
        """CLI 1회로 전 기기 상태를 읽는다. CLI 비용이 커서 history_interval_s 보다 자주 읽지 않는다."""
        if not self.devices or any(self._next_status.get(d["device_id"], 0) > now for d in self.devices):
            return 0
        device_ids = [d["device_id"] for d in self.devices]
        total = 0
        for device_id, status in self.client.device_statuses(self.location_id, device_ids).items():
            total += self.db.insert_readings(r for r in status_to_rows(device_id, status, self.cfg.attributes) if self._keep(r))
        interval = max(self.cfg.history_interval_s, min(self.status_interval(d) for d in self.devices))
        self._next_status = dict.fromkeys(device_ids, now + interval)
        return total

    def poll_status_due(self) -> int:
        now = self.clock()
        if self._uses_cli():
            return self._poll_status_bulk(now)
        total = 0
        for dev in self.devices:
            did = dev["device_id"]
            if self._next_status.get(did, 0) > now:
                continue
            status = self.client.device_status(did)
            total += self.db.insert_readings(r for r in status_to_rows(did, status, self.cfg.attributes) if self._keep(r))
            self._next_status[did] = now + self.status_interval(dev)
        return total

    def next_status_due(self) -> float:
        return min(self._next_status.values(), default=self.clock())

    def _sweep_attributes(self) -> dict[str, list[str]]:
        return {c: self.cfg.attributes[c] for c in STATUS_SWEEP_CAPABILITIES if c in self.cfg.attributes}

    def sweep_interval(self) -> int:
        caps = self._sweep_attributes()
        return max(self.cfg.history_interval_s, min((self.cfg.status_intervals.get(c, 21600) for c in caps),
                                                    default=21600))

    def poll_status_sweep(self) -> int:
        """이력 방식에서 위치 이력에 남지 않는 값(battery)을 상태 조회로 읽는다.

        CLI 는 `devices --status` 1회로 전 기기를 읽고(기기 목록 조회와 같은 명령), 대상 capability 만
        저장한다. 주기는 `status_interval_s` 의 해당 값(battery 기본 6시간)이다. 상태의 timestamp 를
        시각으로 저장하므로 값이 그대로면 기본 키에서 중복으로 걸러진다.
        실패해도 이력 수집은 성공으로 두고, 경고만 남긴 뒤 나중에 다시 시도한다.
        """
        attrs = self._sweep_attributes()
        targets = [d["device_id"] for d in self.devices if d["capabilities"] & attrs.keys()]
        now = self.clock()
        if not targets or now < self._next_sweep:
            return 0
        interval = self.sweep_interval()
        try:
            if self._uses_cli():
                statuses = self.client.device_statuses(self.location_id, targets)
            else:
                statuses = {did: self.client.device_status(did) for did in targets}
        except ReauthRequired:
            raise
        except Exception as e:
            retry = max(self.cfg.history_interval_s, min(interval, STATUS_SWEEP_RETRY_S))
            self._next_sweep = now + retry
            log.warning("배터리 상태 조회 실패, %.0f초 뒤 다시 시도: %s: %s", retry, type(e).__name__, e)
            return 0
        total = 0
        for device_id, status in statuses.items():
            total += self.db.insert_readings(r for r in status_to_rows(device_id, status, attrs) if self._keep(r))
        self._next_sweep = now + interval
        self.db.set_meta("status_sweep_ms", self._now_ms())
        log.info("배터리 상태 조회: 기기 %d대 중 %d대 응답, 새 값 %d건", len(targets), len(statuses), total)
        return total

    # ---- 이력 조회 실패 대응 ---------------------------------------------------
    def poll_history_or_fallback(self) -> int:
        """이력을 읽는다. 실패하면 실패 상태를 기록하고, 이어지면 현재값을 임시 수집한 뒤 다시 올린다.

        실패한 이력 구간은 위치 커서가 그대로라서 회복 뒤 첫 조회에서 다시 받는다.
        임시 수집은 그동안 대시보드의 현재값이 멈추지 않게 하려는 것이다.
        """
        try:
            inserted = self.poll_history()
        except (HttpError, TransportError) as e:
            self._history_failed(e)
            raise
        if self._history_failures or self.db.get_meta("history_fail_since_ms") is not None:
            log.info("이력 조회가 회복되었습니다 (연속 실패 %d회 뒤)", self._history_failures)
            self._history_failures = 0
            self.db.set_meta("history_fail_since_ms", None)
            self.db.set_meta("history_failures", None)
        return inserted

    def _history_failed(self, error: Exception) -> None:
        self._history_failures += 1
        now_ms = self._now_ms()
        if self.db.get_meta("history_fail_since_ms") is None:
            self.db.set_meta("history_fail_since_ms", now_ms)
        self.db.set_meta("history_failures", self._history_failures)
        if self._history_failures < HISTORY_FALLBACK_AFTER:
            return
        try:
            inserted = self.poll_status_due()
        except ReauthRequired:
            raise
        except Exception as e:
            log.warning("이력 조회 실패 중 현재값 임시 수집도 실패: %s: %s", type(e).__name__, e)
            return
        self.db.set_meta("status_fallback_ms", now_ms)
        # 현재값은 받고 있으므로 '수집 멈춤'이 아니라 '이력 조회 실패'로 보이게 한다.
        self.db.set_meta("last_ok_ms", now_ms)
        log.warning(
            "이력 조회 %d회 연속 실패 — 현재값 %d건을 임시 저장했습니다 (회복되면 밀린 이력을 다시 받습니다)",
            self._history_failures, inserted,
        )

    def retry_delay(self, previous: float) -> float:
        cap = max(MIN_RETRY_S, float(self.cfg.history_interval_s))
        return min(cap, max(MIN_RETRY_S, previous * 2))

    # ---- 대시보드 요청 -------------------------------------------------------
    def _wait(self, stop: threading.Event, seconds: float) -> None:
        """seconds 동안 쉬되, 대시보드 요청이 들어오면 일찍 깬다 (POLL_S 마다 파일 존재만 확인)."""
        if self.control is None:
            stop.wait(seconds)
            return
        end = self.clock() + seconds
        while not stop.is_set():
            left = end - self.clock()
            if left <= 0 or self.control.has_request():
                return
            stop.wait(min(left, CONTROL_POLL_S))

    def _take_request(self) -> dict | None:
        if self.control is None:
            return None
        try:
            req = self.control.take(self._now_ms())
        except OSError as e:
            log.warning("대시보드 요청을 처리하지 못했습니다: %s", e)
            return None
        if req:
            log.info("대시보드 요청: %s", CONTROL_KINDS[req["kind"]]["label"])
        return req

    def _finish_request(self, req: dict | None, ok: bool, **fields) -> None:
        if req is None:
            return
        try:
            self.control.finish(req, ok, self._now_ms(), **fields)
        except OSError as e:
            log.warning("대시보드 요청 결과를 쓰지 못했습니다: %s", e)

    # ---- 메인 루프 ----------------------------------------------------------
    def run(self, stop: threading.Event) -> None:
        self._stop = stop
        next_refresh = 0.0
        next_history = 0.0
        backoff = 0.0
        while not stop.is_set():
            now = self.clock()
            req = self._take_request()
            # 새로 찾은 기기 비교 기준. 시작 직후(목록을 아직 안 읽음)에는 DB 에 있던 기기
            before = {d["device_id"] for d in self.devices} or (set(self.db.device_labels()) if req else set())
            if req:
                if req["kind"] == "devices":
                    next_refresh = 0.0  # 기기 목록부터 다시 읽고 이어서 이력 조회 (새 기기는 아래 백필을 탄다)
                next_history = 0.0
                self._next_status = {k: 0.0 for k in self._next_status}
            try:
                refreshed = False
                if now >= next_refresh:
                    self.refresh_devices()
                    refreshed = True
                    if self.mode is None or self.cfg.mode == "auto":
                        self.detect_mode()
                    next_refresh = now + self.cfg.device_refresh_s

                inserted = 0
                if self.mode == "history" and now >= next_history:
                    inserted = self.poll_history_or_fallback()
                    inserted += self.poll_status_sweep()
                    next_history = now + self.cfg.history_interval_s
                elif self.mode == "status":
                    inserted = self.poll_status_due()

                self.db.set_meta("last_ok_ms", self._now_ms())
                self.db.set_meta("auth_state", "ok")
                if inserted:
                    log.info("새 측정값 %d건 저장", inserted)
                backoff = 0.0
                new = [d.get("label") or d["device_id"] for d in self.devices if d["device_id"] not in before]
                self._finish_request(req, True, inserted=inserted, devices=len(self.devices),
                                     new_devices=new if refreshed else None)
            except ReauthRequired as e:
                log.error("재인증 필요: %s — `stcollector auth` 를 실행하세요", e)
                self.db.set_meta("auth_state", "reauth_required")
                self.db.set_meta("last_error", str(e))
                self._finish_request(req, False, message="SmartThings 재인증이 필요합니다")
                self._wait(stop, 300)
                continue
            except ConfigError as e:
                self._finish_request(req, False, message=f"설정 오류: {e}")
                raise
            except Exception as e:  # 네트워크/일시 오류: 기록하고 늦춰서 재시도 (수집 주기 이하)
                backoff = self.retry_delay(backoff)
                if isinstance(e, (HttpError, TransportError)):
                    # 서버·CLI 오류는 원인이 메시지에 다 있으므로 스택 없이 한 줄로 남긴다.
                    log.error("수집 오류, %.0f초 후 재시도: %s: %s", backoff, type(e).__name__, e)
                else:
                    log.exception("수집 오류, %.0f초 후 재시도", backoff)
                self.db.set_meta("last_error", f"{type(e).__name__}: {e}")
                self.db.set_meta("last_error_ms", self._now_ms())
                self._finish_request(req, False, message=f"{type(e).__name__}: {e}")
                self._wait(stop, backoff)
                continue

            if self.mode == "history":
                wake = next_history
            else:
                wake = self.next_status_due()
            self._wait(stop, max(1.0, min(wake, next_refresh) - self.clock()))
