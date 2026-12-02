"""대시보드 → 수집기 요청: 요청·결과 파일, 최소 간격, 수집기 루프 처리, 쓰기 API 보호."""

import http.client
import json
import threading
import unittest
import urllib.parse

from stcollector import control as ctl
from stcollector.collector import Collector
from stcollector.db import Database
from stcollector.web import api, server
from tests.helpers import TempDirMixin, make_config
from tests.test_web import PASSWORD, settings

NOW_MS = 1_767_538_800_000
S = 1000


class FilesTests(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.c = ctl.ControlFiles(self.tmp / "control")

    def test_request_take_finish(self):
        req = self.c.request("devices", NOW_MS)
        self.assertEqual(self.c.pending()["id"], req["id"])
        self.assertEqual(self.c.busy(NOW_MS)["state"], "pending")
        with self.assertRaises(ctl.ControlError):  # 진행 중에는 다른 요청도 받지 않는다
            self.c.request("readings", NOW_MS + S)
        taken = self.c.take(NOW_MS + 3 * S)
        self.assertEqual(taken["id"], req["id"])
        self.assertFalse(self.c.has_request())
        self.assertEqual(self.c.busy(NOW_MS + 3 * S)["state"], "running")
        self.c.finish(taken, True, NOW_MS + 20 * S, inserted=5, devices=3, new_devices=["새 기기"])
        r = self.c.results()["devices"]
        self.assertEqual((r["state"], r["inserted"], r["new_devices"], r["started_ms"]), ("done", 5, ["새 기기"], NOW_MS + 3 * S))
        self.assertIsNone(self.c.busy(NOW_MS + 21 * S))
        st = self.c.status(NOW_MS + 21 * S)
        devices = next(k for k in st["kinds"] if k["kind"] == "devices")
        self.assertEqual(devices["next_allowed_ms"], NOW_MS + 3 * S + 600 * S)
        self.assertEqual(devices["estimate_s"], 17 + ctl.POLL_S)  # 지난 실행 시간 + 알아채는 시간

    def test_min_interval(self):
        self.c.request("readings", NOW_MS)
        self.c.finish(self.c.take(NOW_MS + S), True, NOW_MS + 5 * S)
        with self.assertRaises(ctl.ControlError) as e:
            self.c.request("readings", NOW_MS + 30 * S)
        self.assertEqual(e.exception.status, 429)
        self.c.request("devices", NOW_MS + 30 * S)  # 종류마다 따로 센다
        self.c.finish(self.c.take(NOW_MS + 31 * S), True, NOW_MS + 40 * S)
        self.c.request("readings", NOW_MS + 62 * S)

    def test_collector_side_guard(self):
        # 웹을 거치지 않고 파일이 너무 자주 생겨도 수집기는 최소 간격을 지킨다
        self.c.request("readings", NOW_MS)
        self.c.finish(self.c.take(NOW_MS), True, NOW_MS + S)
        ctl._write_json(self.c.request_path, {"id": "y", "kind": "readings", "requested_ms": NOW_MS + 10 * S})
        self.assertIsNone(self.c.take(NOW_MS + 10 * S))
        self.assertFalse(self.c.has_request())

    def test_bad_and_stale_requests_are_dropped(self):
        self.c._ensure_dir()
        for data in ({"kind": "reboot", "id": "a", "requested_ms": NOW_MS}, {"kind": "devices"}, ["x"]):
            self.c.request_path.write_text(json.dumps(data), encoding="utf-8")
            self.assertIsNone(self.c.take(NOW_MS))
            self.assertFalse(self.c.has_request())
        self.c.request_path.write_bytes(b"{" * 10)
        self.assertIsNone(self.c.take(NOW_MS))
        self.c.request("devices", NOW_MS)
        # 수집기가 멈춰 있던 동안의 오래된 요청은 웹에서도 막지 않고, 수집기는 버린다
        later = NOW_MS + (ctl.STALE_S + 1) * S
        self.assertIsNone(self.c.busy(later))
        self.assertIsNone(self.c.take(later))
        with self.assertRaises(ctl.ControlError):
            self.c.request("nope", NOW_MS)

    def test_version_changes(self):
        v0 = self.c.version()
        self.c.request("readings", NOW_MS)
        self.assertNotEqual(self.c.version(), v0)


class FakeCollector(Collector):
    """CLI 없이 루프만 본다. refresh/detect/poll 횟수를 센다."""

    def __init__(self, tmp, db, control, script):
        cfg = make_config(tmp, backend="cli", mode="auto", history_interval_s=300, device_refresh_s=86400)
        super().__init__(cfg, None, db, clock=lambda: NOW_MS / 1000, control=control)
        self.calls = []
        self.script = script  # poll 할 때마다 부르는 함수 목록 (n번째 poll)
        self.device_list = [{"device_id": "d1", "label": "기기 1", "capabilities": set()}]

    def refresh_devices(self):
        self.calls.append("refresh")
        self.devices = list(self.device_list)
        return self.devices

    def detect_mode(self):
        self.calls.append("detect")
        self.mode = "history"
        return self.mode

    def poll_history_or_fallback(self):
        self.calls.append("poll")
        n = sum(1 for c in self.calls if c == "poll")
        return self.script[n - 1]()


class LoopTests(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.db = Database(self.tmp / "sensors.db")
        self.control = ctl.ControlFiles(self.tmp / "control")
        self.stop = threading.Event()

    def tearDown(self):
        self.db.close()
        super().tearDown()

    def test_devices_request_refreshes_then_polls(self):
        def first():
            # 평소 주기가 끝난 뒤 사용자가 새 기기를 추가하고 버튼을 누른다
            c.device_list.append({"device_id": "d2", "label": "새 측정기", "capabilities": set()})
            self.control.request("devices", NOW_MS)
            return 0

        def second():
            self.stop.set()
            return 7

        c = FakeCollector(self.tmp, self.db, self.control, [first, second])
        c.run(self.stop)
        self.assertEqual(c.calls, ["refresh", "detect", "poll", "refresh", "detect", "poll"])
        r = self.control.results()["devices"]
        self.assertEqual((r["state"], r["inserted"], r["devices"], r["new_devices"]), ("done", 7, 2, ["새 측정기"]))
        self.assertFalse(self.control.has_request())

    def test_readings_request_polls_without_refresh(self):
        def first():
            self.control.request("readings", NOW_MS)
            return 0

        def second():
            self.stop.set()
            return 3

        c = FakeCollector(self.tmp, self.db, self.control, [first, second])
        c.run(self.stop)
        self.assertEqual(c.calls, ["refresh", "detect", "poll", "poll"])
        r = self.control.results()["readings"]
        self.assertEqual((r["state"], r["inserted"], r["new_devices"]), ("done", 3, None))

    def test_failure_is_recorded(self):
        def first():
            self.control.request("readings", NOW_MS)
            return 0

        def second():
            self.stop.set()
            raise RuntimeError("시험용 오류")

        c = FakeCollector(self.tmp, self.db, self.control, [first, second])
        c.run(self.stop)
        r = self.control.results()["readings"]
        self.assertEqual(r["state"], "failed")
        self.assertIn("시험용 오류", r["message"])


class EndpointTests(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.db_path = self.tmp / "s.db"
        Database(self.db_path).close()
        self.app = server.App(self.db_path, settings())
        self.srv = server.Server(("127.0.0.1", 0), self.app)
        self.port = self.srv.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(5)
        super().tearDown()

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data

    def login(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/login", urllib.parse.urlencode({"password": PASSWORD}))
        r = c.getresponse()
        r.read()
        cookie = r.getheader("Set-Cookie").split(";")[0]
        c.close()
        return cookie

    def post(self, data, cookie=None, **headers):
        h = {"Content-Type": "application/json", "Origin": self.origin}
        if cookie:
            h["Cookie"] = cookie
        h.update(headers)
        h = {k: v for k, v in h.items() if v is not None}
        body = data if isinstance(data, str) else json.dumps(data)
        status, raw = self.req("POST", "/api/collect-now/request", body, h)
        return status, json.loads(raw)

    def test_protection(self):
        self.assertEqual(self.post({"kind": "readings"})[0], 401)
        cookie = self.login()
        self.assertEqual(self.post({"kind": "readings"}, cookie, Origin=None)[0], 403)
        self.assertEqual(self.post({"kind": "readings"}, cookie, Origin="http://evil.example")[0], 403)
        self.assertEqual(self.post({"kind": "readings"}, cookie, **{"Sec-Fetch-Site": "same-site"})[0], 403)
        self.assertEqual(self.post("kind=readings", cookie, **{"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.post({"kind": "x" * 5000}, cookie)[0], 413)
        self.assertEqual(self.post({"kind": "shell"}, cookie)[0], 400)
        self.assertEqual(self.post(["readings"], cookie)[0], 400)
        self.assertFalse(self.app.control.has_request())

    def test_request_and_status(self):
        cookie = {"Cookie": self.login()}
        status, raw = self.req("GET", "/api/collect-now", headers=cookie)
        d = json.loads(raw)
        self.assertEqual((status, d["available"], d["busy"]), (200, True, None))
        status, body = self.post({"kind": "readings"}, cookie["Cookie"])
        self.assertEqual(status, 200)
        # 캐시가 있어도 요청 직후의 상태가 바로 보인다
        d = json.loads(self.req("GET", "/api/collect-now", headers=cookie)[1])
        self.assertEqual(d["busy"]["kind"], "readings")
        status, body = self.post({"kind": "devices"}, cookie["Cookie"])
        self.assertEqual(status, 409)
        self.assertIn("진행 중", body["error"])
        # 웹은 요청 파일만 쓴다: control/ 안의 파일은 request.json 하나
        self.assertEqual(sorted(p.name for p in (self.tmp / "control").iterdir()), ["request.json"])
        self.assertIs(api.LIVE_ROUTES["/api/collect-now"], api.collect_now)


if __name__ == "__main__":
    unittest.main()
