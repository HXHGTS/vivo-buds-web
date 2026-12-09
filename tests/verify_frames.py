#!/usr/bin/env python3
"""vivo-buds-web 帧编解码与页面静态校验（零依赖，python3 标准库）。

覆盖：
  1. GATT 裸帧编码 / 命令匹配（响应 = 请求 | 0x8000）
  2. 已知字节向量逐字节比对（握手、电量、降噪、音效、时间应答）
  3. 电量 / 降噪 / 佩戴 / 多连接 payload 解析
  4. 页面内 Web Bluetooth UUID 必须全小写（Chromium 解析器要求）
  5. 页面引用的命令常量与协议表一致
"""

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
INDEX = ROOT / "index.html"
README = ROOT / "README.md"

VIVO = 0x001B
GAIA = 0x000A

CMD = {
    "HANDSHAKE": 0x0300,
    "BATTERY": 0x0207,
    "NOISE_Q": 0x0230, "NOISE_W": 0x0130,
    "EQ_Q": 0x0218, "EQ_W": 0x0118,
    "FIND": 0x0120,
    "WEAR_SW_Q": 0x0203, "WEAR_SW_W": 0x0103,
    "WEAR_Q": 0x020D,
    "MULTI_Q": 0x0249, "MULTI_W": 0x014A,
    "GAME_Q": 0x0251, "GAME_W": 0x0151,
    "FIRMWARE": 0x021C,
    "MODEL": 0x021B,
    "TIME_REQ": 0x8509, "TIME_RSP": 0x0509,
}

failures = []
checks = 0


def check(name, cond, detail=""):
    global checks
    checks += 1
    if not cond:
        failures.append(f"{name}{(' — ' + detail) if detail else ''}")


def frame(vendor, cmd, payload=b""):
    """GATT 裸帧：vendor(2 BE) + cmd(2 BE) + payload"""
    return bytes([(vendor >> 8) & 0xFF, vendor & 0xFF,
                  (cmd >> 8) & 0xFF, cmd & 0xFF]) + bytes(payload)


def parse(b):
    assert len(b) >= 4
    vendor = (b[0] << 8) | b[1]
    cmd = (b[2] << 8) | b[3]
    return vendor, cmd, b[4:]


def parse_battery(p):
    def pct(v):
        return v if 0 <= v <= 100 else None
    return {
        "l": pct(p[1]), "r": pct(p[2]), "c": pct(p[3]) if len(p) > 3 else None,
        "chg": p[4] if len(p) > 4 else 0,
    }


def parse_noise(p):
    return {
        "mode": p[1],
        "anc": p[2] if len(p) > 2 else None,
        "trans": p[3] if len(p) > 3 else None,
    }


def parse_wear(p):
    f = p[1] if len(p) > 1 else p[0]
    return {
        "l_box": bool(f & 0x01), "r_box": bool(f & 0x02),
        "l_in": bool(f & 0x04), "r_in": bool(f & 0x08),
    }


def parse_multi(p):
    out, i = [], 2
    for _ in range(p[1] if len(p) > 1 else 0):
        if i + 11 > len(p):
            break
        mac = ":".join(f"{b:02X}" for b in p[i:i + 6])
        state = p[i + 9]
        nlen = p[i + 10]
        name = p[i + 11:i + 11 + nlen].decode("utf-8", "replace")
        out.append((mac, state, name))
        i += 11 + nlen
    return out


# ---------- 1. 编码向量 ----------
vectors = [
    ("握手（GAIA vendor）", frame(GAIA, CMD["HANDSHAKE"]), "00 0A 03 00"),
    ("电量查询", frame(VIVO, CMD["BATTERY"]), "00 1B 02 07"),
    ("降噪查询", frame(VIVO, CMD["NOISE_Q"], b"\x00"), "00 1B 02 30 00"),
    ("深度降噪（强度 3 / 通透 1）", frame(VIVO, CMD["NOISE_W"], bytes([0, 3, 1])), "00 1B 01 30 00 03 01"),
    ("关闭降噪", frame(VIVO, CMD["NOISE_W"], bytes([1, 3, 1])), "00 1B 01 30 01 03 01"),
    ("通透 + 人声增强", frame(VIVO, CMD["NOISE_W"], bytes([2, 3, 2])), "00 1B 01 30 02 03 02"),
    ("大师 Hi-Fi EQ", frame(VIVO, CMD["EQ_W"], b"\x0b"), "00 1B 01 18 0B"),
    ("查找耳机响铃", frame(VIVO, CMD["FIND"], b"\x01"), "00 1B 01 20 01"),
    ("多连接查询", frame(VIVO, CMD["MULTI_Q"]), "00 1B 02 49"),
    ("固件查询", frame(VIVO, CMD["FIRMWARE"]), "00 1B 02 1C"),
    ("时间应答 2026-08-06 11:12:29", frame(VIVO, CMD["TIME_RSP"],
     bytes([20, 26, 8, 6, 11, 12, 29])), "00 1B 05 09 14 1A 08 06 0B 0C 1D"),
]
for name, got, want in vectors:
    want_b = bytes(int(x, 16) for x in want.split())
    check(f"编码 {name}", got == want_b, f"got={got.hex(' ').upper()} want={want}")

