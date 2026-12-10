#!/usr/bin/env python3
"""vivo-buds-web 帧编解码与页面静态校验（零依赖，python3 标准库）。

覆盖：
  1. GATT 裸帧编码 / 命令匹配（响应 = 请求 | 0x8000）
  2. 已知字节向量逐字节比对（握手、电量、降噪、长按循环、音效、佩戴、多连接、时间应答）
  3. 电量 / 降噪 / 长按循环 / EQ / 佩戴（含过渡态 worn 优先）payload 解析及错误状态拦截
  4. 页面内 Web Bluetooth UUID 必须全小写（Chromium 解析器要求）
  5. 页面引用的命令常量与协议表一致
"""

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
INDEX = ROOT / "index.html"
DIAGNOSE = ROOT / "diagnose.html"
README = ROOT / "README.md"

VIVO = 0x001B
GAIA = 0x000A

CMD = {
    "HANDSHAKE": 0x0300,
    "BATTERY": 0x0207,
    "NOISE_Q": 0x0230, "NOISE_W": 0x0130,
    "CYCLE_Q": 0x0231, "CYCLE_W": 0x0131,
    "EQ_Q": 0x0218, "EQ_W": 0x0118,
    "CODEC_Q": 0x0257, "CODEC_W": 0x0157,
    "SPATIAL_Q": 0x0239, "SPATIAL_W": 0x0139,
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


def gaia_frame(ver, vendor, cmd, payload=b""):
    """RFCOMM Compact GAIA 帧：FF ver flags(00) len vendor(2 BE) cmd(2 BE) payload"""
    p = bytes(payload)
    return bytes([0xFF, ver & 0xFF, 0x00, len(p)]) + frame(vendor, cmd, p)


def parse_gaia_stream(buf):
    """Compact GAIA 流式拆包（对齐 index.html feedGaiaStream）"""
    out, i = [], 0
    while i < len(buf):
        idx = buf.find(b"\xff", i)
        if idx < 0 or idx + 4 > len(buf):
            break
        ver, flags = buf[idx + 1], buf[idx + 2]
        if ver < 1 or ver > 4 or (flags & ~0x03) != 0:
            i = idx + 1
            continue
        ext = bool(flags & 0x02)
        hdr = 5 if ext else 4
        if idx + hdr + 4 > len(buf):
            break
        plen = ((buf[idx + 3] << 8) | buf[idx + 4]) if ext else buf[idx + 3]
        csum = 1 if (flags & 0x01) else 0
        total = hdr + 4 + plen + csum
        if idx + total > len(buf):
            break
        raw = buf[idx:idx + total]
        vendor = (raw[hdr] << 8) | raw[hdr + 1]
        cmd = (raw[hdr + 2] << 8) | raw[hdr + 3]
        out.append((ver, vendor, cmd, raw[hdr + 4:hdr + 4 + plen]))
        i = idx + total
    return out


def parse(b):
    assert len(b) >= 4
    return (b[0] << 8) | b[1], (b[2] << 8) | b[3], b[4:]


def parse_battery(p):
    if len(p) < 5 or p[0] != 0:
        return None
    def pct(v):
        return v if 0 <= v <= 100 else None
    return {
        "l": pct(p[1]), "r": pct(p[2]), "c": pct(p[3]),
        "chg": p[4],
    }


def parse_noise(p):
    if len(p) < 2 or p[0] != 0 or p[1] > 2:
        return None
    return {
        "mode": p[1],
        "anc": p[2] if len(p) > 2 else None,
        "trans": p[3] if len(p) > 3 else None,
    }


def parse_noise_cycle(p):
    if len(p) < 4 or p[0] != 0 or p[1] != 0x05:
        return None
    return {"left": p[2], "right": p[3]}


def parse_eq(p):
    if len(p) < 2 or p[0] != 0:
        return None
    return p[1]


def parse_wear(p):
    if len(p) < 2 or p[0] != 0:
        return None
    f = p[1]
    def one(in_case_bit, worn_bit):
        if f & worn_bit:
            return "worn"
        if f & in_case_bit:
            return "in_case"
        return "removed"
    return {"l": one(0x01, 0x04), "r": one(0x02, 0x08)}


def parse_multi(p):
    if len(p) < 2 or p[0] != 0:
        return None
    out, i = [], 2
    for _ in range(p[1]):
        if i + 11 > len(p):
            return None
        mac = ":".join(f"{b:02X}" for b in p[i:i + 6])
        state = p[i + 9]
        nlen = p[i + 10]
        if i + 11 + nlen > len(p):
            return None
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
    ("长按循环查询", frame(VIVO, CMD["CYCLE_Q"], b"\x05"), "00 1B 02 31 05"),
    ("长按循环设为全三档", frame(VIVO, CMD["CYCLE_W"], bytes([5, 0x0B, 0x0B])), "00 1B 01 31 05 0B 0B"),
    ("大师 Hi-Fi EQ", frame(VIVO, CMD["EQ_W"], b"\x0b"), "00 1B 01 18 0B"),
    ("编解码查询", frame(VIVO, CMD["CODEC_Q"]), "00 1B 02 57"),
    ("编解码设置探测", frame(VIVO, CMD["CODEC_W"], b"\x02"), "00 1B 01 57 02"),
    ("空间音频查询", frame(VIVO, CMD["SPATIAL_Q"]), "00 1B 02 39"),
    ("RFCOMM GAIA v4 握手", gaia_frame(4, GAIA, CMD["HANDSHAKE"]), "FF 04 00 00 00 0A 03 00"),
    ("RFCOMM GAIA v4 电量", gaia_frame(4, VIVO, CMD["BATTERY"]), "FF 04 00 00 00 1B 02 07"),
    ("RFCOMM GAIA v4 降噪", gaia_frame(4, VIVO, CMD["NOISE_W"], bytes([0, 3, 1])), "FF 04 00 03 00 1B 01 30 00 03 01"),
    ("查找耳机响铃", frame(VIVO, CMD["FIND"], b"\x01"), "00 1B 01 20 01"),
    ("佩戴状态查询", frame(VIVO, CMD["WEAR_Q"]), "00 1B 02 0D"),
    ("佩戴检测开关查询", frame(VIVO, CMD["WEAR_SW_Q"]), "00 1B 02 03"),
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
check("电量 85/94/无效", b and b["l"] == 85 and b["r"] == 94 and b["c"] is None, str(b))
check("电量非0状态码拦截", parse_battery(bytes.fromhex("01555EFF00")) is None)

n = parse_noise(bytes.fromhex("00000301"))
check("降噪 模式0 强度3 通透1", n == {"mode": 0, "anc": 3, "trans": 1}, str(n))
check("降噪单字节 ACK 忽略", parse_noise(bytes.fromhex("00")) is None)
check("降噪非0状态码忽略", parse_noise(bytes.fromhex("01020301")) is None)

nc = parse_noise_cycle(bytes.fromhex("00050B0B"))
check("长按循环解析 0x0B/0x0B", nc == {"left": 0x0B, "right": 0x0B}, str(nc))

check("EQ 大师 Hi-Fi 解析", parse_eq(bytes.fromhex("000B")) == 0x0B)
check("EQ 单字节 ACK [00] 不误判为标准档", parse_eq(bytes.fromhex("00")) is None)
check("EQ 非0状态码拦截", parse_eq(bytes.fromhex("0102")) is None)

check("佩戴 0x0C = 双耳佩戴", parse_wear(bytes.fromhex("000C")) == {"l": "worn", "r": "worn"})
check("佩戴 0x03 = 双耳在盒", parse_wear(bytes.fromhex("0003")) == {"l": "in_case", "r": "in_case"})
check("佩戴 0x00 = 双耳摘下", parse_wear(bytes.fromhex("0000")) == {"l": "removed", "r": "removed"})
check("佩戴 0x05 过渡态同置位时 worn 优先于 in_case", parse_wear(bytes.fromhex("0005")) == {"l": "worn", "r": "removed"})
check("佩戴非0状态码拦截", parse_wear(bytes.fromhex("020C")) is None)

raw = bytes.fromhex("0002"
                    "AABBCC445566" "38010C" "02" "05") + b"Mac-1" + \
      bytes.fromhex("DDEEFF778899" "5A020C" "00" "03") + b"PC2"
ml = parse_multi(raw)
check("多连接 2 台", ml and len(ml) == 2, str(ml))
check("多连接 MAC/状态", ml[0][0] == "AA:BB:CC:44:55:66" and ml[0][1] == 2, str(ml))
check("多连接 UTF-8 名称", ml[1][2] == "PC2" and ml[1][1] == 0, str(ml))

ts = frame(VIVO, CMD["TIME_RSP"], bytes([20, 26, 8, 6, 11, 12, 29]))
v, c, p = parse(ts)
check("时间帧往返", v == VIVO and c == 0x0509 and p[0] * 100 + p[1] == 2026 and p[6] == 29, p.hex(" "))

# RFCOMM 粘包与前导噪声过滤校验
stream = b"\x00\x11" + gaia_frame(4, GAIA, 0x8300, b"\x00\x03\x03\x01") + gaia_frame(4, VIVO, 0x8207, bytes.fromhex("00555EFF00"))
parsed_stream = parse_gaia_stream(stream)
check("RFCOMM 流式粘包拆包 2 帧", len(parsed_stream) == 2 and parsed_stream[0][2] == 0x8300 and parsed_stream[1][2] == 0x8207, str(parsed_stream))

# ---------- 4. 页面静态校验 ----------
html = INDEX.read_text(encoding="utf-8")
diag_html = DIAGNOSE.read_text(encoding="utf-8")

uuids = set(re.findall(r"['\"]([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})['\"]", html))
diag_uuids = set(re.findall(r"['\"]([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})['\"]", diag_html))
check("页面里存在 UUID 常量", len(uuids) >= 4, str(uuids))
for u in uuids | diag_uuids:
    check(f"UUID 全小写 {u}", u == u.lower(), "Chromium 会抛 Invalid UUID")

for key in ("SVC", "CH_W", "CH_N", "RFCOMM_SVC"):
    check(f"常量 {key} 存在", f"const {key}" in html)
check("服务 UUID 正确", "00001100-d102-11e1-9b23-00025b00a5a5" in html)
check("写特征 UUID 正确", "00001101-d102-11e1-9b23-00025b00a5a5" in html)
check("通知特征 UUID 正确", "00001102-d102-11e1-9b23-00025b00a5a5" in html)
check("RFCOMM UUID 正确", "00000837-d102-11e1-9b23-00025b00a5a5" in html and "00000837-d102-11e1-9b23-00025b00a5a5" in diag_html)

page_cmds = dict(re.findall(r"([A-Z_]+):\s*0x([0-9A-Fa-f]{4})", html))
for key, value in CMD.items():
    check(f"页面 CMD.{key} == {value:#06x}",
          key in page_cmds and int(page_cmds[key], 16) == value,
          f"page={page_cmds.get(key)}")

check("没有误用 0x0131 切当前降噪", "NOISE_W: 0x0131" not in html and "CMD.NOISE_W, [0x05" not in html)
check("佩戴解析先判 worn 再判 inBox", "if (worn)" in html and html.index("if (worn)") < html.index("else if (inBox)"))
check("佩戴检测开关在佩戴卡片内（非音效卡）",
      html.index("佩戴状态与检测") < html.index("id=\"swWear\"") < html.index("多设备连接"))
check("包含安全上下文预检", "isSecureContext" in html)
check("包含 writeWithoutResponse 分支", "writeValueWithoutResponse" in html)
check("包含 Web Serial RFCOMM 支持", "allowedBluetoothServiceClassIds" in html and "feedGaiaStream" in html)
check("包含 LHDC/LDAC/AAC/SBC 切换面板", all(x in html for x in ('data-codec="lhdc"', 'data-codec="ldac"', 'data-codec="aac"', 'data-codec="sbc"')))
check("编解码实测映射已写入",
      all(x in html for x in ('value="00 04 00"', 'value="00 03 00"', 'value="00 05 00"')))
check("编解码按 codec 字节匹配（兼容 00 XX 00 / XX）", "function codecToken" in html)

# 机型能力矩阵：TWS 4 / TWS 5 按型号串分流
check("包含机型档案表", all(x in html for x in ("DEVICE_PROFILES", "DPD2523", "DPD2430", "profileForModel", "applyCapabilities")))
check("TWS 4 无大师 Hi-Fi 档位", "eqMaster: false" in html)
check("TWS 4 隐藏空间音频与多连接开关", "spatial: false" in html and "multiSwitch: false" in html)
_boot_at = html.index("async function bootstrap")
_boot = html[_boot_at:_boot_at + 4000]
check("型号查询先于能力判定",
      _boot.index("CMD.MODEL, [], 1500") < _boot.index("const caps = S.profile ? S.profile.caps : DEFAULT_CAPS"))

# ---------- 5. README 一致性 ----------
readme = README.read_text(encoding="utf-8")
for token in ["00001100-d102-11e1-9b23-00025b00a5a5", "00000837-d102-11e1-9b23-00025b00a5a5", "0x0B", "0x0130", "0x0131", "0x020D", "0x014A", "0x0157"]:
    check(f"README 含 {token}", token in readme)

if failures:
    print(f"✗ {len(failures)}/{checks} 项失败\n")
    for f in failures:
        print("  -", f)
    sys.exit(1)

print(f"✓ 全部 {checks} 项通过")
print(f"  帧向量 {len(vectors)} 条 · 页面 UUID {len(uuids)} 个 · 命令常量 {len(page_cmds)} 个")
