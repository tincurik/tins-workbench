"""QR codes in byte mode, error level M, versions 1 to 20, standard library only. It replaces the `segno` package, one stranger's import inside the Workbench server for one picture
("rebuild our tools carefully"). On a full code and the same mask it matches segno module for module, versions 1 to 20; at any length an independent decoder reads it back, error words included (test_qr_lite.py).

    qr_lite.svg("https://server:8380/x", scale=4, border=2)     # an <svg> string
    qr_lite.matrix("text")                                      # rows of 0 and 1
"""
# version: (error words per block, [(blocks, data words each), ...]), level M
BLOCKS = {1: (10, [(1, 16)]), 2: (16, [(1, 28)]), 3: (26, [(1, 44)]), 4: (18, [(2, 32)]), 5: (24, [(2, 43)]), 6: (16, [(4, 27)]), 7: (18, [(4, 31)]), 8: (22, [(2, 38), (2, 39)]), 9: (22, [(3, 36), (2, 37)]), 10: (26, [(4, 43), (1, 44)]),
          11: (30, [(1, 50), (4, 51)]), 12: (22, [(6, 36), (2, 37)]), 13: (22, [(8, 37), (1, 38)]), 14: (24, [(4, 40), (5, 41)]), 15: (24, [(5, 41), (5, 42)]), 16: (28, [(7, 45), (3, 46)]), 17: (28, [(10, 46), (1, 47)]), 18: (26, [(9, 43), (4, 44)]), 19: (26, [(3, 44), (11, 45)]), 20: (26, [(3, 41), (13, 42)])}
