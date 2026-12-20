"""Unreal Engine 5 Zen ``UDataTable`` assets with ``FString`` columns (``*.uasset`` inside ``.utoc``/``.ucas``).

Some UE5 games (such as CyberConnect2's *Demon Slayer: The Hinokami Chronicles 2*) store localized text in
per-locale Zen DataTable assets (e.g. ``MasterData/Message/PLAT_W/en_US/messageData.uasset``) rather than
``.locres`` tables. Each row consists of an ``FName`` row key, an ``FUnversionedHeader``, and fixed-size
numeric/name fields followed by an ``FString`` value.

Writing replaces each translated row's ``FString`` bytes, updates ``CookedSerialSize`` in the export map,
and preserves every other header, name-map, and row byte verbatim.
"""
from __future__ import annotations

import struct

from .base import Entry, Format, FormatError, with_newlines
from .locres import LocresFormat

MAX_TEXT = 20000
_ZEN_TRAILER = b"\xc1\x83\x2a\x9e"

# Candidate row field layouts (fixed byte sizes before/around a single "fstring" field).
_LAYOUTS: tuple[tuple[int | str, ...], ...] = (
    (4, 4, 8, "fstring"),
    ("fstring",),
    (4, "fstring"),
    (8, "fstring"),
    (4, 4, "fstring"),
)


def _read_fstring(data: bytes, pos: int, limit: int) -> tuple[str, int] | None:
    if pos + 4 > limit:
        return None
    (n,) = struct.unpack_from("<i", data, pos)
    pos += 4
    if n == 0:
        return "", pos
    try:
        if 0 < n <= MAX_TEXT:
            end = pos + n
            if end > limit or data[end - 1:end] != b"\x00":
                return None
            return data[pos:end - 1].decode("utf-8"), end
        if -MAX_TEXT <= n < 0:
            end = pos - 2 * n
            if end > limit or data[end - 2:end] != b"\x00\x00":
                return None
            return data[pos:end - 2].decode("utf-16-le"), end
    except UnicodeDecodeError:
        return None
    return None


