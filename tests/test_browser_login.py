"""Unit tests for isolated browser login backend and Qt BrowserLoginDialog."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import threading
import time
import unittest
from unittest.mock import Mock

import requests

from live_viewer.browser_login import BrowserLogin, _CdpClient, _WS_MAGIC, cookies_from_cdp
from live_viewer.core import ViewerError
from live_viewer.qr_login import LoginState


def _server_ws_frame(opcode: int, payload: bytes, *, fin: bool = True) -> bytes:
    header = bytearray([(0x80 if fin else 0x00) | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    return bytes(header) + payload


def _read_client_ws_frame(conn: socket.socket) -> str:
    def exact(n):
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise EOFError
            buf.extend(chunk)
        return bytes(buf)

    first, second = exact(2)
    length = second & 0x7F
    if length == 126:
        length = struct.unpack("!H", exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", exact(8))[0]
    mask = exact(4)
    payload = exact(length)
    return bytes(b ^ mask[i & 3] for i, b in enumerate(payload)).decode("utf-8")


class CdpClientTests(unittest.TestCase):
    def test_cdp_client_handles_handshake_events_and_fragmented_large_replies(self):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
        server.listen(1)

        def serve():
            conn, _ = server.accept()
            try:
                raw = b""
                while b"\r\n\r\n" not in raw:
                    raw += conn.recv(4096)
                key = ""
                for line in raw.decode("iso-8859-1").split("\r\n"):
                    if line.lower().startswith("sec-websocket-key:"):
                        key = line.split(":", 1)[1].strip()
                accept = base64.b64encode(hashlib.sha1((key + _WS_MAGIC).encode("ascii")).digest()).decode("ascii")
                conn.sendall((
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii"))
                req = json.loads(_read_client_ws_frame(conn))
                # First send an unrelated CDP event notification, then a fragmented >126-byte reply.
                conn.sendall(_server_ws_frame(0x1, json.dumps({"method": "Page.loadEventFired"}).encode("utf-8")))
                payload = json.dumps({
                    "id": req["id"],
                    "result": {"cookies": [{"name": "sessionid", "value": "A" * 300, "domain": ".douyin.com"}]},
                }).encode("utf-8")
                mid = len(payload) // 2
                conn.sendall(_server_ws_frame(0x1, payload[:mid], fin=False))
                conn.sendall(_server_ws_frame(0x0, payload[mid:], fin=True))
            finally:
                conn.close()
                server.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        client = _CdpClient(f"ws://127.0.0.1:{port}/devtools/browser/test", timeout=3.0)
        try:
            result = client.call("Storage.getCookies")
            self.assertEqual(result["cookies"][0]["name"], "sessionid")
            self.assertEqual(len(result["cookies"][0]["value"]), 300)
        finally:
            client.close()
            thread.join(timeout=2)

    def test_cdp_client_rejects_non_loopback_hosts(self):
        with self.assertRaises(ViewerError):
            _CdpClient("ws://example.com:9222/devtools/browser/test")


class CookieExtractionTests(unittest.TestCase):
    def test_cookies_from_cdp_filters_domain_and_expiry(self):
        future = int(time.time()) + 3600
        past = int(time.time()) - 3600
        jar = cookies_from_cdp([
            {"name": "sessionid", "value": "SYNTHETIC_OK", "domain": ".douyin.com", "path": "/",
             "secure": True, "httpOnly": True, "expires": future},
            {"name": "ttwid", "value": "SESSION_COOKIE", "domain": "live.douyin.com", "path": "/",
             "secure": True, "httpOnly": False, "expires": -1},
            {"name": "expired_one", "value": "OLD", "domain": ".douyin.com", "expires": past},
            {"name": "other", "value": "EVIL", "domain": ".example.com", "expires": future},
        ], "douyin")
        names = {c.name for c in jar}
        self.assertEqual(names, {"sessionid", "ttwid"})
        session_cookie = next(c for c in jar if c.name == "sessionid")
        self.assertTrue(session_cookie.has_nonstandard_attr("HttpOnly"))
        ttwid_cookie = next(c for c in jar if c.name == "ttwid")
        self.assertIsNone(ttwid_cookie.expires)


class FakeProc:
    def __init__(self):
        self.returncode = None
        self.terminated = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            raise TimeoutError
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def kill(self):
        self.returncode = -9


class FakeCdp:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.closed = False

    def call(self, method, params=None):
        self.calls.append(method)
        if method == "Browser.close":
            return {}
        response = self.responses.pop(0)
        return response() if callable(response) else response

    def close(self):
        self.closed = True


class BrowserLoginFlowTests(unittest.TestCase):
    def test_start_poll_success_and_cleanup_temp_dir(self):
        proc = FakeProc()
        cdp = FakeCdp([
            {"cookies": [{"name": "ttwid", "value": "ANON", "domain": ".douyin.com", "expires": -1}]},
            {"cookies": [
                {"name": "ttwid", "value": "ANON", "domain": ".douyin.com", "expires": -1},
                {"name": "sessionid", "value": "SYNTHETIC_SECRET", "domain": ".douyin.com", "expires": -1},
            ]},
        ])
        launched = {}

        def fake_popen(args, **kwargs):
            launched["args"] = args
            return proc

        flow = BrowserLogin(
            "douyin",
            browser_finder=lambda: Path("msedge.exe"),
            ws_url_fetcher=lambda port: f"ws://127.0.0.1:{port}/devtools/browser/1",
            cdp_factory=lambda ws_url, timeout=5.0: cdp,
            popen=fake_popen,
        )
        flow.start()
        temp_dir = flow._temp_dir
        self.assertTrue(temp_dir.exists())
        self.assertTrue(any(a == "--app=https://live.douyin.com/" for a in launched["args"]))
        self.assertEqual(flow.poll().state, "waiting")
        result = flow.poll()
        self.assertEqual(result.state, "success")
        self.assertEqual(result.cookies.get("sessionid"), "SYNTHETIC_SECRET")
        flow.close()
        self.assertIn("Browser.close", cdp.calls)
        self.assertTrue(cdp.closed)
        self.assertTrue(proc.terminated)
        self.assertFalse(temp_dir.exists())

    def test_launcher_exit_zero_does_not_abort_while_cdp_is_alive_and_disconnect_reports_closed(self):
        proc = FakeProc()
        proc.returncode = 0  # Edge launcher hands off to child process and exits 0.

        def cdp_disconnected():
            raise EOFError("browser closed")

        cdp = FakeCdp([
            {"cookies": []},
            cdp_disconnected,
        ])
        flow = BrowserLogin(
            "douyin",
            browser_finder=lambda: Path("msedge.exe"),
            ws_url_fetcher=lambda port: f"ws://127.0.0.1:{port}/devtools/browser/1",
            cdp_factory=lambda ws_url, timeout=5.0: cdp,
            popen=lambda args, **kwargs: proc,
        )
        flow.start()
        self.assertEqual(flow.poll().state, "waiting")
        self.assertEqual(flow.poll().state, "closed")
        flow.close()

    def test_cancel_during_poll_never_imports_late_cookies(self):
        proc = FakeProc()
        flow_holder = {}

        def late_cookies():
            flow_holder["flow"].cancel()
            return {"cookies": [{"name": "sessionid", "value": "LATE", "domain": ".douyin.com", "expires": -1}]}

        cdp = FakeCdp([late_cookies])
        flow = BrowserLogin(
            "douyin",
            browser_finder=lambda: Path("msedge.exe"),
            ws_url_fetcher=lambda port: f"ws://127.0.0.1:{port}/devtools/browser/1",
            cdp_factory=lambda ws_url, timeout=5.0: cdp,
            popen=lambda args, **kwargs: proc,
        )
        flow_holder["flow"] = flow
        flow.start()
        result = flow.poll()
        self.assertEqual(result.state, "cancelled")
        self.assertIsNone(result.cookies)
        flow.close()


class FakeBrowserFlow:
    def __init__(self, platform, *, network_mode="direct"):
        self.cancelled = threading.Event()
        self.closed = False

    def start(self):
        pass

    def poll(self):
        return LoginState("waiting")

    def cancel(self):
        self.cancelled.set()

    def close(self):
        self.closed = True


@unittest.skipUnless(os.name == "nt", "Windows desktop required")
class BrowserLoginDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def pump(self, condition):
        deadline = time.monotonic() + 3.0
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertTrue(condition())

    def test_success_is_delivered_once_and_closes_dialog(self):
        from live_viewer.qt.qr_dialog import BrowserLoginDialog
        jar = requests.cookies.RequestsCookieJar()
        jar.set("sessionid", "SYNTHETIC_SECRET", domain=".douyin.com")

        class SuccessfulFlow(FakeBrowserFlow):
            def poll(self):
                return LoginState("success", jar)

        success = Mock()
        closed = Mock()
        dialog = BrowserLoginDialog(None, "douyin", success, closed, flow_factory=SuccessfulFlow)
        self.pump(lambda: dialog.closed)
        success.assert_called_once_with(jar)
        closed.assert_called_once()

    def test_refresh_ignores_stale_generation_and_close_cancels_flow(self):
        from live_viewer.qt.qr_dialog import BrowserLoginDialog
        success = Mock()
        dialog = BrowserLoginDialog(None, "douyin", success, lambda: None, flow_factory=FakeBrowserFlow)
        old_gen, old_flow = dialog.generation, dialog.flow
        dialog.refresh()
        dialog.queue.put((old_gen, "success", requests.cookies.RequestsCookieJar()))
        self.pump(lambda: dialog.last_state == "waiting")
        self.assertTrue(old_flow.cancelled.is_set())
        success.assert_not_called()
        current_flow = dialog.flow
        dialog.close()
        self.assertTrue(current_flow.cancelled.is_set())


if __name__ == "__main__":
    unittest.main()