ALIGN = {2: 18, 3: 22, 4: 26, 5: 30, 6: 34, 7: (22, 38), 8: (24, 42), 9: (26, 46), 10: (28, 50), 11: (30, 54), 12: (32, 58), 13: (34, 62), 14: (26, 46, 66), 15: (26, 48, 70), 16: (26, 50, 74), 17: (30, 54, 78), 18: (30, 56, 82), 19: (30, 58, 86), 20: (34, 62, 90)}
LEVEL_M = 0b00
MASKS = [lambda r, c: (r + c) % 2 == 0, lambda r, c: r % 2 == 0, lambda r, c: c % 3 == 0, lambda r, c: (r + c) % 3 == 0, lambda r, c: (r // 2 + c // 3) % 2 == 0,
         lambda r, c: r * c % 2 + r * c % 3 == 0, lambda r, c: (r * c % 2 + r * c % 3) % 2 == 0, lambda r, c: ((r + c) % 2 + r * c % 3) % 2 == 0]

EXP, LOG = [0] * 512, [0] * 256
_x = 1
for _i in range(255):
    EXP[_i] = _x
    LOG[_x] = _i
    _x = _x << 1 ^ (0x11D if _x & 0x80 else 0)
for _i in range(255, 512):
    EXP[_i] = EXP[_i - 255]


def _generator(n):
    g = [1]
    for i in range(n):
        out = [0] * (len(g) + 1)
        for j, c in enumerate(g):
            out[j] ^= c
            if c:
                out[j + 1] ^= EXP[LOG[c] + i]
        g = out
    return g


def _ec(data, n):
    g = _generator(n)
    out = list(data) + [0] * n
    for i in range(len(data)):
        c = out[i]
        if c:
            for j in range(1, len(g)):
                out[i + j] ^= EXP[LOG[c] + LOG[g[j]]] if g[j] else 0
    return out[len(data):]


def _capacity(v):
    return sum(b * w for b, w in BLOCKS[v][1])


def _choose(n):
    for v in BLOCKS:
        head = 4 + (8 if v < 10 else 16)
        if head + 8 * n <= 8 * _capacity(v):
            return v
    raise ValueError(f"{n} bytes do not fit a version 20 code at level M")


def _codewords(data, v):
    bits = [(0b0100 >> i) & 1 for i in range(3, -1, -1)]
    count = 8 if v < 10 else 16
    bits += [(len(data) >> i) & 1 for i in range(count - 1, -1, -1)]
    for b in data:
        bits += [(b >> i) & 1 for i in range(7, -1, -1)]
    cap = 8 * _capacity(v)
    bits += [0] * min(4, cap - len(bits))
    bits += [0] * (-len(bits) % 8)
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0xEC
    while len(words) < cap // 8:
        words.append(pad)
        pad ^= 0xEC ^ 0x11
    ec_n, groups = BLOCKS[v]
    blocks, ecs, at = [], [], 0
    for count_b, w in groups:
        for _ in range(count_b):
            blocks.append(words[at:at + w])
            ecs.append(_ec(words[at:at + w], ec_n))
            at += w
    out = []
    for i in range(max(map(len, blocks))):
        out += [b[i] for b in blocks if i < len(b)]
    for i in range(ec_n):
        out += [e[i] for e in ecs]
    return out


def _bch(value, poly, shift):
    d = value << shift
    top = poly.bit_length()
    while d.bit_length() >= top:
        d ^= poly << (d.bit_length() - top)
    return value << shift | d


def _base(v):
    """(matrix with function patterns set, reserved map)."""
    n = 17 + 4 * v
    m = [[0] * n for _ in range(n)]
    res = [[False] * n for _ in range(n)]

    def put(r, c, val):
        m[r][c] = val
        res[r][c] = True

    for r0, c0 in ((0, 0), (0, n - 7), (n - 7, 0)):
        for r in range(-1, 8):
            for c in range(-1, 8):
                if 0 <= r0 + r < n and 0 <= c0 + c < n:
                    inside = 0 <= r <= 6 and 0 <= c <= 6
                    dark = inside and (r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4))
                    put(r0 + r, c0 + c, 1 if dark else 0)
    for i in range(8, n - 8):
        put(6, i, (i + 1) % 2)
        put(i, 6, (i + 1) % 2)
    if v >= 2:
        pos = ALIGN[v]
        pos = (6, pos) if isinstance(pos, int) else (6, *pos)
        for r0 in pos:
            for c0 in pos:
                if (r0, c0) in ((6, 6), (6, pos[-1]), (pos[-1], 6)):      # the three finder corners; a pattern on the timing line stays
                    continue
                for r in range(-2, 3):
                    for c in range(-2, 3):
                        put(r0 + r, c0 + c, 1 if max(abs(r), abs(c)) != 1 else 0)
    put(n - 8, 8, 1)
    for i in range(9):
        if not res[8][i]:
            put(8, i, 0)
        if not res[i][8]:
            put(i, 8, 0)
    for i in range(8):
        put(8, n - 1 - i, 0)
        if i < 7:
            put(n - 1 - i, 8, 0)
    if v >= 7:
        bits = _bch(v, 0x1F25, 12)
        for i in range(18):
            b = bits >> i & 1
            put(n - 11 + i % 3, i // 3, b)
            put(i // 3, n - 11 + i % 3, b)
    return m, res


def _fill(m, res, words):
    n = len(m)
    bits = [(w >> i) & 1 for w in words for i in range(7, -1, -1)]
    at, up, c = 0, True, n - 1
    while c > 0:
        if c == 6:
            c -= 1
        for r in (range(n - 1, -1, -1) if up else range(n)):
            for cc in (c, c - 1):
                if not res[r][cc]:
                    m[r][cc] = bits[at] if at < len(bits) else 0
                    at += 1
        up = not up
        c -= 2


def _format(m, mask):
    n = len(m)
    bits = _bch(LEVEL_M << 3 | mask, 0x537, 10) ^ 0x5412
    get = lambda i: bits >> i & 1      # noqa: E731
    for i in range(6):
        m[i][8] = get(i)
        m[8][5 - i] = get(9 + i)
    m[7][8], m[8][8], m[8][7] = get(6), get(7), get(8)
    for i in range(8):
        m[8][n - 1 - i] = get(i)
    for i in range(7):
        m[n - 1 - i][8] = get(14 - i)


def _apply(m, res, mask):
    f = MASKS[mask]
    return [[(m[r][c] ^ 1) if (not res[r][c] and f(r, c)) else m[r][c] for c in range(len(m))] for r in range(len(m))]


def _penalty(m):
    n, total = len(m), 0
    cols = [[m[r][c] for r in range(n)] for c in range(n)]
    for line in list(m) + cols:
        run, last = 0, None
        for x in line:
            if x == last:
                run += 1
            else:
                total += run - 2 if run >= 5 else 0
                run, last = 1, x
        total += run - 2 if run >= 5 else 0
        s = "".join(map(str, line))
        total += 40 * sum(1 for i in range(n - 10) if s[i:i + 11] in ("10111010000", "00001011101"))
    for r in range(n - 1):
        for c in range(n - 1):
            if m[r][c] == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                total += 3
    pct = 100 * sum(map(sum, m)) // (n * n)
    prev, nxt = pct - pct % 5, pct - pct % 5 + 5
    return total + 10 * min(abs(prev - 50) // 5, abs(nxt - 50) // 5)


def matrix(text, mask=None):
    data = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    v = _choose(len(data))
    m, res = _base(v)
    _fill(m, res, _codewords(data, v))
    best, best_score = None, None
    for k in ([mask] if mask is not None else range(8)):
        cand = _apply(m, res, k)
        _format(cand, k)
        score = _penalty(cand)
        if best_score is None or score < best_score:
            best, best_score = cand, score
    return best


def svg(text, scale=4, border=2, dark="#000000", light="#ffffff"):
    m = matrix(text)
    size = (len(m) + 2 * border) * scale
    path = []
    for r, row in enumerate(m):
        c = 0
        while c < len(row):
            if row[c]:
                start = c
                while c < len(row) and row[c]:
                    c += 1
                path.append(f"M{start + border} {r + border}h{c - start}v1h-{c - start}z")
            else:
                c += 1
    n = len(m) + 2 * border
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 {n} {n}" shape-rendering="crispEdges">'
            f'<rect width="{n}" height="{n}" fill="{light}"/><path fill="{dark}" d="{"".join(path)}"/></svg>')
