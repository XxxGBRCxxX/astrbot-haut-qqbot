"""二维码生成 + PNG 输出（纯标准库，2026-10-23）。

为什么自己写：B 站登录要的是**扫码**，而 AstrBot 服务器上通常既没有 `qrcode` 也没有 `segno`，
PIL 也不一定有。为了「装上插件就能用」，这里把 QR 编码（字节模式、纠错等级 M、
版本 1–10 自动选）和 PNG 写出（zlib + struct）都自己实现，零第三方依赖。

实现要点（照着 ISO/IEC 18004 来的）：
  · 数据按字节模式写位流，末尾补 0xEC/0x11 填充；
  · 按版本与纠错等级分块、算 Reed-Solomon 纠错码字、交织；
  · 画功能图案（定位/分隔/定时/校正/暗模块）、格式信息（BCH）、版本信息（版本 ≥7）；
  · 依次试 8 种掩码，按四条罚分规则取最小，回填格式信息的掩码位。

对外只有两个函数：`make_qr(text)` → 布尔矩阵；`write_png(matrix, path)` → 生成 PNG。
"""

from __future__ import annotations

import struct
import zlib

# ── 容量表：每个版本每个纠错等级的 (块数, 每块数据码字, 每块纠错码字) ──
# 只列纠错等级 M（B 站二维码够用），版本 1–10；版本 11+ 很少见，遇到就报错而不是硬编码错。
_M_BLOCKS = {
    # 纠错等级 M 的分组表：(每块纠错码字数, [(块数, 每块数据码字数), ...])
    # v8 起同一版本内会有两种块长（38/39、36/37、43/44），旧实现只写了一组，
    # 版本和能力都算错 —— 二维码"看起来对、扫不出"就是这么来的。
    1: (10, [(1, 16)]),
    2: (16, [(1, 28)]),
    3: (26, [(1, 44)]),
    4: (18, [(2, 32)]),
    5: (24, [(2, 43)]),
    6: (16, [(4, 27)]),
    7: (18, [(4, 31)]),
    8: (22, [(2, 38), (2, 39)]),
    9: (22, [(3, 36), (2, 37)]),
    10: (26, [(4, 43), (1, 44)]),
}

_ALIGN = {
    1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34],
    7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50],
}

# 格式信息里纠错等级 M 的两位标识
_EC_M_BITS = 0b00

_FORMAT_MASK = 0b101010000010010


def _data_blocks(version: int):
    """回 [(数据码字数), ...]（按块展开）与每块纠错码字数。"""
    ec_cw, groups = _M_BLOCKS[version]
    sizes = []
    for count, data_cw in groups:
        sizes.extend([data_cw] * count)
    return sizes, ec_cw


def _data_capacity(version: int) -> int:
    sizes, _ec = _data_blocks(version)
    return sum(sizes) * 8


def _rs_ec(data: bytes, ec_len: int):
    """Reed-Solomon 纠错码字（GF(256)，本原多项式 0x11D）。"""
    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]

    gen = [1]
    for i in range(ec_len):
        gen = _poly_mul(gen, [1, exp[i]], exp, log)

    res = [0] * ec_len
    for b in data:
        factor = b ^ res[0]
        res = res[1:] + [0]
        if factor:
            lf = log[factor]
            for i, g in enumerate(gen[1:]):
                res[i] ^= exp[lf + log[g]]
    return res


def _poly_mul(p, q, exp, log):
    out = [0] * (len(p) + len(q) - 1)
    for i, a in enumerate(p):
        if not a:
            continue
        for j, b in enumerate(q):
            out[i + j] ^= exp[log[a] + log[b]]
    return out


def _encode_data(text: str, version: int):
    """字节模式位流 → 数据码字（含模式/长度/终止/填充）。"""
    data = text.encode("utf-8")
    cap = _data_capacity(version)
    bits = []

    def put(val, n):
        for i in range(n - 1, -1, -1):
            bits.append((val >> i) & 1)

    put(0b0100, 4)                       # 字节模式
    put(len(data), 8 if version <= 9 else 16)
    for b in data:
        put(b, 8)
    # 终止符
    for _ in range(min(4, cap - len(bits))):
        bits.append(0)
    # 补齐到字节
    while len(bits) % 8:
        bits.append(0)
    # 填充码字
    pad = [0xEC, 0x11]
    i = 0
    while len(bits) < cap:
        put(pad[i % 2], 8)
        i += 1
    out = bytearray()
    for i in range(0, len(bits), 8):
        v = 0
        for b in bits[i:i + 8]:
            v = (v << 1) | b
        out.append(v)
    return bytes(out)


