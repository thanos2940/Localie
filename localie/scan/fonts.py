"""Does a font have the letters of the target language? Reads the character map ('cmap') of TrueType /
OpenType fonts and collections (.ttf, .otf, .ttc) — enough to warn that a translation would show as
empty boxes in the game."""
from __future__ import annotations

import struct

SAMPLES = {
    "greek": [*range(0x391, 0x3A2), *range(0x3A3, 0x3AA), *range(0x3B1, 0x3CA), 0x3AC, 0x3AD, 0x3AE, 0x3AF, 0x3CC, 0x3CD, 0x3CE, 0x390, 0x3B0],
    "cyrillic": [*range(0x410, 0x450), 0x401, 0x451],
    "latin-ext": [0xE9, 0xE8, 0xF1, 0xFC, 0xF6, 0x151, 0x171, 0x142, 0x15B, 0x17C, 0x10D, 0x159, 0x161, 0x11F, 0x131, 0x219, 0x21B],
    "japanese": [0x3042, 0x3044, 0x3046, 0x306E, 0x3093, 0x30A2, 0x30A4, 0x30F3, 0x65E5, 0x672C, 0x8A9E, 0x4EBA, 0x4E00],
    "chinese": [0x4E00, 0x4E2D, 0x6587, 0x4EBA, 0x5927, 0x4E0D, 0x4E86, 0x6211, 0x6709, 0x5728, 0x662F, 0x65E5],
    "korean": [0xAC00, 0xB098, 0xB2E4, 0xB77C, 0xB9C8, 0xBC14, 0xC0AC, 0xC544, 0xC790, 0xD55C, 0xAE00, 0xAD6D],
    "arabic": [0x0627, 0x0628, 0x062A, 0x062B, 0x062C, 0x062D, 0x062E, 0x062F, 0x0631, 0x0633, 0x0634, 0x0639, 0x0641, 0x0642, 0x0643, 0x0644, 0x0645, 0x0646, 0x0647, 0x0648, 0x064A],
    "hebrew": [*range(0x05D0, 0x05EB)],
    "thai": [0x0E01, 0x0E02, 0x0E04, 0x0E07, 0x0E08, 0x0E0A, 0x0E14, 0x0E15, 0x0E17, 0x0E19, 0x0E1A, 0x0E1B, 0x0E21, 0x0E22, 0x0E23, 0x0E25, 0x0E27, 0x0E2A, 0x0E2B, 0x0E2D, 0x0E30, 0x0E32, 0x0E34, 0x0E35, 0x0E40, 0x0E41, 0x0E44],
    "vietnamese": [0x0102, 0x0103, 0x0110, 0x0111, 0x01A0, 0x01A1, 0x01AF, 0x01B0, 0x1EA1, 0x1EA3, 0x1EA5, 0x1EA7, 0x1EBF, 0x1EC7, 0x1ED1, 0x1ED9, 0x1EE9, 0x1EF1],
}
SCRIPT_OF = {
    "el": "greek", "ru": "cyrillic", "uk": "cyrillic", "bg": "cyrillic", "sr": "cyrillic", "be": "cyrillic",
    "kk": "cyrillic", "ja": "japanese", "zh": "chinese", "ko": "korean", "ar": "arabic", "he": "hebrew", "th": "thai",
    "vi": "vietnamese",
}
_UNICODE_CMAP_RANKS = {(3, 10): 0, (0, 4): 1, (0, 6): 1, (3, 1): 2, (0, 3): 3}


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
    if off + 4 > len(data):
        return None
    _, n = struct.unpack_from(">HH", data, off)
    subs = []
    for i in range(n):
        rec_off = off + 4 + 8 * i
        if rec_off + 8 > len(data):
            break
        pid, eid, soff = struct.unpack_from(">HHI", data, rec_off)
        rank = _UNICODE_CMAP_RANKS.get((pid, eid))
        if rank is None:
            continue
        sub_off = off + soff
        if sub_off + 2 > len(data):
            continue
        fmt = struct.unpack_from(">H", data, sub_off)[0]
        if fmt in (4, 12):
            subs.append((rank, fmt, sub_off))
    if not subs:
        return None
    for _, fmt, so in sorted(subs):
        if fmt == 12:
            if so + 16 > len(data):
                continue
            (count,) = struct.unpack_from(">I", data, so + 12)
            if so + 16 + 12 * count > len(data):
                continue
            groups = [struct.unpack_from(">III", data, so + 16 + 12 * i) for i in range(count)]
            return lambda cp: any(s <= cp <= e and g + (cp - s) != 0 for s, e, g in groups)
        if so + 14 > len(data):
            continue
        seg2 = struct.unpack_from(">H", data, so + 6)[0]
        if seg2 % 2 != 0 or so + 16 + 4 * seg2 > len(data):
            continue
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
    return None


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
