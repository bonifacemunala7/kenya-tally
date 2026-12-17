"""A small QR code generator (standard library only): byte mode, error correction level M, versions 1 to 10 (up to 213 characters).
    matrix(text) -> list of rows of booleans (True = dark), without the quiet zone;   svg(text, px=4) -> an <svg> string."""

_EC = {  # version: (ec codewords per block, [(blocks, data codewords per block), ...])
    1: (10, [(1, 16)]), 2: (16, [(1, 28)]), 3: (26, [(1, 44)]), 4: (18, [(2, 32)]), 5: (24, [(2, 43)]),
    6: (16, [(4, 27)]), 7: (18, [(4, 31)]), 8: (22, [(2, 38), (2, 39)]), 9: (22, [(3, 36), (2, 37)]), 10: (26, [(4, 43), (1, 44)])}
_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50]}

_EXP, _LOG = [0] * 512, [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i], _LOG[_x] = _x, _i
    _x <<= 1
    if _x & 256:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _mul(a, b):
    return 0 if not a or not b else _EXP[_LOG[a] + _LOG[b]]


def _rs(data, n):
    gen = [1]
    for i in range(n):
        nxt = [0] * (len(gen) + 1)
        for j, g in enumerate(gen):
            nxt[j] ^= g
            nxt[j + 1] ^= _mul(g, _EXP[i])
        gen = nxt
    rem = [0] * n
    for d in data:
        f = d ^ rem[0]
        rem = rem[1:] + [0]
        if f:
            for i in range(n):
                rem[i] ^= _mul(gen[i + 1], f)
    return rem


def _bch(value, poly, bits_total, data_bits):
    v = value << (bits_total - data_bits)
    top = poly.bit_length() - 1
    for i in range(bits_total - 1, top - 1, -1):
        if v >> i & 1:
            v ^= poly << (i - top)
    return (value << (bits_total - data_bits)) | v


