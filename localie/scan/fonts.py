"""Does a font have the letters of the target language? Reads the character map ('cmap') of TrueType /
OpenType fonts and collections (.ttf, .otf, .ttc) — enough to warn that a translation would show as
empty boxes in the game."""
from __future__ import annotations

import struct

SAMPLES = {
    "greek": [*range(0x391, 0x3A2), *range(0x3A3, 0x3AA), *range(0x3B1, 0x3CA), 0x3AC, 0x3AD, 0x3AE, 0x3AF, 0x3CC, 0x3CD, 0x3CE, 0x390, 0x3B0],
    "cyrillic": [*range(0x410, 0x450), 0x401, 0x451],
    "latin-ext": [0xE9, 0xE8, 0xF1, 0xFC, 0xF6, 0x151, 0x171, 0x142, 0x15B, 0x17C, 0x10D, 0x159, 0x161, 0x11F, 0x131, 0x219, 0x21B],
    "cjk": [0x4E00, 0x4E2D, 0x6587, 0x65E5, 0x672C, 0x8A9E, 0x3042, 0x30A2, 0xAC00, 0xD55C],
}
SCRIPT_OF = {"el": "greek", "ru": "cyrillic", "uk": "cyrillic", "bg": "cyrillic", "sr": "cyrillic", "be": "cyrillic",
             "kk": "cyrillic", "ja": "cjk", "zh": "cjk", "ko": "cjk"}


def script_for(lang_code: str) -> str:
    return SCRIPT_OF.get((lang_code or "").lower().split("-")[0], "latin-ext")


def _tables(data: bytes, base: int) -> dict[bytes, tuple[int, int]]:
    (num,) = struct.unpack_from(">H", data, base + 4)
    out = {}
    for i in range(num):
        tag, _, off, length = struct.unpack_from(">4sIII", data, base + 12 + 16 * i)
        out[tag] = (off, length)
    return out


def _cmap_lookup(data: bytes, off: int):
    """A function codepoint -> covered?, from the best Unicode subtable."""
    _, n = struct.unpack_from(">HH", data, off)
    subs = []
    for i in range(n):
        pid, eid, soff = struct.unpack_from(">HHI", data, off + 4 + 8 * i)
        fmt = struct.unpack_from(">H", data, off + soff)[0]
        rank = {(3, 10): 0, (0, 4): 1, (0, 6): 1, (3, 1): 2, (0, 3): 3}.get((pid, eid), 9)
        if fmt in (4, 12) and (pid in (0, 3)):
            subs.append((rank, fmt, off + soff))
    if not subs:
        return None
    _, fmt, so = min(subs)
    if fmt == 12:
        (count,) = struct.unpack_from(">I", data, so + 12)
        groups = [struct.unpack_from(">III", data, so + 16 + 12 * i) for i in range(count)]
        return lambda cp: any(s <= cp <= e for s, e, _ in groups)
    seg2 = struct.unpack_from(">H", data, so + 6)[0]
    segs = seg2 // 2
    ends = struct.unpack_from(f">{segs}H", data, so + 14)
    starts = struct.unpack_from(f">{segs}H", data, so + 16 + seg2)
    deltas = struct.unpack_from(f">{segs}h", data, so + 16 + 2 * seg2)
    ro_pos = so + 16 + 3 * seg2
    ranges = struct.unpack_from(f">{segs}H", data, ro_pos)

    def covered(cp: int) -> bool:
        if cp > 0xFFFF:
            return False
        for i in range(segs):
            if starts[i] <= cp <= ends[i]:
                if ranges[i] == 0:
                    return (cp + deltas[i]) & 0xFFFF != 0
                gpos = ro_pos + 2 * i + ranges[i] + 2 * (cp - starts[i])
                if gpos + 2 > len(data):
                    return False
                g = struct.unpack_from(">H", data, gpos)[0]
                return g != 0 and (g + deltas[i]) & 0xFFFF != 0
        return False
    return covered


def coverage(data: bytes, script: str) -> float | None:
    """Share of the script's sample letters the font has (0..1), or None if it cannot be read."""
    try:
        bases = [0]
        if data[:4] == b"ttcf":
            (n,) = struct.unpack_from(">I", data, 8)
            bases = list(struct.unpack_from(f">{n}I", data, 12))
        best = None
        sample = SAMPLES[script]
        for base in bases:
            tables = _tables(data, base)
            if b"cmap" not in tables:
                continue
            look = _cmap_lookup(data, tables[b"cmap"][0])
            if look is None:
                continue
            share = sum(1 for cp in sample if look(cp)) / len(sample)
            best = share if best is None else max(best, share)
        return best
    except (struct.error, IndexError, KeyError):
        return None


def font_name(data: bytes) -> str:
    """The family name from the 'name' table (empty if unreadable)."""
    try:
        base = 0
        if data[:4] == b"ttcf":
            base = struct.unpack_from(">I", data, 12)[0]
        tables = _tables(data, base)
        off, _ = tables[b"name"]
        _, count, strings = struct.unpack_from(">HHH", data, off)
        found = {}
        for i in range(count):
            pid, eid, lid, nid, length, soff = struct.unpack_from(">6H", data, off + 6 + 12 * i)
            if nid in (1, 4):
                raw = data[off + strings + soff: off + strings + soff + length]
                text = raw.decode("utf-16-be", "replace") if pid in (0, 3) else raw.decode("latin-1", "replace")
                found.setdefault(nid, text)
        return found.get(4) or found.get(1) or ""
    except (struct.error, KeyError, IndexError):
        return ""
