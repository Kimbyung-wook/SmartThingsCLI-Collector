"""대시보드 → 수집기 요청: "기기 목록 새로고침", "측정값 지금 가져오기".

웹 서비스는 CLI 를 실행하지 않는다. 웹은 요청 파일 하나(control/request.json)만 남기고,
수집기(stcollector.service)가 대기 중에 POLL_S 마다 확인해 처리한 뒤 결과 파일(control/result.json)을 쓴다.

- 위치: 수집 DB 옆 control/ (RPi 에서는 /var/lib/stcollector/control). 수집 DB 는 웹에서 계속 읽기 전용
- 쓰는 쪽: request.json 은 웹만 쓰고 수집기는 읽은 뒤 지운다. result.json 은 수집기만 쓴다
- 둘 다 임시 파일에 쓰고 os.replace 로 바꿔 넣어, 읽는 쪽이 반쯤 쓴 파일을 보지 않게 한다
- 부하 제한(KINDS 의 min_interval_s)은 웹(화면 안내, 거절)과 수집기(최종 확인) 양쪽에서 본다
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

# kind -> 화면 이름, 최소 간격(초), 처리 시간 기본 추정(초, 수집기가 알아채는 시간 포함)
#   CLI 는 RPi 에서 1회 약 6초. 기기 목록: 방·기기 목록·이력 확인·이력 조회 약 4회 + 새 기기 백필
KINDS: dict[str, dict] = {
    "devices": {"label": "기기 목록 새로고침", "min_interval_s": 600, "estimate_s": 35},
    "readings": {"label": "측정값 지금 가져오기", "min_interval_s": 60, "estimate_s": 12},
}
POLL_S = 5          # 수집기가 요청 파일을 확인하는 간격
STALE_S = 600       # 이보다 오래 처리되지 않은 요청·실행은 버려진 것으로 본다 (수집기 정지 등)
MAX_FILE = 8192
REQUEST = "request.json"
RESULT = "result.json"
MESSAGE_MAX = 200


class ControlError(ValueError):
    """화면에 그대로 보여 줄 수 있는 거절 사유. status 는 HTTP 상태 코드."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def control_dir(db_path: str | os.PathLike) -> Path:
    return Path(db_path).parent / "control"


def _read_json(path: Path) -> dict | None:
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_FILE + 1)
    except FileNotFoundError:
        return None
    except OSError as e:
        log.warning("요청·결과 파일을 읽지 못했습니다: %s: %s", path.name, e)
        return None
    if len(raw) > MAX_FILE:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def _int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