def _codewords(data, version):
    ec_n, groups = _EC[version]
    cap = sum(b * d for b, d in groups)
    bits = "0100" + format(len(data), "08b" if version < 10 else "016b") + "".join(format(b, "08b") for b in data)
    if len(bits) > cap * 8:
        raise ValueError("text too long")
    bits += "0" * min(4, cap * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    words = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    pad = [0xEC, 0x11]
    while len(words) < cap:
        words.append(pad[(len(words) - len(bits) // 8) % 2])
    blocks, pos = [], 0
    for nb, nd in groups:
        for _ in range(nb):
            d = words[pos:pos + nd]
            pos += nd
            blocks.append((d, _rs(d, ec_n)))
    out = []
    for i in range(max(len(d) for d, _ in blocks)):
        out += [d[i] for d, _ in blocks if i < len(d)]
    for i in range(ec_n):
        out += [e[i] for _, e in blocks]
    return out


def _build(version, words, mask):
    n = 17 + 4 * version
    m = [[None] * n for _ in range(n)]

    def put(r, c, v):
        m[r][c] = v

    def finder(r0, c0):
        for r in range(-1, 8):
            for c in range(-1, 8):
                if 0 <= r0 + r < n and 0 <= c0 + c < n:
                    put(r0 + r, c0 + c, 0 <= r <= 6 and 0 <= c <= 6 and (r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4)))
    finder(0, 0); finder(0, n - 7); finder(n - 7, 0)
    pos = _ALIGN[version]
    for r in pos:
        for c in pos:
            if m[r][c] is None:
                for dr in range(-2, 3):
                    for dc in range(-2, 3):
                        put(r + dr, c + dc, max(abs(dr), abs(dc)) != 1)
    for i in range(8, n - 8):
        put(6, i, i % 2 == 0); put(i, 6, i % 2 == 0)
    put(n - 8, 8, True)                                              # the always-dark module
    reserved = [[m[r][c] is not None for c in range(n)] for r in range(n)]
    for i in range(9):                                               # reserve the format areas
        for r, c in ((8, i), (i, 8)) + (((8, n - 1 - i), (n - 1 - i, 8)) if i < 8 else ()):
            if m[r][c] is None:
                m[r][c] = False; reserved[r][c] = True
    if version >= 7:
        for i in range(6):
            for j in range(3):
                m[i][n - 11 + j] = False; m[n - 11 + j][i] = False
                reserved[i][n - 11 + j] = reserved[n - 11 + j][i] = True
    bits = [(w >> (7 - k)) & 1 for w in words for k in range(8)]
    i, up, c = 0, True, n - 1
    while c > 0:
        if c == 6:
            c -= 1
        for r in (range(n - 1, -1, -1) if up else range(n)):
            for cc in (c, c - 1):
                if not reserved[r][cc]:
                    b = bits[i] if i < len(bits) else 0
                    i += 1
                    if _MASKS[mask](r, cc):
                        b ^= 1
                    m[r][cc] = bool(b)
        up, c = not up, c - 2
    fmt = _bch(0b00 << 3 | mask, 0x537, 15, 5) ^ 0x5412              # error correction level M = 00
    for i in range(15):
        bit = bool(fmt >> i & 1)
        if i < 6: m[i][8] = bit
        elif i == 6: m[7][8] = bit
        elif i == 7: m[8][8] = bit
        elif i == 8: m[8][7] = bit
        else: m[8][14 - i] = bit
        if i < 8: m[8][n - 1 - i] = bit
        else: m[n - 15 + i][8] = bit
    if version >= 7:
        v = _bch(version, 0x1F25, 18, 6)
        for k in range(18):
            bit = bool(v >> k & 1)
            m[k // 3][n - 11 + k % 3] = bit
            m[n - 11 + k % 3][k // 3] = bit
    return m


_MASKS = [lambda r, c: (r + c) % 2 == 0, lambda r, c: r % 2 == 0, lambda r, c: c % 3 == 0, lambda r, c: (r + c) % 3 == 0,
          lambda r, c: (r // 2 + c // 3) % 2 == 0, lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
          lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0, lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0]


def _penalty(m):
    n, p = len(m), 0
    for rows in (m, [list(x) for x in zip(*m)]):
        for row in rows:
            run = 1
            for i in range(1, n):
                if row[i] == row[i - 1]:
                    run += 1
                else:
                    p += run - 2 if run >= 5 else 0
                    run = 1
            p += run - 2 if run >= 5 else 0
            s = "".join("1" if x else "0" for x in row)
            p += 40 * (s.count("10111010000") + s.count("00001011101"))
    for r in range(n - 1):
        for c in range(n - 1):
            if m[r][c] == m[r + 1][c] == m[r][c + 1] == m[r + 1][c + 1]:
                p += 3
    dark = sum(x for row in m for x in row)
    return p + 10 * (abs(dark * 100 // (n * n) - 50) // 5)


def matrix(text):
    data = text.encode("utf-8")
    version = next((v for v in range(1, 11) if sum(b * d for b, d in _EC[v][1]) * 8 >= 4 + (8 if v < 10 else 16) + len(data) * 8), None)
    if version is None:
        raise ValueError("text too long for this QR generator (213 characters at most)")
    words = _codewords(data, version)
    return min((_build(version, words, k) for k in range(8)), key=_penalty)


def svg(text, px=4, quiet=4, label="QR code"):
    m = matrix(text)
    n = len(m) + 2 * quiet
    cells = "".join(f"M{c + quiet},{r + quiet}h1v1h-1z" for r, row in enumerate(m) for c, d in enumerate(row) if d)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" width="{n * px}" height="{n * px}" role="img" aria-label="{label}" shape-rendering="crispEdges">'
            f'<rect width="{n}" height="{n}" fill="#fff"/><path d="{cells}" fill="#000"/></svg>')
