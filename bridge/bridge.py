#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""vivo TWS 本地 RFCOMM 桥（纯标准库，零依赖）

背景：Chrome 117+ 的 Web Serial 理论上支持自定义 RFCOMM 服务，但在部分
Windows 机器上枚举不到 vivo 的 00000837 服务（选择框显示「找不到任何兼容设备」），
而系统映射出来的 COM 口只是标准 SPP（0x1101），GAIA 命令发给它永远没回包。

本桥直接走 Winsock AF_BTH / BTHPROTO_RFCOMM，连到已配对耳机的 00000837 服务，
再把字节流转发到网页的 WebSocket（同源 /ws）。同时它自己把仓库页面托管在
http://127.0.0.1:8765/ ，避免混合内容与私有网络权限的麻烦。

用法：
    python bridge.py                     # 自动选已配对、名字含 vivo/iQOO 的设备
    python bridge.py --mac D8:4A:83:D5:1F:AB
    python bridge.py --port 8766 --listen 127.0.0.1
然后浏览器打开 http://127.0.0.1:8765/
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import json
import os
import socket
import struct
import sys
import threading
import time
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

try:
    import winreg
except ImportError:  # 非 Windows 直接退出
    winreg = None

AF_BTH = 32
BTHPROTO_RFCOMM = 3
DEFAULT_SERVICE = "00000837-d102-11e1-9b23-00025b00a5a5"
ONLINE_CONSOLE = "https://ikunattackerz.uk/vivo-buds-web/"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
if getattr(sys, "frozen", False):
    # PyInstaller 打包后 __file__ 在临时解包目录，必须用 exe 所在目录
    _HERE = os.path.dirname(os.path.abspath(sys.executable))
else:
    _HERE = os.path.dirname(os.path.abspath(__file__))
_PARENT = os.path.dirname(_HERE)
# 仓库布局：bridge/bridge.py，页面在上一级；安装布局：页面与 bridge.py / exe 平铺。
ROOT_DIR = _PARENT if os.path.exists(os.path.join(_PARENT, "index.html")) else _HERE

# Winsock 句柄在 64 位下是 UINT_PTR，必须声明类型，否则会被 c_int 截断
_ws2 = ctypes.windll.ws2_32
_ws2.socket.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
_ws2.socket.restype = ctypes.c_size_t
_ws2.connect.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int]
_ws2.connect.restype = ctypes.c_int
_ws2.recv.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
_ws2.recv.restype = ctypes.c_int
_ws2.send.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
_ws2.send.restype = ctypes.c_int
_ws2.closesocket.argtypes = [ctypes.c_size_t]
_ws2.closesocket.restype = ctypes.c_int
_ws2.WSAGetLastError.restype = ctypes.c_int

WSAETIMEDOUT = 10060
WSAEWOULDBLOCK = 10035

# ---------------------------------------------------------------- RFCOMM ----

class SOCKADDR_BTH(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("addressFamily", ctypes.c_ushort),
        ("btAddr", ctypes.c_uint64),
        ("serviceClassId", ctypes.c_byte * 16),
        ("port", ctypes.c_uint32),
    ]


def uuid_to_bytes_le(u: str) -> bytes:
    parts = u.replace("-", "")
    d1, d2, d3 = int(parts[0:8], 16), int(parts[8:12], 16), int(parts[12:16], 16)
    d4 = bytes.fromhex(parts[16:32])
    return struct.pack("<IHH", d1, d2, d3) + d4


def normalize_mac(text: str) -> int:
    clean = text.replace(":", "").replace("-", "").replace(" ", "").upper()
    if len(clean) != 12:
        raise ValueError("MAC 格式应为 D8:4A:83:D5:1F:AB 或 D84A83D51FAB")
    return int(clean, 16)


def paired_devices() -> list[tuple[int, str]]:
    """返回 [(addr, name)]，名称来自 BTHPORT 注册表。"""
    if winreg is None:
        return []
    out = []
    base = r"SYSTEM\CurrentControlSet\Services\BTHPORT\Parameters\Devices"
    try:
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base)
    except OSError:
        return out
    with key:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(key, i)
            except OSError:
                break
            i += 1
            try:
                addr = int(sub, 16)
            except ValueError:
                continue
            name = ""
            try:
                with winreg.OpenKey(key, sub) as sk:
                    raw, _ = winreg.QueryValueEx(sk, "Name")
                    name = bytes(raw).split(b"\x00", 1)[0].decode("utf-8", "ignore")
            except OSError:
                pass
            out.append((addr, name))
    return out