class ControlFiles:
    def __init__(self, directory: str | os.PathLike):
        self.dir = Path(directory)
        self.request_path = self.dir / REQUEST
        self.result_path = self.dir / RESULT
        self._lock = threading.Lock()

    def _ensure_dir(self) -> None:
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    # ---- 읽기 (웹, 수집기) ------------------------------------------------------
    def pending(self) -> dict | None:
        """처리 전 요청. 형식이 맞지 않으면 None."""
        req = _read_json(self.request_path)
        if not req or req.get("kind") not in KINDS or _int(req.get("requested_ms")) is None:
            return None
        if not isinstance(req.get("id"), str) or len(req["id"]) > 64:
            return None
        return req

    def results(self) -> dict[str, dict]:
        data = _read_json(self.result_path) or {}
        return {k: v for k, v in data.items() if k in KINDS and isinstance(v, dict)}

    def has_request(self) -> bool:
        return self.request_path.exists()

    def version(self) -> str:
        """API 캐시용. 두 파일이 바뀌면 달라진다."""
        out = []
        for p in (self.request_path, self.result_path):
            try:
                out.append(str(p.stat().st_mtime_ns))
            except OSError:
                out.append("-")
        return ":".join(out)

    def next_allowed_ms(self, kind: str, results: dict[str, dict]) -> int:
        last = results.get(kind) or {}
        started = _int(last.get("started_ms")) or _int(last.get("requested_ms"))
        return started + KINDS[kind]["min_interval_s"] * 1000 if started is not None else 0

    def busy(self, now_ms: int, results: dict[str, dict] | None = None) -> dict | None:
        """진행 중이거나 기다리는 요청 (STALE_S 보다 오래되면 무시)."""
        req = self.pending()
        if req and now_ms - req["requested_ms"] < STALE_S * 1000:
            return {"kind": req["kind"], "state": "pending", "since_ms": req["requested_ms"]}
        for kind, r in (results if results is not None else self.results()).items():
            started = _int(r.get("started_ms"))
            if r.get("state") == "running" and started is not None and now_ms - started < STALE_S * 1000:
                return {"kind": kind, "state": "running", "since_ms": started}
        return None

    def status(self, now_ms: int) -> dict:
        results = self.results()
        busy = self.busy(now_ms, results)
        kinds = []
        for kind, spec in KINDS.items():
            r = results.get(kind)
            estimate = spec["estimate_s"]
            if r and r.get("state") == "done" and _int(r.get("started_ms")) and _int(r.get("finished_ms")):
                # 지난 실행 시간 + 알아채는 시간 (최대 POLL_S)
                estimate = max(1, round((r["finished_ms"] - r["started_ms"]) / 1000 + POLL_S))
            kinds.append({
                "kind": kind, "label": spec["label"], "min_interval_s": spec["min_interval_s"],
                "estimate_s": estimate, "next_allowed_ms": self.next_allowed_ms(kind, results),
                "last": r,
            })
        return {"kinds": kinds, "busy": busy, "poll_s": POLL_S, "stale_s": STALE_S}

    # ---- 쓰기: 웹 --------------------------------------------------------------
    def request(self, kind, now_ms: int) -> dict:
        if kind not in KINDS:
            raise ControlError("요청 종류가 올바르지 않습니다", 400)
        with self._lock:
            results = self.results()
            busy = self.busy(now_ms, results)
            if busy:
                raise ControlError(f"'{KINDS[busy['kind']]['label']}'이(가) 진행 중입니다. 끝난 뒤 다시 눌러 주세요")
            allowed = self.next_allowed_ms(kind, results)
            if now_ms < allowed:
                wait = -(-(allowed - now_ms) // 1000)
                raise ControlError(f"너무 잦은 요청입니다. {wait}초 뒤에 다시 할 수 있습니다", 429)
            req = {"id": secrets.token_hex(8), "kind": kind, "requested_ms": now_ms}
            self._ensure_dir()
            _write_json(self.request_path, req)
        return req

    # ---- 쓰기: 수집기 -----------------------------------------------------------
    def take(self, now_ms: int) -> dict | None:
        """요청을 꺼내고(파일 삭제) 실행 중으로 기록한다. 처리할 것이 없으면 None."""
        if not self.has_request():
            return None
        req = self.pending()
        try:
            self.request_path.unlink()
        except FileNotFoundError:
            pass
        if req is None:
            log.warning("형식이 맞지 않는 대시보드 요청을 버렸습니다")
            return None
        kind = req["kind"]
        if now_ms - req["requested_ms"] > STALE_S * 1000:
            log.info("오래된 대시보드 요청을 버렸습니다: %s", kind)
            return None
        results = self.results()
        prev = results.get(kind) or {}
        prev_start = _int(prev.get("started_ms"))
        if prev_start is not None and now_ms - prev_start < KINDS[kind]["min_interval_s"] * 1000:
            log.warning("대시보드 요청이 최소 간격(%d초)보다 잦아 건너뜁니다: %s", KINDS[kind]["min_interval_s"], kind)
            return None
        results[kind] = {"id": req["id"], "state": "running", "requested_ms": req["requested_ms"], "started_ms": now_ms}
        self._ensure_dir()
        _write_json(self.result_path, results)
        return req

    def finish(self, req: dict, ok: bool, now_ms: int, *, inserted: int | None = None,
               devices: int | None = None, new_devices: list[str] | None = None, message: str | None = None) -> None:
        results = self.results()
        cur = results.get(req["kind"]) or {}
        results[req["kind"]] = {
            "id": req["id"], "state": "done" if ok else "failed", "requested_ms": req["requested_ms"],
            "started_ms": _int(cur.get("started_ms")) or now_ms, "finished_ms": now_ms,
            "inserted": inserted, "devices": devices,
            "new_devices": (new_devices or [])[:20] if new_devices is not None else None,
            "message": message[:MESSAGE_MAX] if message else None,
        }
        self._ensure_dir()
        _write_json(self.result_path, results)