def _codewords(text: str, version: int):
    data = _encode_data(text, version)
    sizes, ec_cw = _data_blocks(version)
    assert len(data) == sum(sizes), (len(data), sum(sizes))

    data_blocks = []
    pos = 0
    for n in sizes:
        data_blocks.append(data[pos:pos + n])
        pos += n
    ec_blocks = [_rs_ec(db, ec_cw) for db in data_blocks]

    out = []
    max_len = max(sizes)
    for i in range(max_len):
        for db in data_blocks:
            if i < len(db):
                out.append(db[i])
    for i in range(ec_cw):
        for eb in ec_blocks:
            out.append(eb[i])
    return bytes(out)


def _matrix(version: int):
    """回 (矩阵 m, 功能图案标记 func)。

    **mask 只能作用在数据区**：定位/定时/校正/格式区一律不许异或。
    早先没有这张 func 表，mask 把定位图案一起翻了，生成的图扫不出来
    （2026-10-23 实测：码字全对、图却解不出，视觉上四个角没有大方块）。
    """
    size = version * 4 + 17
    m = [[None] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def finder(r, c):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                rr, cc = r + dr, c + dc
                if 0 <= rr < size and 0 <= cc < size:
                    inside = 0 <= dr <= 6 and 0 <= dc <= 6
                    dark = inside and (dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4))
                    m[rr][cc] = dark
                    func[rr][cc] = True

    finder(0, 0)
    finder(0, size - 7)
    finder(size - 7, 0)

    for i in range(8, size - 8):
        m[6][i] = (i % 2 == 0)
        m[i][6] = (i % 2 == 0)
        func[6][i] = True
        func[i][6] = True

    for r in _ALIGN[version]:
        for c in _ALIGN[version]:
            if (r < 9 and c < 9) or (r < 9 and c > size - 10) or (r > size - 10 and c < 9):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    m[r + dr][c + dc] = max(abs(dr), abs(dc)) != 1
                    func[r + dr][c + dc] = True

    m[size - 8][8] = True
    func[size - 8][8] = True

    # 预留格式信息区。**必须跳过 (8,6) 与 (6,8)** —— 那两格是定时图案，
    # 早先在这里无脑置 False，把定时线咬断，扫不出来（2026-10-23 实测：码字全对但二维码解不出）。
    for i in range(9):
        if i == 6:
            continue
        if m[8][i] is None:
            m[8][i] = False
        if m[i][8] is None:
            m[i][8] = False
        func[8][i] = True
        func[i][8] = True
    for i in range(8):
        m[8][size - 1 - i] = False
        m[size - 1 - i][8] = False
        func[8][size - 1 - i] = True
        func[size - 1 - i][8] = True

    if version >= 7:
        # 版本信息区（先占位）
        for i in range(6):
            for j in range(3):
                m[size - 11 + j][i] = False
                m[i][size - 11 + j] = False
                func[size - 11 + j][i] = True
                func[i][size - 11 + j] = True

    return m, func


def _place_data(m, bits, version):
    size = len(m)
    i = 0
    right = size - 1
    up = True
    while right > 0:
        if right == 6:
            right -= 1
        rows = range(size - 1, -1, -1) if up else range(size)
        for row in rows:
            for col in (right, right - 1):
                if m[row][col] is None:
                    m[row][col] = bool(bits[i]) if i < len(bits) else False
                    i += 1
        up = not up
        right -= 2


def _format_bits(ec_bits: int, mask: int) -> int:
    data = (ec_bits << 3) | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | (rem & 0x3FF)) ^ _FORMAT_MASK


def _apply_format(m, ec_bits, mask):
    """回填格式信息（两份）。

    位序照参考实现（qrcode/main.py 的 setup_type_info）：
      · 竖排（第 8 列）：bit0..5 → 行 0..5，bit6 → 行 7，bit7 → 行 8，
        bit8..14 → 行 size-15+8 .. size-1；
      · 横排（第 8 行）：bit0..7 → 列 size-1..size-8，bit8 → 列 7，bit9..14 → 列 5..0；
      · 最后补暗模块 (size-8, 8)。
    位序写反过一次（MSB/LSB 搞混），矩阵只差 12 格却整张扫不出来。
    """
    size = len(m)
    fmt = _format_bits(ec_bits, mask)

    def bit(i):
        return bool((fmt >> i) & 1)

    # 竖排
    for i in range(15):
        if i < 6:
            m[i][8] = bit(i)
        elif i < 8:
            m[i + 1][8] = bit(i)
        else:
            m[size - 15 + i][8] = bit(i)

    # 横排
    for i in range(15):
        if i < 8:
            m[8][size - i - 1] = bit(i)
        elif i < 9:
            m[8][15 - i - 1 + 1] = bit(i)
        else:
            m[8][15 - i - 1] = bit(i)

    m[size - 8][8] = True