def _pack_fstring(text: str) -> bytes:
    if not text:
        return struct.pack("<i", 0)
    try:
        raw = text.encode("ascii")
        return struct.pack("<i", len(raw) + 1) + raw + b"\x00"
    except UnicodeEncodeError:
        raw = text.encode("utf-16-le")
        return struct.pack("<i", -(len(raw) // 2 + 1)) + raw + b"\x00\x00"


def _parse_namemap(data: bytes, imp_pub_off: int, header_size: int) -> list[str] | None:
    num_names, num_str_bytes, _ = struct.unpack_from("<IIQ", data, 52)
    if not (1 <= num_names <= 1_000_000) or num_str_bytes == 0:
        return None
    hashes_off = 68
    hdrs_off = hashes_off + num_names * 8
    strs_off = hdrs_off + num_names * 2
    strs_end = strs_off + num_str_bytes
    if strs_end > header_size or strs_end > imp_pub_off + 8:
        return None
    names: list[str] = []
    pos = strs_off
    for i in range(num_names):
        b0, b1 = data[hdrs_off + 2 * i], data[hdrs_off + 2 * i + 1]
        is_wide = bool(b0 & 0x80)
        length = ((b0 & 0x7F) << 8) | b1
        if is_wide:
            end = pos + 2 * length
            if end > strs_end:
                return None
            names.append(data[pos:end].decode("utf-16-le", "replace"))
        else:
            end = pos + length
            if end > strs_end:
                return None
            names.append(data[pos:end].decode("utf-8", "replace"))
        pos = end
    return names


def _decode_unversioned_header(body: bytes, rp: int, limit: int) -> tuple[set[int], int] | None:
    frags: list[tuple[int, int, int]] = []
    zero_bits = 0
    while True:
        if rp + 2 > limit:
            return None
        (frag,) = struct.unpack_from("<H", body, rp)
        rp += 2
        skip = frag & 0x7F
        has_zero = (frag >> 7) & 1
        is_last = (frag >> 8) & 1
        val_num = (frag >> 9) & 0x7F
        frags.append((skip, has_zero, val_num))
        if has_zero:
            zero_bits += val_num
        if is_last:
            break
    zero_mask = 0
    if zero_bits > 0:
        if zero_bits <= 8:
            if rp + 1 > limit:
                return None
            zero_mask = body[rp]
            rp += 1
        elif zero_bits <= 16:
            if rp + 2 > limit:
                return None
            (zero_mask,) = struct.unpack_from("<H", body, rp)
            rp += 2
        else:
            nb = ((zero_bits + 31) // 32) * 4
            if rp + nb > limit:
                return None
            zero_mask = int.from_bytes(body[rp:rp + nb], "little")
            rp += nb
    fidx = 0
    zbit = 0
    present: set[int] = set()
    for skip, has_zero, val_num in frags:
        fidx += skip
        for _ in range(val_num):
            is_zero = bool((zero_mask >> zbit) & 1) if has_zero else False
            if has_zero:
                zbit += 1
            if not is_zero:
                present.add(fidx)
            fidx += 1
    return present, rp


def _try_layout(body: bytes, num_rows: int, cooked_sz: int, names: list[str],
                layout: tuple[int | str, ...]) -> list[dict] | None:
    rp = 14
    num_names = len(names)
    str_field = layout.index("fstring")
    rows: list[dict] = []
    for _ in range(num_rows):
        if rp + 8 > cooked_sz:
            return None
        rn_idx, rn_num = struct.unpack_from("<II", body, rp)
        if rn_idx >= num_names or rn_num >= 1_000_000:
            return None
        rp += 8
        decoded = _decode_unversioned_header(body, rp, cooked_sz)
        if decoded is None:
            return None
        present, rp = decoded
        if any(f >= len(layout) for f in present):
            return None
        fstr_off = fstr_end = rp
        text = ""
        has_fstring = False
        for fidx, fspec in enumerate(layout):
            if fidx not in present:
                continue
            if fidx == str_field:
                fstr_off = rp
                parsed = _read_fstring(body, rp, cooked_sz)
                if parsed is None:
                    return None
                text, rp = parsed
                fstr_end = rp
                has_fstring = True
            else:
                rp += int(fspec)
                if rp > cooked_sz:
                    return None
        rows.append({
            "name": names[rn_idx],
            "num": rn_num,
            "fstr_off": fstr_off,
            "fstr_end": fstr_end,
            "text": text,
            "has_fstring": has_fstring,
        })
    return rows if rp == cooked_sz else None


def _parse(data: bytes) -> dict | None:
    if len(data) < 128:
        return None
    (has_ver, header_size, _name_idx, _name_num, _pkg_flags, _cooked_hdr_sz,
     imp_pub_off, imp_map_off, exp_map_off, exp_bnd_off, dep_hdr_off, dep_ent_off, imp_pkg_off) = (
        struct.unpack_from("<13I", data, 0)
    )
    if has_ver != 0 or not (52 < header_size < len(data)):
        return None
    if not (52 <= imp_pub_off <= imp_map_off <= exp_map_off < exp_bnd_off <= dep_hdr_off <= dep_ent_off <= imp_pkg_off <= header_size):
        return None
    if exp_bnd_off - exp_map_off != 72:
        return None
    names = _parse_namemap(data, imp_pub_off, header_size)
    if names is None:
        return None
    cooked_off, cooked_sz, _obj_name_idx, _obj_name_num = struct.unpack_from("<QQII", data, exp_map_off)
    if cooked_off != 0 or cooked_sz < 14 or header_size + cooked_sz > len(data):
        return None
    trailer = data[header_size + cooked_sz:]
    if trailer not in (b"", _ZEN_TRAILER):
        return None
    body = data[header_size:header_size + cooked_sz]
    if body[:2] != b"\x00\x03":
        return None
    (num_rows,) = struct.unpack_from("<I", body, 10)
    if not (1 <= num_rows <= 500_000):
        return None
    for layout in _LAYOUTS:
        rows = _try_layout(body, num_rows, cooked_sz, names, layout)
        if rows is not None:
            return {
                "header_size": header_size,
                "exp_map_off": exp_map_off,
                "cooked_sz": cooked_sz,
                "num_rows": num_rows,
                "body": body,
                "trailer": trailer,
                "rows": rows,
            }
    return None


def _row_keys(rows: list[dict]) -> list[str]:
    seen: set[str] = set()
    keys: list[str] = []
    for idx, row in enumerate(rows):
        base = row["name"] if row["num"] == 0 else f"{row['name']}_{row['num'] - 1}"
        key = base if base not in seen else f"{base}@{idx}"
        seen.add(key)
        keys.append(key)
    return keys


def _group_of(key: str) -> str:
    parts = key.split("_")
    if len(parts) >= 2 and len(parts[0]) <= 2:
        return f"{parts[0]}_{parts[1]}"
    return parts[0]


class UnrealDataTableFormat(Format):
    id = "uedatatable"
    name = "Unreal Engine 5 DataTable"
    extensions = (".uasset",)
    install = "patch-iostore"
    placeholders = (*LocresFormat.placeholders, r"<[^<>\n]{1,60}>")
    markup_help = LocresFormat.markup_help + " Keep tags like <var 1> exactly as written."
    validate_markup = LocresFormat.validate_markup
    extract_translatable = LocresFormat.extract_translatable

    def sniff(self, name: str, head: bytes) -> float:
        if not name.lower().endswith(".uasset") or len(head) < 68:
            return 0.0
        (has_ver, header_size, _name_idx, _name_num, _pkg_flags, _cooked_hdr_sz,
         imp_pub_off, imp_map_off, exp_map_off, exp_bnd_off, dep_hdr_off, dep_ent_off, imp_pkg_off) = (
            struct.unpack_from("<13I", head, 0)
        )
        if has_ver != 0 or header_size <= 68 or header_size > 128 * 1024 * 1024:
            return 0.0
        if not (52 <= imp_pub_off <= imp_map_off <= exp_map_off < exp_bnd_off <= dep_hdr_off <= dep_ent_off <= imp_pkg_off <= header_size):
            return 0.0
        if exp_bnd_off - exp_map_off != 72:
            return 0.0
        num_names, num_str_bytes, _ = struct.unpack_from("<IIQ", head, 52)
        if not (1 <= num_names <= 1_000_000) or num_str_bytes == 0 or 68 + num_names * 10 + num_str_bytes > header_size:
            return 0.0
        return 0.85

    def detect(self, data: bytes, name: str, source_lang: str = "en") -> dict:
        parsed = _parse(data)
        if parsed is None:
            raise FormatError("not a supported UE5 FString DataTable")
        return {"rows": parsed["num_rows"]}

    def read(self, data: bytes, opts: dict | None = None) -> list[Entry]:
        parsed = _parse(data)
        if parsed is None:
            raise FormatError("not a supported UE5 FString DataTable")
        rows = parsed["rows"]
        keys = _row_keys(rows)
        out: list[Entry] = []
        for idx, (row, key) in enumerate(zip(rows, keys), 1):
            text = row["text"]
            if not row["has_fstring"] or not text.strip():
                continue
            out.append(Entry(
                key=key,
                text=text.replace("\r\n", "\n"),
                group=_group_of(key),
                order=idx,
            ))
        return out

    def write(self, data: bytes, texts: dict[str, str], opts: dict | None = None) -> bytes:
        parsed = _parse(data)
        if parsed is None:
            raise FormatError("not a supported UE5 FString DataTable")
        rows = parsed["rows"]
        keys = _row_keys(rows)
        body = parsed["body"]
        new_body = bytearray()
        pos = 0
        changed = False
        for row, key in zip(rows, keys):
            if not row["has_fstring"]:
                continue
            orig_norm = row["text"].replace("\r\n", "\n")
            new_norm = texts.get(key, orig_norm)
            if new_norm == orig_norm:
                continue
            changed = True
            new_raw = with_newlines(new_norm, "\r\n" if "\r\n" in row["text"] else "\n")
            new_body += body[pos:row["fstr_off"]]
            new_body += _pack_fstring(new_raw)
            pos = row["fstr_end"]
        if not changed:
            return data
        new_body += body[pos:]
        new_header = bytearray(data[:parsed["header_size"]])
        struct.pack_into("<Q", new_header, parsed["exp_map_off"] + 8, len(new_body))
        return bytes(new_header) + bytes(new_body) + parsed["trailer"]