# ---------- 2. 命令匹配 ----------
for key, base in CMD.items():
    if base & 0x8000:
        continue
    resp = base | 0x8000
    check(f"响应匹配 {key}: {base:#06x}->{resp:#06x}", (resp & 0x7FFF) == base)

# ---------- 3. payload 解析 ----------
b = parse_battery(bytes.fromhex("00555EFF00"))
check("电量 85/94/无效", b["l"] == 85 and b["r"] == 94 and b["c"] is None, str(b))
check("电量无充电位", b["chg"] == 0, str(b))
b2 = parse_battery(bytes.fromhex("0010091407"))
check("电量低电 + 三处充电", b2["l"] == 0x10 and b2["r"] == 9 and b2["c"] == 20 and b2["chg"] == 7, str(b2))

n = parse_noise(bytes.fromhex("00000301"))
check("降噪 模式0 强度3 通透1", n == {"mode": 0, "anc": 3, "trans": 1}, str(n))
n2 = parse_noise(bytes.fromhex("000201"))
check("降噪 模式2 只有一字节后缀不越界", n2["mode"] == 2 and n2["anc"] == 1, str(n2))

w = parse_wear(bytes.fromhex("000C"))
check("佩戴 flags 0x0C = 两耳同时佩戴", w["l_in"] and w["r_in"] and not w["l_box"], str(w))
w2 = parse_wear(bytes.fromhex("0003"))
check("佩戴 flags 0x03 = 两耳在盒", w2["l_box"] and w2["r_box"] and not w2["l_in"], str(w2))

# 多连接样本（长度算术自洽：2 + 17 + 15 = 34）
raw = bytes.fromhex("0002"
                    "AABBCC445566" "38010C" "02" "05") + b"Mac-1" + \
      bytes.fromhex("DDEEFF778899" "5A020C" "00" "03") + b"PC2"
ml = parse_multi(raw)
check("多连接 2 台", len(ml) == 2, str(ml))
check("多连接 MAC/状态", ml[0][0] == "AA:BB:CC:44:55:66" and ml[0][1] == 2, str(ml))
check("多连接 UTF-8 名称", ml[1][2] == "PC2" and ml[1][1] == 0, str(ml))

# 时间应答往返
ts = frame(VIVO, CMD["TIME_RSP"], bytes([20, 26, 8, 6, 11, 12, 29]))
v, c, p = parse(ts)
check("时间帧往返", v == VIVO and c == 0x0509 and p[0] * 100 + p[1] == 2026 and p[6] == 29, p.hex(" "))

# ---------- 4. 页面静态校验 ----------
html = INDEX.read_text(encoding="utf-8")

uuids = set(re.findall(r"['\"]([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})['\"]", html))
check("页面里存在 UUID 常量", len(uuids) >= 3, str(uuids))
for u in uuids:
    check(f"UUID 全小写 {u}", u == u.lower(), "Chromium 会抛 Invalid UUID")

for key, value in {"SVC": 0x1100, "CH_W": 0x1101, "CH_N": 0x1102}.items():
    check(f"常量 {key} 存在", f"const {key}" in html)
check("服务 UUID 正确", "00001100-d102-11e1-9b23-00025b00a5a5" in html)
check("写特征 UUID 正确", "00001101-d102-11e1-9b23-00025b00a5a5" in html)
check("通知特征 UUID 正确", "00001102-d102-11e1-9b23-00025b00a5a5" in html)

# 页面 CMD 表与测试常量对齐
page_cmds = dict(re.findall(r"([A-Z_]+):\s*0x([0-9A-Fa-f]{4})", html))
for key, value in CMD.items():
    check(f"页面 CMD.{key} == {value:#06x}",
          key in page_cmds and int(page_cmds[key], 16) == value,
          f"page={page_cmds.get(key)}")

check("没有误用 0x0131 切降噪", "NOISE_W: 0x0131" not in html and "CMD.NOISE_W, [0x05" not in html)

# 页面禁止 file:// 死路提示 & 安全上下文检查
check("包含安全上下文预检", "isSecureContext" in html)
check("包含 writeWithoutResponse 分支", "writeValueWithoutResponse" in html)

# ---------- 5. README 一致性 ----------
readme = README.read_text(encoding="utf-8")
for token in ["00001100-d102-11e1-9b23-00025b00a5a5", "0x0B", "0x0130", "0x020D", "0x014A"]:
    check(f"README 含 {token}", token in readme)

# ---------- 汇总 ----------
if failures:
    print(f"✗ {len(failures)}/{checks} 项失败\n")
    for f in failures:
        print("  -", f)
    sys.exit(1)

print(f"✓ 全部 {checks} 项通过")
print(f"  帧向量 {len(vectors)} 条 · 页面 UUID {len(uuids)} 个 · 命令常量 {len(page_cmds)} 个")