def _mask(m, mask, func=None):
    size = len(m)
    for r in range(size):
        for c in range(size):
            if func is not None and func[r][c]:
                continue
            if mask == 0:
                cond = (r + c) % 2 == 0
            elif mask == 1:
                cond = r % 2 == 0
            elif mask == 2:
                cond = c % 3 == 0
            elif mask == 3:
                cond = (r + c) % 3 == 0
            elif mask == 4:
                cond = (r // 2 + c // 3) % 2 == 0
            elif mask == 5:
                cond = (r * c) % 2 + (r * c) % 3 == 0
            elif mask == 6:
                cond = ((r * c) % 2 + (r * c) % 3) % 2 == 0
            else:
                cond = ((r + c) % 2 + (r * c) % 3) % 2 == 0
            if cond:
                m[r][c] = not m[r][c]


def _penalty(m):
    size = len(m)
    score = 0
    # 规则 1：连续同色
    for line in list(m) + [list(col) for col in zip(*m)]:
        run = 1
        for i in range(1, size):
            if line[i] == line[i - 1]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)
    # 规则 2：2x2 同色
    for r in range(size - 1):
        for c in range(size - 1):
            v = m[r][c]
            if v == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                score += 3
    # 规则 3：1:1:3:1:1 图案
    pat = [True, False, True, True, True, False, True]
    for line in list(m) + [list(col) for col in zip(*m)]:
        for i in range(size - 6):
            if line[i:i + 7] == pat:
                left = line[max(0, i - 4):i]
                right = line[i + 7:i + 11]
                if (len(left) == 4 and not any(left)) or (len(right) == 4 and not any(right)):
                    score += 40
    # 规则 4：暗模块比例
    dark = sum(1 for row in m for v in row if v)
    ratio = dark * 100 // (size * size)
    score += abs(ratio - 50) // 5 * 10
    return score


def make_qr(text: str) -> list:
    """回布尔矩阵（True=黑）。版本按内容长度自动选 1–10（纠错 M）。"""
    for version in range(1, 11):
        cap_bits = _data_capacity(version)
        need = 4 + (8 if version <= 9 else 16) + len(text.encode("utf-8")) * 8
        if need <= cap_bits:
            break
    else:
        raise ValueError("内容太长（>~200 字节），二维码不支持")

    bits = []
    cw = _codewords(text, version)
    for b in cw:
        for i in range(7, -1, -1):
            bits.append((b >> i) & 1)

    base, func = _matrix(version)
    _place_data(base, bits, version)
    if version >= 7:
        _put_version(base, version)

    best = None
    best_score = None
    for mask in range(8):
        cand = [row[:] for row in base]
        _mask(cand, mask, func)
        _apply_format(cand, _EC_M_BITS, mask)
        sc = _penalty(cand)
        if best_score is None or sc < best_score:
            best, best_score = cand, sc
    return best


def _put_version(m, version):
    size = len(m)
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    bits = (version << 12) | (rem & 0xFFF)
    for i in range(18):
        bit = bool((bits >> i) & 1)
        r, c = i // 3, i % 3
        m[size - 11 + c][r] = bit
        m[r][size - 11 + c] = bit


def write_png(matrix, path: str, scale: int = 8, border: int = 4):
    """把布尔矩阵写成黑白 PNG（1 位灰度），不依赖 PIL。"""
    n = len(matrix)
    size = (n + border * 2) * scale
    rows = []
    for y in range(size):
        row = bytearray()
        my = y // scale - border
        for x in range(size):
            mx = x // scale - border
            dark = 0 <= my < n and 0 <= mx < n and matrix[my][mx]
            row.append(0 if dark else 255)
        rows.append(bytes([0]) + bytes(row))   # 每行滤波字节 0

    raw = b"".join(rows)

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 0, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(raw, 9))
    png += chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)
    return path