def pick_mac(explicit: str | None) -> tuple[int, str]:
    if explicit:
        return normalize_mac(explicit), explicit
    devices = paired_devices()
    hits = [(a, n) for a, n in devices if any(k in n.lower() for k in ("vivo", "iqoo"))]
    if len(hits) == 1:
        return hits[0]
    if hits:
        # 多台时优先名称里带 TWS 的
        hits.sort(key=lambda x: ("tws" not in x[1].lower(), x[1]))
        return hits[0]
    if len(devices) == 1:
        return devices[0]
    raise RuntimeError("找不到已配对的 vivo / iQOO 耳机，请用 --mac 指定蓝牙地址")


def rfcomm_connect(addr: int, uuid_str: str, timeout_s: float = 6.0) -> int:
    wsa = (ctypes.c_byte * 512)()
    rc = _ws2.WSAStartup(0x0202, wsa)
    if rc != 0:
        raise OSError(f"WSAStartup 失败（{rc}）")

    sock = _ws2.socket(AF_BTH, 1, BTHPROTO_RFCOMM)
    if not sock or sock == ctypes.c_size_t(-1).value:
        raise OSError(f"RFCOMM socket 创建失败（WSA {_ws2.WSAGetLastError()}）")

    # 连接/读超时：SO_SNDTIMEO/SO_RCVTIMEO 对 RFCOMM connect 不一定生效，做兜底
    tv = struct.pack("<I", int(timeout_s * 1000))
    _ws2.setsockopt(sock, 0xFFFF, 0x1005, tv, 4)

    sa = SOCKADDR_BTH()
    sa.addressFamily = AF_BTH
    sa.btAddr = addr
    sa.port = 0
    ub = uuid_to_bytes_le(uuid_str)
    for i in range(16):
        sa.serviceClassId[i] = ub[i] if ub[i] < 128 else ub[i] - 256

    result = {"rc": -1, "err": 0}

    def _connect():
        result["rc"] = _ws2.connect(sock, ctypes.byref(sa), ctypes.sizeof(sa))
        result["err"] = _ws2.WSAGetLastError() if result["rc"] != 0 else 0

    t = threading.Thread(target=_connect, daemon=True)
    t.start()
    t.join(timeout_s)
    if t.is_alive() or result["rc"] != 0:
        _ws2.closesocket(sock)
        raise OSError(
            "RFCOMM 连接失败：耳机未开机 / 未与这台电脑配对 / 通道被手机 App 占用"
            + (f"（WSA {result['err']}）" if result["err"] else "（超时）")
        )
    _ws2.setsockopt(sock, 0xFFFF, 0x1006, struct.pack("<I", 500), 4)  # 读超时
    return sock


def rf_recv(sock: int, n: int = 4096) -> bytes | None:
    """返回数据；None = 暂时没数据（超时）；b'' = 对端关闭。"""
    buf = ctypes.create_string_buffer(n)
    r = _ws2.recv(sock, buf, n, 0)
    if r > 0:
        return buf.raw[:r]
    if r == 0:
        return b""
    err = _ws2.WSAGetLastError()
    if err in (WSAETIMEDOUT, WSAEWOULDBLOCK):
        return None
    raise OSError(f"RFCOMM recv 失败（WSA {err}）")


def rf_sendall(sock: int, data: bytes) -> None:
    off = 0
    while off < len(data):
        chunk = data[off:]
        buf = ctypes.create_string_buffer(chunk, len(chunk))
        r = _ws2.send(sock, buf, len(chunk), 0)
        if r <= 0:
            err = _ws2.WSAGetLastError()
            if err in (WSAETIMEDOUT, WSAEWOULDBLOCK):
                continue
            raise OSError(f"RFCOMM send 失败（WSA {err}）")
        off += r


def rf_close(sock: int) -> None:
    try:
        _ws2.closesocket(sock)
    except OSError:
        pass


# ------------------------------------------------------------ WebSocket ----

def ws_send(sock: socket.socket, opcode: int, payload: bytes, lock: threading.Lock) -> None:
    n = len(payload)
    head = bytearray([0x80 | opcode])
    if n < 126:
        head.append(n)
    elif n < 65536:
        head.append(126)
        head += struct.pack(">H", n)
    else:
        head.append(127)
        head += struct.pack(">Q", n)
    with lock:
        sock.sendall(bytes(head) + payload)


