"""Per-frame change grids for scrub cells (docs/motion-visibility-spec.md §3).

For every scrub frame, a small grid of where it differs from the frame before
it: 0 = no change, 1..len(levels) = the highest diff threshold whose share of
the cell's pixels reached `min_fraction`. Computed from the *published sheet
images* rather than the per-sheet cell store, because the cell store is dropped
the moment a sheet fills (generator `_flush_sheet`) while a published sheet is
immutable and exists for every tier.

Pure Pillow, no numpy: box-downscale, `ImageChops.difference`, a `point()`
threshold, and a box resize to the grid turn "fraction of this cell's pixels
over T" into one pixel per grid cell.

Honesty rules (spec §3.2):

* A frame with no contiguous predecessor gets `STATUS_NO_BASIS`, never a grid
  -- a recording gap must not read as "everything changed" or "nothing did".
* A whole-frame brightness jump (cloud, IR switch-over) gets
  `STATUS_GLOBAL_CHANGE` and an empty grid, like Frigate's lightning_threshold.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageChops, ImageStat

MAGIC = b"MCHG"
VERSION = 1
#: magic, version, grid_w, grid_h, levels, count, flags, reserved
_HEADER = struct.Struct("<4sBBBBHHI")
HEADER_SIZE = _HEADER.size  # 16
#: status|regime, score, hot
_RECORD_HEAD = struct.Struct("<BBH")
RECORD_HEAD_SIZE = _RECORD_HEAD.size

STATUS_OK = 0
STATUS_NO_BASIS = 1
STATUS_GLOBAL_CHANGE = 2
_STATUS_MASK = 0x03
#: Bit 7 of the status byte: the frame looked like night (IR or dark).
NIGHT_BIT = 0x80

FLAG_POOLED = 0x01

#: Work image is SUPERSAMPLE x the grid in each dimension: enough pixels per
#: cell for a fraction to mean something, few enough to stay cheap.
SUPERSAMPLE = 4


@dataclass(frozen=True)
class ChangeParams:
    grid_w: int = 48
    levels: tuple[int, ...] = (12, 25, 50)
    min_fraction: float = 0.04
    global_jump_ratio: float = 1.4
    #: Night = mean saturation below this (IR frames are near-grey) or mean
    #: luma below `night_luma`.
    night_saturation: float = 12.0
    night_luma: float = 40.0


def grid_shape(cell_w: int, cell_h: int, grid_w: int) -> tuple[int, int]:
    """Grid follows the cell's aspect so grid cells stay ~square: 48x27 for
    16:9, 48x36 for 4:3."""
    return grid_w, max(1, round(grid_w * cell_h / cell_w))


def record_size(grid_w: int, grid_h: int) -> int:
    return _RECORD_HEAD.size + (grid_w * grid_h * 2 + 7) // 8


@dataclass(frozen=True)
class Prepared:
    """One frame reduced to what comparison needs."""

    luma: Image.Image  # "L", (grid_w*SUPERSAMPLE, grid_h*SUPERSAMPLE)
    mean: float
    night: bool


@dataclass(frozen=True)
class Record:
    status: int
    night: bool
    #: One value per grid cell, row-major, 0..len(levels). Empty unless
    #: status == STATUS_OK.
    cells: bytes

    @property
    def score(self) -> int:
        return max(self.cells) if self.cells else 0

    @property
    def hot(self) -> int:
        return sum(1 for v in self.cells if v)


def prepare(frame: Image.Image, grid_w: int, grid_h: int, params: ChangeParams) -> Prepared:
    rgb = frame.convert("RGB")
    work = (grid_w * SUPERSAMPLE, grid_h * SUPERSAMPLE)
    luma = rgb.convert("L").resize(work, Image.Resampling.BOX)
    mean = ImageStat.Stat(luma).mean[0]
    sat = ImageStat.Stat(
        rgb.resize((grid_w, grid_h), Image.Resampling.BOX).convert("HSV").getchannel("S")
    ).mean[0]
    night = sat < params.night_saturation or mean < params.night_luma
    return Prepared(luma=luma, mean=mean, night=night)


def compare(prev: Prepared | None, cur: Prepared, params: ChangeParams) -> Record:
    """Change grid of `cur` against `prev` (None = no contiguous predecessor)."""
    if prev is None:
        return Record(STATUS_NO_BASIS, cur.night, b"")
    lo, hi = sorted((max(prev.mean, 1.0), max(cur.mean, 1.0)))
    if hi / lo > params.global_jump_ratio:
        return Record(STATUS_GLOBAL_CHANGE, cur.night, b"")
    # Normalise brightness so a slow exposure drift doesn't light the grid.
    ratio = max(cur.mean, 1.0) / max(prev.mean, 1.0)
    base = prev.luma if abs(ratio - 1.0) < 0.01 else prev.luma.point(
        [min(255, round(v * ratio)) for v in range(256)]
    )
    diff = ImageChops.difference(cur.luma, base)
    w, h = cur.luma.size
    gw, gh = w // SUPERSAMPLE, h // SUPERSAMPLE
    floor = round(params.min_fraction * 255)
    out = bytearray(gw * gh)
    for level, threshold in enumerate(params.levels, start=1):
        mask = diff.point([255 if v > threshold else 0 for v in range(256)])
        frac = mask.resize((gw, gh), Image.Resampling.BOX).tobytes()
        hit = False
        for i, f in enumerate(frac):
            if f >= floor and f > 0:
                out[i] = level
                hit = True
        if not hit:
            break  # higher thresholds can only hit a subset
    return Record(STATUS_OK, cur.night, bytes(out))


def _pack(cells: bytes) -> bytes:
    packed = bytearray((len(cells) * 2 + 7) // 8)
    for i, v in enumerate(cells):
        packed[i >> 2] |= (v & 0x03) << ((i & 3) * 2)
    return bytes(packed)


def _unpack(packed: bytes, n: int) -> bytes:
    return bytes((packed[i >> 2] >> ((i & 3) * 2)) & 0x03 for i in range(n))


def encode(
    records: Sequence[Record], grid_w: int, grid_h: int, levels: int, *, flags: int = 0
) -> bytes:
    n = grid_w * grid_h
    empty = bytes(n)
    parts = [_HEADER.pack(MAGIC, VERSION, grid_w, grid_h, levels, len(records), flags, 0)]
    for r in records:
        cells = r.cells or empty
        status = (r.status & _STATUS_MASK) | (NIGHT_BIT if r.night else 0)
        parts.append(_RECORD_HEAD.pack(status, r.score, r.hot))
        parts.append(_pack(cells))
    return b"".join(parts)


@dataclass(frozen=True)
class Blob:
    grid_w: int
    grid_h: int
    levels: int
    flags: int
    records: list[Record]


def decode(data: bytes, *, limit: int | None = None) -> Blob:
    magic, version, gw, gh, levels, count, flags, _ = _HEADER.unpack_from(data, 0)
    if magic != MAGIC or version != VERSION:
        raise ValueError(f"not a change blob (magic={magic!r}, version={version})")
    n = gw * gh
    size = record_size(gw, gh)
    if limit is not None:
        count = min(count, limit)
    if len(data) < HEADER_SIZE + count * size:
        raise ValueError("change blob truncated")
    records = []
    off = HEADER_SIZE
    for _ in range(count):
        status, _score, _hot = _RECORD_HEAD.unpack_from(data, off)
        st = status & _STATUS_MASK
        packed = data[off + _RECORD_HEAD.size : off + size]
        cells = _unpack(packed, n) if st == STATUS_OK else b""
        records.append(Record(st, bool(status & NIGHT_BIT), cells))
        off += size
    return Blob(gw, gh, levels, flags, records)


def truncate(data: bytes, count: int) -> bytes:
    """The first `count` records of a blob, re-headed: what the immutable
    `{start}-{interval}-{count}.chg` URL serves (records never change once
    written, so this is stable)."""
    magic, version, gw, gh, levels, have, flags, res = _HEADER.unpack_from(data, 0)
    count = min(count, have)
    size = record_size(gw, gh)
    head = _HEADER.pack(magic, version, gw, gh, levels, count, flags, res)
    return head + data[HEADER_SIZE : HEADER_SIZE + count * size]


def header(data: bytes) -> tuple[int, int, int, int, int]:
    """(grid_w, grid_h, levels, count, flags) of a blob."""
    magic, version, gw, gh, levels, count, flags, _ = _HEADER.unpack_from(data, 0)
    if magic != MAGIC or version != VERSION:
        raise ValueError(f"not a change blob (magic={magic!r}, version={version})")
    return gw, gh, levels, count, flags


def append(
    existing: bytes | None,
    records: Sequence[Record],
    grid_w: int,
    grid_h: int,
    levels: int,
    *,
    flags: int = 0,
) -> bytes:
    """`existing` with `records` appended (existing records are kept byte for
    byte -- they are never recomputed)."""
    if not existing:
        return encode(records, grid_w, grid_h, levels, flags=flags)
    gw, gh, lv, count, fl = header(existing)
    if (gw, gh, lv) != (grid_w, grid_h, levels):
        raise ValueError("cannot append records of a different grid geometry")
    body = existing[HEADER_SIZE : HEADER_SIZE + count * record_size(gw, gh)]
    tail = encode(records, grid_w, grid_h, levels)[HEADER_SIZE:]
    head = _HEADER.pack(MAGIC, VERSION, gw, gh, lv, count + len(records), fl, 0)
    return head + body + tail


def iter_packed(data: bytes) -> Iterator[tuple[int, bool, int, int]]:
    """(status, night, score, grid_bits) per record, without unpacking cells.

    `grid_bits` is the packed grid as one little-endian int: cell i's level
    sits at bits 2i..2i+1, so whole-grid questions ("how many cells at >= 2
    inside this region") are a few big-int operations (`cells_at_level`)
    instead of a Python loop over ~1,300 cells per frame.
    """
    gw, gh, _, count, _ = header(data)
    size = record_size(gw, gh)
    head = _RECORD_HEAD.size
    off = HEADER_SIZE
    for _ in range(count):
        status, score, _hot = _RECORD_HEAD.unpack_from(data, off)
        bits = int.from_bytes(data[off + head : off + size], "little")
        yield status & _STATUS_MASK, bool(status & NIGHT_BIT), score, bits
        off += size


def low_bits_mask(cells: Sequence[int] | range) -> int:
    """Mask int with bit 2i set for each cell index i (for `cells_at_level`)."""
    m = 0
    for i in cells:
        m |= 1 << (2 * i)
    return m


def cells_at_level(grid_bits: int, level: int, mask: int) -> int:
    """Number of cells under `mask` (a `low_bits_mask`) at >= `level` (1..3)."""
    hi = grid_bits >> 1
    if level <= 1:
        hit = grid_bits | hi
    elif level == 2:
        hit = hi
    else:
        hit = grid_bits & hi
    return (hit & mask).bit_count()


def sheet_cells(
    path: Path,
    *,
    cols: int,
    cell_w: int,
    cell_h: int,
    indices: Sequence[int],
    scale: float = 0.5,
) -> Iterator[tuple[int, Image.Image]]:
    """Crop cells out of a published sheet image.

    JPEG `draft` decodes at a reduced DCT scale (here half), which is several
    times cheaper than a full decode and still far above the work image's
    resolution (192x108 at a 48-wide grid).
    """
    with Image.open(path) as im:
        full_w = im.size[0]
        im.draft("RGB", (round(im.size[0] * scale), round(im.size[1] * scale)))
        im = im.convert("RGB")
        k = im.size[0] / full_w
        cw, ch = cell_w * k, cell_h * k
        for idx in indices:
            row, col = divmod(idx, cols)
            box = (round(col * cw), round(row * ch), round((col + 1) * cw), round((row + 1) * ch))
            yield idx, im.crop(box)
