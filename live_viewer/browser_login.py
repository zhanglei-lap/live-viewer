"""Isolated system browser login flow (Edge/Chrome --app + local 127.0.0.1 CDP).

Used for platforms whose web QR login is protected by frontend anti-bot challenges
(e.g., Douyin). Launches a clean, isolated temporary browser profile on the official
login page, polls cookies strictly over 127.0.0.1 CDP, and deletes the temporary
profile on completion or cancellation.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener

import requests

from .core import COOKIE_DOMAINS, ViewerError, belongs_to
from .platforms import require_spec
from .qr_login import LoginState

_WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_WS_FRAME_BYTES = 4 * 1024 * 1024


def find_chromium_browser() -> Path:
    """Locate Microsoft Edge (preferred) or Google Chrome on Windows."""
    candidates: list[Path] = []
    if os.name == "nt":
        import winreg
        for exe_name in ("msedge.exe", "chrome.exe"):
            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                try:
                    with winreg.OpenKey(hive, rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}") as key:
                        value = winreg.QueryValue(key, None).strip().strip('"')
                        if value:
                            candidates.append(Path(value))
                except OSError:
                    pass
        for env_var, rel_paths in (
            ("ProgramFiles(x86)", (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe")),
            ("ProgramFiles", (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe")),
            ("LocalAppData", (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe")),
        ):
            base = os.environ.get(env_var, "")
            if base:
                for rel in rel_paths:
                    candidates.append(Path(base) / rel)
    seen: set[str] = set()
    for path in candidates:
        key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        if path.is_file():
            return path
    raise ViewerError("未检测到 Microsoft Edge 或 Chrome 浏览器，请改用“粘贴 Cookie”或导入 Cookie 文件。",
                      code="account.no_browser", level="WARN")


def _reserve_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _encode_ws_frame(opcode: int, payload: bytes, *, mask_key: bytes | None = None) -> bytes:
    """Encode a single client-to-server masked RFC 6455 frame."""
    key = mask_key if mask_key is not None else os.urandom(4)
    length = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(key)
    masked = bytes(b ^ key[i & 3] for i, b in enumerate(payload))
    return bytes(header) + masked


class _CdpClient:
    """Minimal loopback-only RFC 6455 WebSocket client for Chrome DevTools Protocol."""

    def __init__(self, ws_url: str, *, timeout: float = 5.0):
        parsed = urlparse(ws_url)
        if parsed.scheme != "ws" or parsed.hostname not in ("127.0.0.1", "localhost") or not parsed.port:
            raise ViewerError("本地浏览器调试地址无效。", code="account.browser_cdp_invalid")
        self._sock = socket.create_connection(("127.0.0.1", parsed.port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buffer = bytearray()
        self._next_id = 0
        try:
            self._handshake(parsed)
        except Exception:
            self.close()
            raise

    def _handshake(self, parsed):
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        host = f"127.0.0.1:{parsed.port}"
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(request)
        while b"\r\n\r\n" not in self._buffer:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise OSError("CDP WebSocket handshake closed unexpectedly")
            self._buffer.extend(chunk)
            if len(self._buffer) > 65536:
                raise OSError("CDP WebSocket handshake header too large")
        sep = self._buffer.index(b"\r\n\r\n")
        head = bytes(self._buffer[:sep]).decode("iso-8859-1")
        del self._buffer[:sep + 4]
        lines = head.split("\r\n")
        if not lines or " 101 " not in lines[0]:
            raise OSError("CDP WebSocket upgrade rejected")
        headers = {}
        for line in lines[1:]:
            name, colon, value = line.partition(":")
            if colon:
                headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(hashlib.sha1((key + _WS_MAGIC).encode("ascii")).digest()).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise OSError("CDP WebSocket accept mismatch")

    def _read_exact(self, count: int) -> bytes:
        while len(self._buffer) < count:
            chunk = self._sock.recv(max(4096, count - len(self._buffer)))
            if not chunk:
                raise EOFError("CDP WebSocket closed")
            self._buffer.extend(chunk)
        data = bytes(self._buffer[:count])
        del self._buffer[:count]
        return data

    def _recv_frame(self) -> tuple[bool, int, bytes]:
        first, second = self._read_exact(2)
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        if length > _MAX_WS_FRAME_BYTES:
            raise OSError("CDP WebSocket frame exceeds safety limit")
        mask_key = self._read_exact(4) if masked else None
        payload = self._read_exact(length) if length else b""
        if mask_key is not None:
            payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        return fin, opcode, payload

    def recv_text(self) -> str:
        chunks: list[bytes] = []
        while True:
            fin, opcode, payload = self._recv_frame()
            if opcode == 0x8:  # close
                raise EOFError("CDP WebSocket closed by browser")
            if opcode == 0x9:  # ping
                self._sock.sendall(_encode_ws_frame(0xA, payload))
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x0, 0x1, 0x2):
                chunks.append(payload)
                if fin:
                    return b"".join(chunks).decode("utf-8")

    def call(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        req_id = self._next_id
        body = json.dumps({"id": req_id, "method": method, "params": params or {}}).encode("utf-8")
        self._sock.sendall(_encode_ws_frame(0x1, body))
        while True:
            message = json.loads(self.recv_text())
            if message.get("id") == req_id:
                if "error" in message:
                    raise OSError(f"CDP error: {message['error'].get('message', 'unknown')}")
                return message.get("result") or {}

    def close(self):
        try:
            self._sock.close()
        except OSError:
            pass


def cookies_from_cdp(raw_cookies: list[dict], platform: str) -> requests.cookies.RequestsCookieJar:
    """Convert CDP Storage.getCookies entries into a platform-scoped RequestsCookieJar."""
    domains = COOKIE_DOMAINS[platform]
    now = time.time()
    jar = requests.cookies.RequestsCookieJar()
    for entry in raw_cookies or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        value = entry.get("value")
        domain = entry.get("domain") or ""
        if not isinstance(name, str) or not name or not isinstance(value, str):
            continue
        if not belongs_to(domain, domains):
            continue
        raw_expires = entry.get("expires")
        expires = None
        if isinstance(raw_expires, (int, float)) and raw_expires > 0:
            if raw_expires <= now:
                continue
            expires = int(raw_expires)
        rest = {"HttpOnly": None} if entry.get("httpOnly") else {}
        cookie = requests.cookies.create_cookie(
            name=name,
            value=value,
            domain=domain,
            path=entry.get("path") or "/",
            secure=bool(entry.get("secure")),
            expires=expires,
            rest=rest,
        )
        jar.set_cookie(cookie)
    return jar


def _fetch_cdp_ws_url(port: int) -> str | None:
    opener = build_opener(ProxyHandler({}))
    request = Request(f"http://127.0.0.1:{port}/json/version", headers={"Host": f"127.0.0.1:{port}"})
    try:
        with opener.open(request, timeout=1.5) as response:
            if response.status != 200:
                return None
            payload = json.loads(response.read(65536).decode("utf-8"))
            url = payload.get("webSocketDebuggerUrl")
            if isinstance(url, str) and url.startswith("ws://"):
                parsed = urlparse(url)
                if parsed.hostname in ("127.0.0.1", "localhost") and parsed.port == port:
                    return url
    except Exception:
        return None
    return None


class BrowserLogin:
    """Manages an isolated Edge/Chrome --app login window and extracts platform cookies."""

    def __init__(self, platform: str, *, network_mode: str = "direct",
                 browser_finder=find_chromium_browser,
                 cdp_factory=_CdpClient,
                 ws_url_fetcher=_fetch_cdp_ws_url,
                 popen=subprocess.Popen):
        spec = require_spec(platform)
        if not spec.qr_login or spec.qr_mode != "browser" or not spec.qr_browser_url:
            raise ViewerError(f"{spec.caption}不支持独立窗口扫码登录。", code="account.no_qr", level="WARN")
        self.platform = platform
        self.spec = spec
        self.network_mode = network_mode
        self._browser_finder = browser_finder
        self._cdp_factory = cdp_factory
        self._ws_url_fetcher = ws_url_fetcher
        self._popen = popen
        self.cancelled = threading.Event()
        self.finished = False
        self._temp_dir: Path | None = None
        self._process = None
        self._cdp = None
        self._port: int | None = None

    def start(self) -> None:
        if self.cancelled.is_set():
            return
        browser = self._browser_finder()
        self._port = _reserve_local_port()
        self._temp_dir = Path(tempfile.mkdtemp(prefix="liveviewer-login-"))
        args = [
            str(browser),
            f"--app={self.spec.qr_browser_url}",
            f"--user-data-dir={self._temp_dir}",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={self._port}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--disable-extensions",
            "--disable-background-mode",
            "--window-size=980,740",
        ]
        try:
            self._process = self._popen(args, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self.close()
            raise ViewerError("无法启动独立浏览器窗口，请检查系统浏览器或改用粘贴 Cookie。",
                              code="account.browser_launch_failed") from None
        deadline = time.monotonic() + 12.0
        ws_url = None
        while time.monotonic() < deadline:
            if self.cancelled.is_set():
                return
            ws_url = self._ws_url_fetcher(self._port)
            if ws_url:
                break
            # Windows Edge 的启动进程常以退出码 0 移交子进程；仅非零退出视为启动失败。
            returncode = self._process.poll()
            if returncode not in (None, 0):
                raise ViewerError("独立登录窗口启动失败，请重试或改用粘贴 Cookie。",
                                  code="account.browser_launch_failed", level="WARN")
            if self.cancelled.wait(0.15):
                return
        if not ws_url:
            raise ViewerError("等待独立登录窗口就绪超时，请重试或改用粘贴 Cookie。",
                              code="account.browser_timeout")
        try:
            self._cdp = self._cdp_factory(ws_url, timeout=5.0)
        except Exception:
            raise ViewerError("无法连接本地登录窗口接口，请重试或改用粘贴 Cookie。",
                              code="account.browser_cdp_failed") from None

    def poll(self) -> LoginState:
        if self.cancelled.is_set():
            return LoginState("cancelled")
        if self._cdp is None:
            raise ViewerError("本地登录窗口尚未就绪。", code="account.browser_not_ready")
        try:
            result = self._cdp.call("Storage.getCookies")
        except (EOFError, OSError):
            if self.cancelled.is_set():
                return LoginState("cancelled")
            return LoginState("closed")
        if self.cancelled.is_set():
            return LoginState("cancelled")
        jar = cookies_from_cdp(result.get("cookies") or [], self.platform)
        required = self.spec.qr_credentials
        if any(c.name in required and c.value for c in jar):
            self.finished = True
            return LoginState("success", jar)
        return LoginState("waiting")

    def cancel(self) -> None:
        self.cancelled.set()

    def close(self) -> None:
        cdp, self._cdp = self._cdp, None
        if cdp is not None:
            try:
                cdp.call("Browser.close")
            except Exception:
                pass
            try:
                cdp.close()
            except Exception:
                pass
        proc, self._process = self._process, None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        temp_dir, self._temp_dir = self._temp_dir, None
        if temp_dir is not None and temp_dir.exists():
            for _ in range(10):
                try:
                    shutil.rmtree(temp_dir)
                    break
                except OSError:
                    time.sleep(0.15)