def _read_exact(f, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = f.read(n - len(buf))
        if not chunk:
            raise ConnectionError("WebSocket 连接已断开")
        buf += chunk
    return buf


def ws_recv(f) -> tuple[int, bytes] | None:
    b1 = f.read(1)
    if not b1:
        return None
    op = b1[0] & 0x0F
    b2 = f.read(1)[0]
    masked = bool(b2 & 0x80)
    n = b2 & 0x7F
    if n == 126:
        n = struct.unpack(">H", _read_exact(f, 2))[0]
    elif n == 127:
        n = struct.unpack(">Q", _read_exact(f, 8))[0]
    if n > 8 * 1024 * 1024:
        raise ConnectionError("WebSocket 帧过大")
    mask = _read_exact(f, 4) if masked else None
    data = _read_exact(f, n) if n else b""
    if mask:
        data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
    return op, data


# ---------------------------------------------------------------- 日志 -------

class _Tee:
    """同时写控制台与日志文件；pythonw 下控制台流是 None，自动跳过。"""

    def __init__(self, *streams):
        self._streams = [s for s in streams if s is not None]

    def write(self, data):
        for stream in self._streams:
            try:
                stream.write(data)
            except Exception:  # noqa: BLE001
                pass
        return len(data)

    def flush(self):
        for stream in self._streams:
            try:
                stream.flush()
            except Exception:  # noqa: BLE001
                pass


def setup_log(path: str | None) -> None:
    """后台运行时（pythonw）没有控制台，日志必须落文件。"""
    target = path
    if not target and (sys.stdout is None or sys.stderr is None):
        target = os.path.join(_HERE, "bridge.log")
    if not target:
        return
    try:
        if os.path.exists(target) and os.path.getsize(target) > 2 * 1024 * 1024:
            try:
                os.replace(target, target + ".1")
            except OSError:
                pass
        log = open(target, "a", encoding="utf-8", buffering=1)
    except OSError:
        return
    if path:
        sys.stdout = _Tee(sys.stdout, log)
        sys.stderr = _Tee(sys.stderr, log)
    else:
        sys.stdout = log
        sys.stderr = log


def stop_running(port: int) -> int:
    """通过 /bridge/health 找到 PID 并停止（后台运行时没有窗口可关）。"""
    url = f"http://127.0.0.1:{port}/bridge/health"
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            data = json.load(resp)
    except Exception:  # noqa: BLE001
        print("桥没有在运行。")
        return 0
    if not isinstance(data, dict) or "service" not in data or not data.get("pid"):
        print("8765 端口上的不是本桥（health 字段不匹配），不处理。")
        return 1
    pid = int(data["pid"])
    try:
        os.kill(pid, 15)
    except OSError as exc:
        print(f"停止失败（PID {pid}）：{exc}")
        return 1
    print(f"已停止桥进程 PID {pid}。")
    return 0


# -------------------------------------------------------- 单实例（Windows） ----

_MUTEX_HANDLE = None


def single_instance_guard(port: int) -> bool:
    """同一端口只允许一个桥实例：自启 + 手动双击会撞端口，Windows 的
    SO_REUSEADDR 还允许两个进程同时监听，必须用命名互斥量兜住。"""
    global _MUTEX_HANDLE
    if os.name != "nt":
        return True
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.CreateMutexW(None, False, f"Local\\vivo-buds-bridge-{port}")
    if not handle:
        return True
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return False
    _MUTEX_HANDLE = handle
    return True


# ---------------------------------------------------------------- HTTP ------

class BridgeHandler(SimpleHTTPRequestHandler):
    server_version = "vivo-bridge/1.0"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT_DIR, **kwargs)

    def log_message(self, fmt, *args):  # 减少噪音
        if "/ws" not in (args[0] if args else ""):
            sys.stderr.write("[http] " + (fmt % args) + "\n")

    def end_headers(self):
        if self.path.split("?")[0].endswith((".html", "/")):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _json(self, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/bridge/health":
            self._json({
                "ok": True,
                "mac": STATE["mac"],
                "service": STATE["service"],
                "pid": os.getpid(),
            })
            return
        if path == "/ws":
            if self.headers.get("Upgrade", "").lower() != "websocket":
                self.send_error(400, "WebSocket only")
                return
            self._handle_ws()
            return
        # 安装包不再自带页面：根路径直接跳转线上控制台
        if path in ("/", "/index.html") and not os.path.exists(os.path.join(ROOT_DIR, "index.html")):
            self.send_response(302)
            self.send_header("Location", ONLINE_CONSOLE)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        super().do_GET()

    def _handle_ws(self):
        key = self.headers.get("Sec-WebSocket-Key", "")
        if not key:
            self.send_error(400, "missing Sec-WebSocket-Key")
            return
        accept = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.close_connection = True

        sock = self.connection
        sock.settimeout(None)
        lock = threading.Lock()

        def send_json(obj):
            ws_send(sock, 0x1, json.dumps(obj, ensure_ascii=False).encode("utf-8"), lock)

        # 开机自启时可能还没配对耳机：先把页面服务起来，等用户配对后再连
        if not STATE["addr"]:
            send_json({"type": "error",
                       "message": "没有找到已配对的 vivo / iQOO 耳机。请先在 Windows 蓝牙设置里配对，再点「本地桥连接」。"})
            try:
                ws_send(sock, 0x8, b"", lock)
            except OSError:
                pass
            return

        # 耳机端 RFCOMM 是单槽，上一连接释放可能要几秒：先连上再告诉网页 ready，
        # 避免网页的 0x0300 握手抢在 RFCOMM 建立之前超时。
        send_json({"type": "status", "state": "connecting", "message": "正在连接耳机 RFCOMM…"})
        rf = None
        last_exc = None
        attempts = 4
        for attempt in range(1, attempts + 1):
            try:
                rf = rfcomm_connect(STATE["addr"], STATE["service"])
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                sys.stderr.write(f"[rf] 第 {attempt}/{attempts} 次连接失败：{exc}\n")
                if attempt < attempts:
                    send_json({"type": "status", "state": "retry",
                               "message": f"耳机通道暂时没响应，3 秒后重试（{attempt}/{attempts - 1}）…"})
                    time.sleep(3)

        if rf is None:
            send_json({"type": "error", "message": str(last_exc)})
            try:
                ws_send(sock, 0x8, b"", lock)
            except OSError:
                pass
            return

        send_json({"type": "status", "state": "ready"})
        sys.stderr.write(f"[ws] RFCOMM 已连接 {STATE['mac']} / {STATE['service']}\n")
        stop = threading.Event()

        def pump_rf_to_ws():
            while not stop.is_set():
                try:
                    data = rf_recv(rf)
                except OSError:
                    break
                if data is None:
                    continue
                if not data:
                    break
                try:
                    ws_send(sock, 0x2, data, lock)
                except OSError:
                    break
            stop.set()

        threading.Thread(target=pump_rf_to_ws, daemon=True).start()

        try:
            while not stop.is_set():
                frame = ws_recv(self.rfile)
                if frame is None:
                    break
                op, data = frame
                if op == 0x8:          # close
                    break
                if op == 0x9:          # ping
                    ws_send(sock, 0xA, data, lock)
                    continue
                if op == 0xA:          # pong
                    continue
                if op in (0x1, 0x2) and data:
                    try:
                        rf_sendall(rf, data)
                    except OSError as exc:
                        sys.stderr.write(f"[rf] 发送失败：{exc}\n")
                        break
        except (ConnectionError, OSError):
            pass
        finally:
            stop.set()
            rf_close(rf)
            try:
                ws_send(sock, 0x8, b"", lock)
            except OSError:
                pass
            sys.stderr.write("[ws] 连接结束\n")


def make_server(listen: str, port: int):
    httpd = ThreadingHTTPServer((listen, port), BridgeHandler)
    httpd.daemon_threads = True
    return httpd


STATE = {"mac": "", "addr": 0, "service": DEFAULT_SERVICE}


def main() -> int:
    ap = argparse.ArgumentParser(description="vivo TWS 本地 RFCOMM 桥")
    ap.add_argument("--mac", help="耳机蓝牙地址，如 D8:4A:83:D5:1F:AB（默认自动找已配对的 vivo/iQOO）")
    ap.add_argument("--listen", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    ap.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    ap.add_argument("--service", default=DEFAULT_SERVICE, help="RFCOMM 服务 UUID")
    ap.add_argument("--log-file", help="日志文件（后台/开机自启用）")
    ap.add_argument("--stop", action="store_true", help="停止已在运行的桥")
    args = ap.parse_args()

    if args.stop:
        return stop_running(args.port)

    setup_log(args.log_file)

    if os.name != "nt":
        print("这个桥依赖 Windows 的 AF_BTH RFCOMM，只能在 Windows 上跑。", file=sys.stderr)
        return 2

    if not single_instance_guard(args.port):
        print(f"桥已经在运行（端口 {args.port}），直接打开 http://127.0.0.1:{args.port}/ 即可。",
              file=sys.stderr)
        return 0

    addr, label = 0, ""
    try:
        addr, label = pick_mac(args.mac)
    except RuntimeError as exc:
        # 自启场景：登录时耳机可能还没配对/开机，桥仍要提供页面，配对后重连即可
        print(f"[!] {exc}（桥仍会启动，配对耳机后重新点「本地桥连接」）", file=sys.stderr)

    mac = ":".join(f"{(addr >> (8 * (5 - i))) & 0xFF:02X}" for i in range(6)) if addr else ""
    STATE.update(mac=mac, addr=addr, service=args.service)

    try:
        httpd = make_server(args.listen, args.port)
    except OSError as exc:
        print(f"端口 {args.port} 已被占用：{exc}（可能桥已经在运行，直接打开 http://127.0.0.1:{args.port}/ 即可）",
              file=sys.stderr)
        return 0

    print("vivo TWS 本地桥已启动")
    print(f"  耳机：{mac or '（未配对，配对后重连）'}  {label if label and label != args.mac else ''}")
    print(f"  服务：{args.service}")
    print(f"  页面：http://{args.listen}:{args.port}/")
    print("  Ctrl+C 退出；后台实例用 --stop 停止")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
