#!/usr/bin/env python3
"""
psp-zero - a from-scratch PlayStation Portable emulator lab. $0, zero dependencies.

Built the way emulators are actually built: byte by byte, from the metal up.
No emulator libraries. The PSP's CPU is a MIPS32 (Allegrex) and everything
here is written against the raw formats:

  windowed shell    pspzero.bat          CPU + VRAM + display @ 60 fps,
                                         running hand-assembled MIPS machine
                                         code (playable pong, starfield)
  open an ISO       press O in the shell - parses real PSP game images
                                         (ISO9660 / CSO), reads title, game
                                         ID, renders the game's icon
  terminal tools    pspzero-cli.bat      inspect / icon / sfo / dis / run

Homebrew EBOOTs run for real: press O and open a homebrew EBOOT.PBP - the PRX
loader + relocations + ~100 PSP SDK imports (HLE) execute genuine compiler-built
MIPS code. Encrypted EBOOT.BINs decrypt too: the PSP's kirk crypto engine is
ported from the open-source implementations (libkirk / pspdecrypt), so retail
and PSN payloads unpack to their ELF - what still limits retail games is the
GE/GPU and the rest of the SDK, not the crypto. See README for details.

Usage (terminal tools):
  pspzero.py boot GAME.iso               decrypt + boot a game's EBOOT.BIN
  pspzero.py boot EBOOT.PBP --frames 120 run a homebrew / PSN EBOOT headless
  pspzero.py inspect GAME.iso            image type, file tree, metadata
  pspzero.py icon GAME.iso --save DIR    render the game icon in the terminal
  pspzero.py sfo GAME.iso                full PARAM.SFO dump
  pspzero.py dis FILE --base 0x10000     disassemble MIPS32 machine code
  pspzero.py run demo pong --frames 300  execute a demo on the CPU core
  pspzero.py run FILE --base 0x0         execute a raw machine code file
"""

import argparse
import hashlib
import math
import os
import struct
import sys
import time
import zlib

# ---------------------------------------------------------------- colors ----
class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    CYAN = "\033[36m"
    YELLOW = "\033[33m"


def _color_ok():
    return bool(sys.stdout.isatty() and not os.environ.get("NO_COLOR"))


def _enable_windows_vt():
    if os.name == "nt":
        try:
            import ctypes

            k = ctypes.windll.kernel32
            h = k.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if k.GetConsoleMode(h, ctypes.byref(mode)):
                k.SetConsoleMode(h, mode.value | 0x0004)
        except Exception:
            pass


def paint(text, *codes):
    if not _color_ok():
        return text
    return "".join(codes) + text + C.RESET


def ok(text):
    return paint(text, C.GREEN)


def err(text):
    return paint(text, C.RED)


def hint(text):
    return paint(text, C.DIM)


# ------------------------------------------------------- ISO9660 / CSO -------
class IsoError(Exception):
    pass


class IsoReader:
    """Reads sectors from .iso images and .cso (compressed ISO) images and
    walks the ISO9660 filesystem inside - the format UMD game images use."""

    SECTOR = 2048

    def __init__(self, path):
        self.path = str(path)
        self.f = open(path, "rb")
        head = self.f.read(24)
        if head[:4] == b"CISO":
            self.cso = True
            hdr_size = struct.unpack_from("<I", head, 4)[0]
            total, block_size = struct.unpack_from("<QI", head, 8)
            if block_size != self.SECTOR:
                raise IsoError("unsupported CSO block size {}".format(block_size))
            # CSO header: magic@0, hdr_size@4, total@8, block_size@16,
            # version@20, align@21
            self.align_shift = head[21]
            self.f.seek(hdr_size)
            n = (total + block_size - 1) // block_size
            raw = self.f.read(4 * (n + 1))
            if len(raw) < 4 * (n + 1):
                raise IsoError("truncated CSO index")
            self.index = struct.unpack("<{}I".format(n + 1), raw)
            self.total = total
            self.nblocks = n
        else:
            self.cso = False
            self.f.seek(0, 2)
            self.total = self.f.tell()
        self._parse_iso9660()

    def _sector(self, n):
        if self.cso:
            if n >= self.nblocks:
                return b"\x00" * self.SECTOR
            off = (self.index[n] & 0x7FFFFFFF) << self.align_shift
            nxt = (self.index[n + 1] & 0x7FFFFFFF) << self.align_shift
            self.f.seek(off)
            blob = self.f.read(nxt - off)
            if self.index[n] & 0x80000000:
                blob = zlib.decompress(blob)
            if len(blob) < self.SECTOR:
                raise IsoError("short CSO block at sector {}".format(n))
            return blob[: self.SECTOR]
        self.f.seek(n * self.SECTOR)
        return self.f.read(self.SECTOR)

    def read_extent(self, lba, size):
        out = bytearray()
        remaining = size
        n = lba
        while remaining > 0:
            out += self._sector(n)
            remaining -= self.SECTOR
            n += 1
        return bytes(out[:size])

    def _parse_iso9660(self):
        pvd = self._sector(16)
        if pvd[1:6] != b"CD001" or pvd[0] != 1:
            raise IsoError("not an ISO9660 image (bad volume descriptor)")
        self.volume_id = pvd[40:72].decode("ascii", "replace").strip()
        self.root = self._record(pvd[156:190])
        self.use_joliet = False
        try:
            svd = self._sector(17)
            if svd[1:6] == b"CD001" and svd[0] == 2 and svd[88:91] in (
                b"%/@",
                b"%/C",
                b"%/E",
            ):
                self.use_joliet = True
                self.root = self._record(svd[156:190])
        except IsoError:
            pass

    @staticmethod
    def _record(b):
        return {
            "lba": struct.unpack_from("<I", b, 2)[0],
            "size": struct.unpack_from("<I", b, 10)[0],
        }

    def _iter_dir(self, lba, size):
        buf = self.read_extent(
            lba, max(1, (size + self.SECTOR - 1) // self.SECTOR) * self.SECTOR
        )
        pos = 0
        while pos < len(buf):
            rlen = buf[pos]
            if rlen == 0:
                pos = (pos // self.SECTOR + 1) * self.SECTOR
                continue
            rec = buf[pos : pos + rlen]
            pos += rlen
            nlen = rec[32]
            name = rec[33 : 33 + nlen]
            if nlen == 1 and name[0] in (0, 1):
                continue  # . / ..
            if self.use_joliet:
                name = name.decode("utf-16-be", "replace")
            else:
                name = name.decode("ascii", "replace").split(";")[0].rstrip(".")
            yield (
                name,
                bool(rec[25] & 2),
                struct.unpack_from("<I", rec, 2)[0],
                struct.unpack_from("<I", rec, 10)[0],
            )

    def find(self, path):
        """Locate 'PSP_GAME/PARAM.SFO' style paths (case-insensitive)."""
        parts = [p for p in path.upper().split("/") if p]
        cur = dict(self.root, dir=True, name="")
        for i, part in enumerate(parts):
            found = None
            for name, is_dir, lba, size in self._iter_dir(cur["lba"], cur["size"]):
                if name.upper() == part:
                    found = {"lba": lba, "size": size, "dir": is_dir, "name": name}
                    break
            if not found:
                raise IsoError("not found in image: " + "/".join(parts[: i + 1]))
            cur = found
        return cur

    def walk(self, path="", depth=0):
        """Yield (relpath, is_dir, size) for every file in the image."""
        base = self.root if not path else self.find(path)
        for name, is_dir, lba, size in self._iter_dir(base["lba"], base["size"]):
            rel = (path + "/" + name) if path else name
            if is_dir:
                yield rel, True, size
                yield from self.walk(rel, depth + 1)
            else:
                yield rel, False, size

    def listdir(self, path=""):
        """One directory level: sorted [(name, is_dir, lba, size)]."""
        base = self.root if not path else self.find(path)
        out = [(name, is_dir, lba, size)
               for name, is_dir, lba, size in self._iter_dir(base["lba"], base["size"])]
        out.sort(key=lambda r: r[0].upper())
        return out


class _IsoFile:
    """File-like window over one extent of an ISO/CSO image - what
    disc0:/ sceIoOpen handles return. Sector reads stay lazy so huge
    game files stream instead of loading whole."""
    _CACHE = 64  # sectors kept per handle

    def __init__(self, iso, lba, size):
        self._iso = iso
        self._lba = lba
        self._size = size
        self._pos = 0
        self._cache_blk = -1
        self._cache = b""

    def _read_sector_run(self, start, n):
        out = bytearray()
        pos = start
        want = n
        while want > 0:
            blk, off = divmod(pos, self._iso.SECTOR)
            if self._cache_blk != blk:
                self._cache = self._iso.read_extent(
                    self._lba + blk, self._CACHE * self._iso.SECTOR)
                self._cache_blk = blk
            take = min(len(self._cache) - off, want)
            if take <= 0:
                break
            out += self._cache[off:off + take]
            pos += take
            want -= take
        return bytes(out)

    def read(self, n=-1):
        if self._pos >= self._size:
            return b""
        want = self._size - self._pos if n is None or n < 0 else min(n, self._size - self._pos)
        data = self._read_sector_run(self._pos, want)
        self._pos += len(data)
        return data

    def seek(self, off, whence=0):
        if whence == 1:
            off = self._pos + off
        elif whence == 2:
            off = self._size + off
        self._pos = max(0, min(off, self._size))
        return self._pos

    def tell(self):
        return self._pos

    def seekable(self):
        return True

    def close(self):
        pass


def parse_sfo(data):
    """PARAM.SFO - the metadata file inside every PSP game image."""
    if len(data) < 20 or data[:4] != b"\x00PSF":
        raise IsoError("not a PARAM.SFO (bad magic)")
    key_start, data_start, count = struct.unpack_from("<III", data, 8)
    out = {}
    for i in range(count):
        koff, typ, vsize, _vmax, doff = struct.unpack_from("<HHIII", data, 20 + 16 * i)
        kend = data.index(b"\x00", key_start + koff)
        key = data[key_start + koff : kend].decode("utf-8", "replace")
        raw = data[data_start + doff : data_start + doff + vsize]
        if typ == 4 and vsize == 4:
            out[key] = struct.unpack("<I", raw)[0]
        else:
            out[key] = raw.split(b"\x00")[0].decode("utf-8", "replace")
    return out


# ------------------------------------------------------------------ PNG -----
def decode_png(data):
    """Minimal pure-Python PNG decoder (8-bit gray/RGB/RGBA/palette, no
    interlace) - enough for PSP icons (ICON0.PNG). Returns rows of (r,g,b)."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise IsoError("not a PNG")
    pos = 8
    nch = width = height = ctype = None
    palette = []
    idat = bytearray()
    while pos + 8 <= len(data):
        ln, typ = struct.unpack_from(">I4s", data, pos)
        pos += 8
        chunk = data[pos : pos + ln]
        pos += ln + 4
        if typ == b"IHDR":
            width, height, depth, ctype, _comp, _filt, inter = struct.unpack(
                ">IIBBBBB", chunk
            )
            if depth != 8 or inter != 0:
                raise IsoError(
                    "unsupported PNG (bit depth {} interlace {})".format(depth, inter)
                )
            if ctype not in (0, 2, 3, 6):
                raise IsoError("unsupported PNG color type {}".format(ctype))
            nch = {0: 1, 2: 3, 3: 1, 6: 4}[ctype]
        elif typ == b"PLTE":
            palette = [tuple(chunk[i : i + 3]) for i in range(0, len(chunk), 3)]
        elif typ == b"IDAT":
            idat += chunk
        elif typ == b"IEND":
            break
    if width is None:
        raise IsoError("PNG missing IHDR")
    raw = zlib.decompress(bytes(idat))
    stride = width * nch
    px = bytearray(height * stride)
    prev = bytearray(stride)
    p = 0
    for y in range(height):
        f = raw[p]
        p += 1
        line = bytearray(raw[p : p + stride])
        p += stride
        if f == 1:
            for i in range(nch, stride):
                line[i] = (line[i] + line[i - nch]) & 255
        elif f == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 255
        elif f == 3:
            for i in range(stride):
                a = line[i - nch] if i >= nch else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 255
        elif f == 4:
            for i in range(stride):
                a = line[i - nch] if i >= nch else 0
                b = prev[i]
                c = prev[i - nch] if i >= nch else 0
                pp = a + b - c
                pa, pb, pc = abs(pp - a), abs(pp - b), abs(pp - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 255
        px[y * stride : (y + 1) * stride] = line
        prev = line
    rows = []
    for y in range(height):
        row = []
        base = y * stride
        for x in range(width):
            i = base + x * nch
            if ctype == 0:
                v = px[i]
                row.append((v, v, v))
            elif ctype == 3:
                row.append(palette[px[i]] if px[i] < len(palette) else (0, 0, 0))
            else:
                row.append((px[i], px[i + 1], px[i + 2]))
        rows.append(row)
    return rows


def encode_png(rows, level=6):
    """Rows of (r,g,b) -> PNG bytes (screenshots + the GUI's frame blit)."""
    h = len(rows)
    w = len(rows[0])
    raw = bytearray()
    for row in rows:
        raw.append(0)
        for r, g, b in row:
            raw.append(r)
            raw.append(g)
            raw.append(b)

    def chunk(typ, data):
        return (
            struct.pack(">I", len(data))
            + typ
            + data
            + struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw), level))
        + chunk(b"IEND", b"")
    )


def encode_png_flat(w, h, rgb, level=1):
    """w*h*3 RGB bytes -> PNG bytes. Same encoder as encode_png but fed with
    a flat pixel buffer straight from vram_to_ppm, so the GUI's PNG-fallback
    blit never builds Python row tuples."""
    stride = w * 3
    raw = bytearray(h * (stride + 1))
    p = 0
    for y in range(h):
        p += 1  # filter type 0 (None) per scanline
        raw[p : p + stride] = rgb[y * stride : (y + 1) * stride]
        p += stride

    def chunk(typ, data):
        return (
            struct.pack(">I", len(data))
            + typ
            + data
            + struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw), level))
        + chunk(b"IEND", b"")
    )


def icon_to_ascii(rows, cols=60, color=True):
    """Render decoded PNG rows as terminal art (truecolor half-blocks)."""
    h = len(rows)
    w = len(rows[0])
    cell = w / float(cols)
    out_lines = []
    for cy in range(0, h, 2):
        line = []
        for cx in range(cols):
            x = min(w - 1, int(cx * cell))
            top = rows[cy][x]
            bot = rows[min(h - 1, cy + 1)][x]
            if color and _color_ok():
                line.append(
                    "\x1b[38;2;{};{};{}m\x1b[48;2;{};{};{}m\u2580".format(
                        top[0], top[1], top[2], bot[0], bot[1], bot[2]
                    )
                )
            else:
                lum = (3 * top[0] + 6 * top[1] + top[2]) // 10
                line.append(" .:-=+*#%@"[min(9, lum * 10 // 256)])
        line.append("\x1b[0m" if color and _color_ok() else "")
        out_lines.append("".join(line))
    return "\n".join(out_lines)


# ------------------------------------------------------------- memory -------
class MemError(Exception):
    pass


class Memory:
    """PSP-style address space (simplified): one flat RAM covering the kernel
    window (demos live at 0x00010000) AND the user window 0x08800000-0x09FFFFFF
    where real EBOOTs load, plus VRAM at 0x04000000 with its kseg mirrors
    (0x44000000 cached-kernel, 0xA4000000 uncached - pspsdk's debug screen
    draws through 0x44000000). Little-endian, like the PSP."""

    def __init__(self):
        self.ram = bytearray(0x0A000000)   # 160 MB: 0x00000000-0x09FFFFFF
        self.vram = bytearray(2 * 1024 * 1024)

    def _sel(self, addr, n):
        a = addr & 0xFFFFFFFF
        if a & 0x80000000:                # kseg0/kseg1 -> physical address
            a &= 0x1FFFFFFF
        if a & 0x04000000:                # VRAM physical window incl. mirrors
            voff = a & 0x01FFFFFF
            if voff <= len(self.vram) - n:
                return self.vram, voff
            raise MemError("segfault: 0x%08X is not mapped" % (addr & 0xFFFFFFFF))
        if 0 <= a <= len(self.ram) - n:
            return self.ram, a
        raise MemError("segfault: 0x%08X is not mapped" % (addr & 0xFFFFFFFF))

    def r8(self, a):
        buf, off = self._sel(a, 1)
        return buf[off]

    def r16(self, a):
        if a & 1:
            raise MemError("unaligned read16 at 0x%08X" % a)
        buf, off = self._sel(a, 2)
        return buf[off] | (buf[off + 1] << 8)

    def r32(self, a):
        if a & 3:
            raise MemError("unaligned read32 at 0x%08X" % a)
        buf, off = self._sel(a, 4)
        return buf[off] | (buf[off + 1] << 8) | (buf[off + 2] << 16) | (buf[off + 3] << 24)

    def w8(self, a, v):
        buf, off = self._sel(a, 1)
        buf[off] = v & 0xFF

    def w16(self, a, v):
        if a & 1:
            raise MemError("unaligned write16 at 0x%08X" % a)
        buf, off = self._sel(a, 2)
        buf[off] = v & 0xFF
        buf[off + 1] = (v >> 8) & 0xFF

    def w32(self, a, v):
        if a & 3:
            raise MemError("unaligned write32 at 0x%08X" % a)
        buf, off = self._sel(a, 4)
        buf[off] = v & 0xFF
        buf[off + 1] = (v >> 8) & 0xFF
        buf[off + 2] = (v >> 16) & 0xFF
        buf[off + 3] = (v >> 24) & 0xFF


# ----------------------------------------------------------------- cpu ------
REG_NAMES = (
    "zero at v0 v1 a0 a1 a2 a3 t0 t1 t2 t3 t4 t5 t6 t7 "
    "s0 s1 s2 s3 s4 s5 s6 s7 t8 t9 k0 k1 gp sp fp ra"
).split()
REG = {n: i for i, n in enumerate(REG_NAMES)}

LOAD_BASE = 0x00010000
STACK_TOP = 0x00800000
INPUT_ADDR = 0x00000F00
VRAM_BASE = 0x04000000
DEMO_WIDTH = 120
DEMO_HEIGHT = 68


class CpuError(Exception):
    pass


def _s32(v):
    return v - 0x100000000 if v & 0x80000000 else v


def _s16(v):
    return v - 0x10000 if v & 0x8000 else v


# ------------------------------------------------------------ vfpu utils ----
# Float<->bits conversions and shared VFPU helpers. The vector file stores
# every register as a raw u32 so integer lanes survive round trips exactly.

def _vf32(bits):
    try:
        return struct.unpack("<f", struct.pack("<I", bits & 0xFFFFFFFF))[0]
    except (struct.error, OverflowError):
        return 0.0


def _vbits(f):
    try:
        return struct.unpack("<I", struct.pack("<f", f))[0]
    except (struct.error, OverflowError):
        return 0x7FC00000 if f != f else 0


def _fadd(a, b):
    return a + b


def _fsub(a, b):
    return a - b


def _fmul(a, b):
    try:
        return a * b
    except OverflowError:
        return math.copysign(math.inf, a)


def _fdiv(a, b):
    try:
        return a / b
    except ZeroDivisionError:
        if a == 0 or a != a:
            return float("nan")
        return math.copysign(math.inf, a) * math.copysign(1.0, b)


def _fsum(vals):
    return sum(vals)


def _vfpu_size(op):
    """1=scalar, 2=pair, 3=triple, 4=quad (bits 7 and 15)."""
    return 1 + ((op >> 7) & 1) + ((op >> 14) & 2)


def _vfpu_msize(op):
    return _vfpu_size(op)


def _vfpu_vregs(reg, size):
    """Physical v[] indices for a vector, GetVectorRegs() convention:
    index = mtx*4 + col + row*32 (transposed vectors run along rows)."""
    mtx = (reg >> 2) & 7
    col = reg & 3
    if size == 1:
        return [mtx * 4 + col + (((reg >> 5) & 3) * 32)]
    row = ((reg >> 5) & 2) if size in (2, 4) else ((reg >> 6) & 1)
    trans = (reg >> 5) & 1
    out = []
    for i in range(size):
        r = (row + i) & 3
        if trans:
            out.append(mtx * 4 + r + col * 32)
        else:
            out.append(mtx * 4 + col + r * 32)
    return out


def _vfpu_mregs(reg, side):
    """Physical v[] indices for a side x side matrix, row-major out."""
    mtx = (reg >> 2) & 7
    col = reg & 3
    trans = (reg >> 5) & 1
    row = ((reg >> 5) & 2) if side in (2, 4) else ((reg >> 6) & 1)
    out = []
    for a in range(side):
        for b in range(side):
            ra = (row + a) & 3
            cb = (col + b) & 3
            if trans:
                out.append(mtx * 4 + ra + cb * 32)
            else:
                out.append(mtx * 4 + cb + ra * 32)
    return out


def _vfpu_prefix_st(prefix, lanes, size, invalid=0):
    """Apply an S or T prefix to raw-bit lanes. Passthru = 0xE4."""
    if prefix == 0xE4 or not prefix:
        return lanes
    n = len(lanes)
    orig = list(lanes) + [invalid] * max(0, 4 - n)
    out = []
    for i in range(n):
        swz = (prefix >> (i * 2)) & 3
        ab = (prefix >> (8 + i)) & 1
        const = (prefix >> (12 + i)) & 1
        neg = (prefix >> (16 + i)) & 1
        if const:
            out.append(_VFPU_PFX_CONST[swz + (ab << 2)])
        else:
            v = orig[swz] if swz < len(orig) else invalid
            if ab:
                v &= 0x7FFFFFFF
            out.append(v)
        if neg:
            out[-1] ^= 0x80000000
    return out


def _vfpu_prefix_d(prefix, lanes, size, only_mask=False):
    """Apply the D prefix: saturation per lane (1 = 0..1, 3 = -1..1)."""
    if not prefix:
        return lanes
    out = list(lanes)
    for i in range(min(size, len(out))):
        sat = (prefix >> (i * 2)) & 3
        if only_mask:
            continue
        if sat == 1:
            v = _vf32(out[i])
            if v != v:
                continue
            out[i] = _vbits(max(0.0, min(v, 1.0)))
        elif sat == 3:
            v = _vf32(out[i])
            if v != v:
                continue
            out[i] = _vbits(max(-1.0, min(v, 1.0)))
    return out


def _vfpu_rewrite(prefix, remove, swz=None, negs=None):
    """Force-set swizzle/constant bits on an existing prefix (VFPURewrite
    prefix semantics: 'remove' clears fields, swz replaces the 2-bit codes)."""
    p = prefix & ~remove if remove else 0
    if swz:
        for i, s in enumerate(swz[:4]):
            p = (p & ~(3 << (i * 2))) | ((s & 3) << (i * 2))
    if negs:
        for i, v in enumerate(negs[:4]):
            p = (p & ~(1 << (16 + i))) | ((1 if v else 0) << (16 + i))
    return p


def _vfpu_last_lane_invalid(sctrl):
    return (sctrl & 3) != 0 and (sctrl & (1 << 12)) == 0


def _vfpu_dot_result(v):
    """VFPU dot-family NaN/zero canonicalization."""
    bits = _vbits(v)
    if bits & 0x7F800000 == 0x7F800000 and bits & 0x007FFFFF:
        return 0x7F800001
    if bits & 0x7F800000 == 0:
        return bits & 0xFF800000
    return bits


def _vfpu_minmax_key(bits):
    """Ordering for vmin/vmax/vsrt: sign-magnitude on the bit pattern."""
    return (bits & 0x7FFFFFFF) if not (bits & 0x80000000) else \
        (~bits) & 0xFFFFFFFF


def _vfpu_sincos(ang):
    """VFPU quarter-wave sin/cos: input in pi/2 units, exact at 0/1/2/3."""
    a = ang - math.floor(ang * 0.25) * 4.0
    if a == 0.0:
        return 0.0, 1.0
    if a == 1.0:
        return 1.0, 0.0
    if a == 2.0:
        return 0.0, -1.0
    if a == 3.0:
        return -1.0, 0.0
    r = a * (math.pi / 2)
    return math.sin(r), math.cos(r)


def _vfpu_h2f_bits(h):
    """Half-float (IEEE 754 binary16) -> float bits."""
    h &= 0xFFFF
    sign = (h >> 15) & 1
    exp = (h >> 10) & 31
    frac = h & 0x3FF
    if exp == 0:
        if frac == 0:
            f = 0.0
        else:
            f = frac * (2.0 ** -24)
        return _vbits(-f if sign else f)
    if exp == 31:
        return _vbits(float("nan")) if frac else \
            _vbits(math.inf if not sign else -math.inf)
    f = (1 + frac / 1024.0) * (2.0 ** (exp - 15))
    return _vbits(-f if sign else f)


def _vfpu_f2h_bits(f):
    """Float -> half-float bits (nearest, ties to even)."""
    b = _vbits(f)
    sign = (b >> 16) & 0x8000
    ab = b & 0x7FFFFFFF
    exp = (ab >> 23) & 0xFF
    frac = ab & 0x7FFFFF
    if exp == 0xFF:
        return sign | 0x7C00 | (1 if frac else 0)
    if exp > 0x70 + 31:
        return sign | 0x7C00  # overflow -> inf
    if exp < 0x70:
        if exp < 0x66:
            return sign
        # subnormal half
        shift = 0x6E - exp
        mant = (frac | 0x800000) >> (shift + 13) if shift < 10 else 0
        return sign | (mant & 0x3FF)
    e = exp - 0x70
    m = frac >> 13
    # round to nearest
    rem = frac & 0x1FFF
    if rem > 0x1000 or (rem == 0x1000 and (m & 1)):
        m += 1
        if m > 0x3FF:
            m = 0
            e += 1
    return sign | ((e + 1) << 10) | m


_VFPU_PFX_CONST = (
    0,                                        # 0.0
    0x3F800000,                               # 1.0
    0x40000000,                               # 2.0
    0x3F000000,                               # 0.5
    0x40400000,                               # 3.0
    _vbits(1.0 / 3.0),                        # 1/3
    0x3E800000,                               # 1/4
    _vbits(1.0 / 6.0),                        # 1/6
    0,                                        # -0.0
    0xBF800000,                               # -1.0
    0xC0000000,                               # -2.0
    0xBF000000,                               # -0.5
    0xC0400000,                               # -3.0
    _vbits(-1.0 / 3.0),
    0xBE800000,                               # -1/4
    _vbits(-1.0 / 6.0),
)

_VFPU_CST = (
    0.0,
    3.402823466e38,          # float max
    2.0 ** 0.5,
    2.0 ** -0.5,
    2.0 / math.sqrt(math.pi),
    2.0 / math.pi,
    1.0 / math.pi,
    math.pi / 4,
    math.pi / 2,
    math.pi,
    math.e,
    1.0 / math.log(2.0),     # log2(e)
    1.0 / math.log(10.0),    # log10(e)
    math.log(2.0),
    math.log(10.0),
    2.0 * math.pi,
    math.pi / 6,
    math.log10(2.0),
    math.log(10.0) / math.log(2.0),
    3.0 ** 0.5 / 2.0,
) + (0.0,) * 12

_VFPU_V2 = {
    16: lambda x: _vbits(_fdiv(1.0, x)),
    17: lambda x: _vbits(_fdiv(1.0, x ** 0.5) if x >= 0 else float("nan")),
    18: None,  # filled below (quarter-wave sin)
    19: None,
    20: lambda x: _vbits(2.0 ** x if x < 128 else math.inf),
    21: lambda x: _vbits(math.log2(x) if x > 0 else float("-inf")),
    22: lambda x: _vbits(x ** 0.5 if x >= 0 else float("nan")),
    23: lambda x: _vbits(math.asin(max(-1.0, min(1.0, x))) / (math.pi / 2)),
    24: lambda x: 0x80000000 | (_vbits(_fdiv(1.0, x)) & 0x7FFFFFFF),
    26: lambda x: 0x80000000 | (_VFPU_V2[18](x) & 0x7FFFFFFF),
    28: lambda x: _vbits(_fdiv(1.0, 2.0 ** x) if x > -128 else 0.0),
}


def _vfpu_sin_q(x):
    a = x - math.floor(x * 0.25) * 4.0
    if a == 0.0:
        return 0.0
    if a == 1.0:
        return 1.0
    if a == 2.0:
        return 0.0
    if a == 3.0:
        return -1.0
    return math.sin(a * (math.pi / 2))


_VFPU_V2[18] = lambda x: _vbits(_vfpu_sin_q(x))
_VFPU_V2[19] = lambda x: _vbits(math.cos(x * (math.pi / 2)))


_VFPU_CMP = {
    0x0: lambda a, b, na, nb, ia, ib: 0,                                    # FL
    0x1: lambda a, b, na, nb, ia, ib: 1 if a == b else 0,                   # EQ
    0x2: lambda a, b, na, nb, ia, ib: 1 if a < b else 0,                    # LT
    0x3: lambda a, b, na, nb, ia, ib: 1 if a <= b else 0,                   # LE
    0x4: lambda a, b, na, nb, ia, ib: 1,                                    # TR
    0x5: lambda a, b, na, nb, ia, ib: 1 if a != b else 0,                   # NE
    0x6: lambda a, b, na, nb, ia, ib: 1 if a >= b else 0,                   # GE
    0x7: lambda a, b, na, nb, ia, ib: 1 if a > b else 0,                    # GT
    0x8: lambda a, b, na, nb, ia, ib: 1 if a == 0 else 0,                   # EZ
    0x9: lambda a, b, na, nb, ia, ib: 1 if na else 0,                       # EN
    0xA: lambda a, b, na, nb, ia, ib: 1 if ia else 0,                       # EI
    0xB: lambda a, b, na, nb, ia, ib: 1 if (na or ia) else 0,               # ES
    0xC: lambda a, b, na, nb, ia, ib: 1 if a != 0 else 0,                   # NZ
    0xD: lambda a, b, na, nb, ia, ib: 0 if na else 1,                       # NN
    0xE: lambda a, b, na, nb, ia, ib: 0 if ia else 1,                       # NI
    0xF: lambda a, b, na, nb, ia, ib: 0 if (na or ia) else 1,               # NS
}


# opcodes that reach the VFPU dispatcher (0x12 bc2/mfv/mtv, vector ALU,
# loads/stores, prefixes, matrix ops). 0x1C is NOT here: it doubles as
# MIPS32 SPECIAL2 (madd/mul/clz...), which pspzero implements natively -
# Allegrex-only mfic/mtic/halt keep the unknown-opcode NOP path.
_VFPU_OPCODES = frozenset((
    0x12, 0x18, 0x19, 0x1B,
    0x32, 0x34, 0x35, 0x36, 0x37,
    0x3A, 0x3C, 0x3D, 0x3E,
))


class MIPS:
    """MIPS32 interpreter with REAL delay-slot semantics (like the PSP):
    the instruction after every branch/jump executes before the jump lands.
    $zero is hardwired to 0. Demos signal 'frame done' with syscall 60."""

    def __init__(self, mem):
        self.m = mem
        self.r = [0] * 32
        self.r[REG["gp"]] = 0x00008000
        self.r[REG["sp"]] = STACK_TOP
        self.hi = 0
        self.lo = 0
        self.fpr = [0] * 32     # FPU registers as raw 32-bit patterns
        self.fcsr = 0
        # VFPU (COP2): 128 vector registers as raw 32-bit patterns + control
        self.v = [0] * 128
        self.vfpu_ctrl = [0xE4, 0xE4, 0, 0] + [0] * 12  # s/t prefix passthru
        self._vrnd_state = 0x12345678
        self.pc = 0
        self.npc = 0
        self.running = True
        self.frame_done = False
        self._nullify = False
        self.exit_code = 0
        self.output = []
        self.trace = False
        self.steps = 0
        # retail resilience: unknown opcodes log once per class and run as
        # NOPs when an HLE layer is attached (demo mode still raises)
        self.bad_ops = {}      # (kind, op, fn) -> hit count
        self._bad_seen = set()
        # HLE import layer (set by the EBOOT loader; None for demos)
        self.hle = None
        # block cache (see run_frame): pc -> (closure, instruction count)
        self._blocks = {}
        # address range covered by compiled blocks; any store inside clears them
        self._crange = [1 << 32, 0]
        self._ram_len = len(mem.ram)
        self._vr_len = len(mem.vram)

    def start(self, entry):
        self.pc = entry
        self.npc = entry + 4

    def _unknown_op(self, word, pc, kind=""):
        """Retail resilience for unimplemented instructions: log once per
        opcode class, execute as a NOP, keep going. Without an HLE layer
        (demos / tests) unknown instructions still raise so bugs surface."""
        if self.hle is None:
            raise CpuError(
                "unknown instruction 0x%08X (%sop=%d) at 0x%08X"
                % (word, (kind + ", ") if kind else "", word >> 26, pc))
        op = word >> 26
        key = (kind, op, word & 63 if op in (0, 1, 16, 17, 18, 19, 28, 31) else 0)
        self.bad_ops[key] = self.bad_ops.get(key, 0) + 1
        if key not in self._bad_seen:
            self._bad_seen.add(key)
            self.hle.stdout.append(
                "[psp-zero] unimplemented instruction 0x%08X at 0x%08X - "
                "continuing as NOP" % (word, pc))
        return None

    def step(self):
        if not self.running:
            return
        pc = self.pc
        if pc & 3:
            raise CpuError("PC not aligned: 0x%08X" % pc)
        if self.hle is not None:
            fn = self.hle.stubs.get(pc)
            if fn is not None:
                newpc = self.hle.call(fn, pc)
                self.pc = (newpc if newpc is not None
                           else self.r[31] & 0xFFFFFFFF)
                self.npc = (self.pc + 4) & 0xFFFFFFFF
                self.steps += 2
                return
        word = self.m.r32(pc)
        if self.trace:
            sys.stdout.write("%08X  %08X  %s\n" % (pc, word, disasm_line(word, pc)))
        target = self._exec(word, pc)
        self.r[0] = 0
        self.steps += 1
        if target is None and self._nullify:
            self._nullify = False  # branch-likely fell through: skip its slot
            self.pc = (pc + 8) & 0xFFFFFFFF
            self.npc = (pc + 12) & 0xFFFFFFFF
            return
        self.pc = self.npc
        self.npc = (target if target is not None else self.npc + 4) & 0xFFFFFFFF

    def _sys(self, pc):
        R = self.r
        code = R[REG["v0"]]
        if code == 1:  # print int
            self.output.append(str(_s32(R[REG["a0"]])))
        elif code == 4:  # print NUL-terminated string
            a = R[REG["a0"]]
            chars = bytearray()
            while True:
                b = self.m.r8(a)
                if b == 0:
                    break
                chars.append(b)
                a += 1
                if len(chars) > 4096:
                    raise CpuError("runaway string in print syscall")
            self.output.append(chars.decode("utf-8", "replace"))
        elif code == 11:  # print char
            self.output.append(chr(R[REG["a0"]] & 0xFF))
        elif code == 10:  # exit
            self.running = False
            self.exit_code = _s32(R[REG["a0"]])
        elif code == 60:  # frame boundary (display vsync)
            self.frame_done = True
        else:
            raise CpuError("unknown syscall {} at 0x{:08X}".format(code, pc))
        return None

    def _exec(self, word, pc):
        R = self.r
        m = self.m
        op = word >> 26
        rs = (word >> 21) & 31
        rt = (word >> 16) & 31
        rd = (word >> 11) & 31
        sh = (word >> 6) & 31
        fn = word & 63
        imm = word & 0xFFFF
        simm = imm - 0x10000 if imm & 0x8000 else imm
        if op == 0:  # SPECIAL
            if fn == 0:
                R[rd] = (R[rt] << sh) & 0xFFFFFFFF
            elif fn == 2:
                if rs & 1:  # rotr (MIPS32r2)
                    k = sh & 31
                    R[rd] = ((R[rt] >> k) | (R[rt] << (32 - k))) & 0xFFFFFFFF if k else R[rt]
                else:
                    R[rd] = R[rt] >> sh
            elif fn == 3:
                R[rd] = (_s32(R[rt]) >> sh) & 0xFFFFFFFF
            elif fn == 4:
                R[rd] = (R[rt] << (R[rs] & 31)) & 0xFFFFFFFF
            elif fn == 6:
                if sh & 1:  # rotrv (MIPS32r2)
                    k = R[rs] & 31
                    R[rd] = ((R[rt] >> k) | (R[rt] << (32 - k))) & 0xFFFFFFFF if k else R[rt]
                else:
                    R[rd] = R[rt] >> (R[rs] & 31)
            elif fn == 7:
                R[rd] = (_s32(R[rt]) >> (R[rs] & 31)) & 0xFFFFFFFF
            elif fn == 8:
                return R[rs]
            elif fn == 9:
                R[rd if rd else 31] = (pc + 8) & 0xFFFFFFFF
                return R[rs]
            elif fn == 12:
                return self._sys(pc)
            elif fn == 13:
                raise CpuError("break at 0x%08X" % pc)
            elif fn == 15:  # sync: nothing to do for a single-hart emulator
                return None
            elif fn == 16:
                R[rd] = self.hi
            elif fn == 17:
                self.hi = R[rs]
            elif fn == 18:
                R[rd] = self.lo
            elif fn == 19:
                self.lo = R[rs]
            elif fn == 24:
                p = _s32(R[rs]) * _s32(R[rt])
                self.lo = p & 0xFFFFFFFF
                self.hi = (p >> 32) & 0xFFFFFFFF
            elif fn == 25:
                p = R[rs] * R[rt]
                self.lo = p & 0xFFFFFFFF
                self.hi = (p >> 32) & 0xFFFFFFFF
            elif fn == 26:
                a, b = _s32(R[rs]), _s32(R[rt])
                if b:
                    q = abs(a) // abs(b)
                    if (a < 0) != (b < 0):
                        q = -q
                    self.lo = q & 0xFFFFFFFF
                    self.hi = (a - q * b) & 0xFFFFFFFF
            elif fn == 27:
                if R[rt]:
                    self.lo = R[rs] // R[rt]
                    self.hi = R[rs] % R[rt]
            elif fn in (32, 33):
                R[rd] = (R[rs] + R[rt]) & 0xFFFFFFFF
            elif fn in (34, 35):
                R[rd] = (R[rs] - R[rt]) & 0xFFFFFFFF
            elif fn == 36:
                R[rd] = R[rs] & R[rt]
            elif fn == 37:
                R[rd] = R[rs] | R[rt]
            elif fn == 38:
                R[rd] = R[rs] ^ R[rt]
            elif fn == 39:
                R[rd] = (~(R[rs] | R[rt])) & 0xFFFFFFFF
            elif fn in (44, 45):  # dadd/daddu: Allegrex 64-bit add, 32-bit here
                if rd:
                    R[rd] = (R[rs] + R[rt]) & 0xFFFFFFFF
            elif fn in (46, 47):  # dsub/dsubu
                if rd:
                    R[rd] = (R[rs] - R[rt]) & 0xFFFFFFFF
            elif fn == 42:
                R[rd] = 1 if _s32(R[rs]) < _s32(R[rt]) else 0
            elif fn == 43:
                R[rd] = 1 if R[rs] < R[rt] else 0
            elif fn == 10:
                if R[rt] == 0:
                    R[rd] = R[rs]
            elif fn == 11:
                if R[rt] != 0:
                    R[rd] = R[rs]
            else:
                return self._unknown_op(word, pc, "SPECIAL")
            return None
        if op == 16:  # COP0: homebrew only touches it lightly - fake reads
            if rs == 0:   # mfc0: report a benign zero (Status=0 etc.)
                R[rt] = 0
                return None
            if rs == 4:   # mtc0: ignore
                return None
            return self._unknown_op(word, pc, "COP0")
        if op == 17:
            return self._fpu(word, pc)
        if op in _VFPU_OPCODES:  # VFPU (COP2)
            if op == 18 and rs == 8:  # bc2f/bc2t (+ likely)
                cc = (word >> 18) & 3
                tf = (word >> 16) & 1
                if (self.vfpu_ctrl[3] >> cc) & 1 == tf:
                    return (pc + 4 + (simm << 2)) & 0xFFFFFFFF
                if (word >> 17) & 1:  # likely not taken: nullify slot
                    self._nullify = True
                return None
            self._vfpu(word)
            return None
        if op in (47, 51):  # cache / pref: hints, nothing to do
            return None
        if op == 1:  # REGIMM branches (incl. branch-likely + link forms)
            v = _s32(R[rs])
            if rt in (0, 16, 2, 18):    # bltz / bltzal / bltzl / bltzall
                take = v < 0
            else:                       # bgez / bgezal / bgezl / bgezall
                take = v >= 0
            if rt >= 16:                # al forms link unconditionally
                R[31] = (pc + 8) & 0xFFFFFFFF
            if take:
                return (pc + 4 + (simm << 2)) & 0xFFFFFFFF
            if rt in (2, 3, 18, 19):    # likely not taken: nullify delay slot
                self._nullify = True
            return None
        if op == 2:  # j
            return (self.npc & 0xF0000000) | ((word & 0x03FFFFFF) << 2)
        if op == 3:  # jal
            R[31] = (pc + 8) & 0xFFFFFFFF
            return (self.npc & 0xF0000000) | ((word & 0x03FFFFFF) << 2)
        if op == 4:
            if R[rs] == R[rt]:
                return (pc + 4 + (simm << 2)) & 0xFFFFFFFF
            return None
        if op == 5:
            if R[rs] != R[rt]:
                return (pc + 4 + (simm << 2)) & 0xFFFFFFFF
            return None
        if op in (20, 21, 22, 23):  # beql / bnel / blezl / bgtzl
            take = ((R[rs] == R[rt]) if op == 20 else
                    (R[rs] != R[rt]) if op == 21 else
                    (_s32(R[rs]) <= 0) if op == 22 else
                    (_s32(R[rs]) > 0))
            if take:
                return (pc + 4 + (simm << 2)) & 0xFFFFFFFF
            self._nullify = True  # likely not taken: skip the delay slot
            return None
        if op == 6:
            if _s32(R[rs]) <= 0:
                return (pc + 4 + (simm << 2)) & 0xFFFFFFFF
            return None
        if op == 7:
            if _s32(R[rs]) > 0:
                return (pc + 4 + (simm << 2)) & 0xFFFFFFFF
            return None
        if op == 8:  # addi (no overflow trap - treated like addiu)
            R[rt] = (R[rs] + simm) & 0xFFFFFFFF
            return None
        if op == 9:
            R[rt] = (R[rs] + simm) & 0xFFFFFFFF
            return None
        if op == 10:
            R[rt] = 1 if _s32(R[rs]) < simm else 0
            return None
        if op == 11:
            R[rt] = 1 if R[rs] < (simm & 0xFFFFFFFF) else 0
            return None
        if op == 12:
            R[rt] = R[rs] & imm
            return None
        if op == 13:
            R[rt] = R[rs] | imm
            return None
        if op == 14:
            R[rt] = R[rs] ^ imm
            return None
        if op == 15:
            R[rt] = (imm << 16) & 0xFFFFFFFF
            return None
        if op == 28:  # SPECIAL2 (Allegrex has these)
            if fn == 2:
                R[rd] = (_s32(R[rs]) * _s32(R[rt])) & 0xFFFFFFFF
                return None
            if fn in (0, 1, 4, 5):  # madd/maddu/msub/msubu: 64-bit HI:LO accumulator
                p = (_s32(R[rs]) * _s32(R[rt])) if fn in (0, 4) else (R[rs] * R[rt])
                acc = (self.hi << 32) | self.lo
                acc = acc + p if fn in (0, 1) else acc - p
                self.lo = acc & 0xFFFFFFFF
                self.hi = (acc >> 32) & 0xFFFFFFFF
                return None
            if fn == 32 or fn == 36:  # clz / dclz (Allegrex 64-bit forms)
                if rd:
                    R[rd] = 32 - R[rs].bit_length()
                return None
            if fn == 33 or fn == 37:  # clo / dclo
                if rd:
                    R[rd] = 32 - ((~R[rs]) & 0xFFFFFFFF).bit_length()
                return None
            if fn == 36:  # mfic: read interrupt-enable state (none here)
                R[rt] = 0
                return None
            if fn == 38:  # mtic: set interrupt-enable state (no-op here)
                return None
            return self._unknown_op(word, pc, "SPECIAL2")
        if op == 31:  # SPECIAL3 (Allegrex MIPS32r2): seb/seh/wsbh + ext/ins
            if fn == 32:
                if sh == 16:  # seb: sign-extend lowest byte
                    v = R[rt] & 0xFF
                    R[rd] = (v | 0xFFFFFF00) if v & 0x80 else v
                    return None
                if sh == 24:  # seh: sign-extend lowest halfword
                    v = R[rt] & 0xFFFF
                    R[rd] = (v | 0xFFFF0000) if v & 0x8000 else v
                    return None
                if sh == 2:  # wsbh: swap bytes within each halfword
                    v = R[rt]
                    R[rd] = ((((v & 0x00FF00FF) << 8) | ((v >> 8) & 0x00FF00FF))) & 0xFFFFFFFF
                    return None
            if fn == 0:   # ext rt, rs, pos(sa), size(msbd=rd, so size=rd+1)
                R[rt] = (R[rs] >> sh) & ((1 << (rd + 1)) - 1)
                return None
            if fn == 4:   # ins rt, rs, pos(sa), size(rd-sa+1)
                size = rd - sh + 1
                if size > 0:
                    mask = ((1 << size) - 1) << sh
                    R[rt] = (R[rt] & ~mask & 0xFFFFFFFF) | ((R[rs] << sh) & mask)
                return None
            return self._unknown_op(word, pc, "SPECIAL3")
        addr = (R[rs] + simm) & 0xFFFFFFFF
        if op in (48, 50):  # ll / sc (ll = lw; sc = store + report success)
            if op == 48:
                R[rt] = m.r32(addr)
            else:
                m.w32(addr, R[rt])
                R[rt] = 1
            return None
        if op == 32:  # lb
            v = m.r8(addr)
            R[rt] = (v | 0xFFFFFF00) & 0xFFFFFFFF if v & 0x80 else v
        elif op == 33:  # lh
            v = m.r16(addr)
            R[rt] = (v | 0xFFFF0000) & 0xFFFFFFFF if v & 0x8000 else v
        elif op == 34:  # lwl
            base = addr & ~3
            k = addr & 3
            b = m.r32(base).to_bytes(4, "little")
            part = b[0 : k + 1]
            n = len(part)
            val = (int.from_bytes(part, "little") << (8 * (4 - n))) & 0xFFFFFFFF
            keep = (1 << (8 * (4 - n))) - 1
            R[rt] = (R[rt] & keep) | val
        elif op == 35:
            R[rt] = m.r32(addr)
        elif op == 36:
            R[rt] = m.r8(addr)
        elif op == 37:
            R[rt] = m.r16(addr)
        elif op == 38:  # lwr
            base = addr & ~3
            k = addr & 3
            b = m.r32(base).to_bytes(4, "little")
            part = b[k:4]
            n = len(part)
            val = int.from_bytes(part, "little")
            keep = (0xFFFFFFFF ^ ((1 << (8 * n)) - 1)) & 0xFFFFFFFF
            R[rt] = (R[rt] & keep) | val
        elif op == 40:
            m.w8(addr, R[rt])
        elif op == 41:
            m.w16(addr, R[rt])
        elif op == 42:  # swl
            base = addr & ~3
            k = addr & 3
            n = k + 1
            cur = bytearray(m.r32(base).to_bytes(4, "little"))
            vb = R[rt].to_bytes(4, "little")
            cur[0:n] = vb[4 - n : 4]
            m.w32(base, int.from_bytes(bytes(cur), "little"))
        elif op == 43:
            m.w32(addr, R[rt])
        elif op == 46:  # swr
            base = addr & ~3
            k = addr & 3
            n = 4 - k
            cur = bytearray(m.r32(base).to_bytes(4, "little"))
            vb = R[rt].to_bytes(4, "little")
            cur[k:4] = vb[0:n]
            m.w32(base, int.from_bytes(bytes(cur), "little"))
        else:
            return self._unknown_op(word, pc)
        return None


    # ------------------------------------------------ fast block cache -----
    # The scalar step() above is the exact reference core (used for --trace and
    # the regression suite). The window runs the same instruction set through a
    # BLOCK CACHE: the first time execution reaches a straight-line run ending
    # in a branch, that run is compiled into a single Python closure and cached
    # by PC - every later pass through it costs one call instead of one call
    # per instruction. Backward branches compile into an internal loop. Any
    # store that lands inside compiled code clears the whole cache, so
    # self-modifying code stays correct. Same idea as a dynarec, one rung down.
    #
    # Known limits (documented, deliberate): a block that overwrites its own
    # instructions mid-run finishes its run on the old code (real dynarecs do
    # the same), and a branch in a delay slot - architecturally unpredictable
    # on real MIPS - may resolve differently than the scalar core.

    def _cls(self, word):
        """Classify an instruction: straight-line / branch / syscall / bad."""
        op = word >> 26
        if op == 0:
            fn = word & 63
            if fn in (8, 9):
                return "branch"
            if fn == 12:
                return "sys"
            if fn == 13:
                return "bad"
            if fn in (0, 2, 3, 4, 6, 7, 10, 11, 15, 16, 17, 18, 19, 24, 25, 26, 27,
                      32, 33, 34, 35, 36, 37, 38, 39, 42, 43, 44, 45, 46, 47):
                return "line"
            return "bad"
        if op == 1 or op in (2, 3, 4, 5, 6, 7, 20, 21, 22, 23):
            return "branch"  # incl. branch-likely (beql/bnel/blezl/bgtzl)
        if op in (8, 9, 10, 11, 12, 13, 14, 15):
            return "line"
        if op == 16:  # COP0 mfc0/mtc0 only
            return "line" if ((word >> 21) & 31) in (0, 4) else "bad"
        if op in (17, 47, 51):  # COP1 FPU / cache / pref
            return "line"
        if op == 18:  # COP2: bc2 branches (rs==8) vs VFPU ops
            return "branch" if ((word >> 21) & 31) == 8 else "vfpu"
        if op in _VFPU_OPCODES:
            return "vfpu"
        if op in (48, 50):  # ll / sc
            return "line"
        if op == 28:
            return "line" if (word & 63) in (0, 1, 2, 4, 5, 32, 33, 36, 37, 38) else "bad"
        if op == 31:  # SPECIAL3: seb/seh/wsbh + ext/ins
            fn = word & 63
            sa = (word >> 6) & 31
            if fn == 32:
                return "line" if sa in (2, 16, 24) else "bad"
            return "line" if fn in (0, 4) else "bad"
        if op in (32, 33, 34, 35, 36, 37, 38, 40, 41, 42, 43, 46):
            return "line"
        return "bad"

    def _emit_line(self, word, pc, out):
        """Emit Python statements for one non-branch instruction. Writes to
        $zero are dropped at compile time (the hardware discards them too)."""
        op = word >> 26
        rs = (word >> 21) & 31
        rt = (word >> 16) & 31
        rd = (word >> 11) & 31
        sh = (word >> 6) & 31
        fn = word & 63
        imm = word & 0xFFFF
        simm = imm - 0x10000 if imm & 0x8000 else imm
        RL, VRB = self._ram_len, 0x04000000
        VRL = self._vr_len
        if op == 0:  # SPECIAL
            if fn == 0:
                if rd:
                    out.append("R[%d] = (R[%d] << %d) & 0xFFFFFFFF" % (rd, rt, sh))
            elif fn == 2:
                if rd:
                    if rs & 1:  # rotr
                        out.append("_k = %d" % sh)
                        out.append("R[%d] = ((R[%d] >> _k) | (R[%d] << (32 - _k))) & 0xFFFFFFFF if _k else R[%d]" % (rd, rt, rt, rt))
                    else:
                        out.append("R[%d] = R[%d] >> %d" % (rd, rt, sh))
            elif fn == 3:
                if rd:
                    out.append("R[%d] = (s32(R[%d]) >> %d) & 0xFFFFFFFF" % (rd, rt, sh))
            elif fn == 4:
                if rd:
                    out.append("R[%d] = (R[%d] << (R[%d] & 31)) & 0xFFFFFFFF" % (rd, rt, rs))
            elif fn == 6:
                if rd:
                    if sh & 1:  # rotrv
                        out.append("_k = R[%d] & 31" % rs)
                        out.append("R[%d] = ((R[%d] >> _k) | (R[%d] << (32 - _k))) & 0xFFFFFFFF if _k else R[%d]" % (rd, rt, rt, rt))
                    else:
                        out.append("R[%d] = R[%d] >> (R[%d] & 31)" % (rd, rt, rs))
            elif fn == 7:
                if rd:
                    out.append("R[%d] = (s32(R[%d]) >> (R[%d] & 31)) & 0xFFFFFFFF" % (rd, rt, rs))
            elif fn == 16:
                if rd:
                    out.append("R[%d] = cpu.hi" % rd)
            elif fn == 17:
                out.append("cpu.hi = R[%d]" % rs)
            elif fn == 18:
                if rd:
                    out.append("R[%d] = cpu.lo" % rd)
            elif fn == 19:
                out.append("cpu.lo = R[%d]" % rs)
            elif fn == 24:
                out.append("_p = s32(R[%d]) * s32(R[%d])" % (rs, rt))
                out.append("cpu.lo = _p & 0xFFFFFFFF")
                out.append("cpu.hi = (_p >> 32) & 0xFFFFFFFF")
            elif fn == 25:
                out.append("_p = R[%d] * R[%d]" % (rs, rt))
                out.append("cpu.lo = _p & 0xFFFFFFFF")
                out.append("cpu.hi = (_p >> 32) & 0xFFFFFFFF")
            elif fn == 26:
                out.append("_a = s32(R[%d])" % rs)
                out.append("_b = s32(R[%d])" % rt)
                out.append("if _b:")
                out.append("    _q = abs(_a) // abs(_b)")
                out.append("    if (_a < 0) != (_b < 0): _q = -_q")
                out.append("    cpu.lo = _q & 0xFFFFFFFF")
                out.append("    cpu.hi = (_a - _q * _b) & 0xFFFFFFFF")
            elif fn == 27:
                out.append("if R[%d]:" % rt)
                out.append("    cpu.lo = R[%d] // R[%d]" % (rs, rt))
                out.append("    cpu.hi = R[%d] %% R[%d]" % (rs, rt))
            elif fn in (32, 33):
                if rd:
                    out.append("R[%d] = (R[%d] + R[%d]) & 0xFFFFFFFF" % (rd, rs, rt))
            elif fn in (34, 35):
                if rd:
                    out.append("R[%d] = (R[%d] - R[%d]) & 0xFFFFFFFF" % (rd, rs, rt))
            elif fn == 36:
                if rd:
                    out.append("R[%d] = R[%d] & R[%d]" % (rd, rs, rt))
            elif fn == 37:
                if rd:
                    out.append("R[%d] = R[%d] | R[%d]" % (rd, rs, rt))
            elif fn == 38:
                if rd:
                    out.append("R[%d] = R[%d] ^ R[%d]" % (rd, rs, rt))
            elif fn == 39:
                if rd:
                    out.append("R[%d] = (~(R[%d] | R[%d])) & 0xFFFFFFFF" % (rd, rs, rt))
            elif fn in (44, 45):  # dadd/daddu (32-bit semantics)
                if rd:
                    out.append("R[%d] = (R[%d] + R[%d]) & 0xFFFFFFFF" % (rd, rs, rt))
            elif fn in (46, 47):  # dsub/dsubu
                if rd:
                    out.append("R[%d] = (R[%d] - R[%d]) & 0xFFFFFFFF" % (rd, rs, rt))
            elif fn == 42:
                if rd:
                    out.append("R[%d] = 1 if s32(R[%d]) < s32(R[%d]) else 0" % (rd, rs, rt))
            elif fn == 43:
                if rd:
                    out.append("R[%d] = 1 if R[%d] < R[%d] else 0" % (rd, rs, rt))
            elif fn == 10:
                if rd:
                    out.append("if R[%d] == 0: R[%d] = R[%d]" % (rt, rd, rs))
            elif fn == 11:
                if rd:
                    out.append("if R[%d] != 0: R[%d] = R[%d]" % (rt, rd, rs))
            return
        if op in (8, 9):  # addi/addiu (no overflow trap, like the scalar core)
            if rt:
                out.append("R[%d] = (R[%d] + %d) & 0xFFFFFFFF" % (rt, rs, simm))
            return
        if op == 10:
            if rt:
                out.append("R[%d] = 1 if s32(R[%d]) < %d else 0" % (rt, rs, simm))
            return
        if op == 11:
            if rt:
                out.append("R[%d] = 1 if R[%d] < %d else 0" % (rt, rs, simm & 0xFFFFFFFF))
            return
        if op == 12:
            if rt:
                out.append("R[%d] = R[%d] & %d" % (rt, rs, imm))
            return
        if op == 13:
            if rt:
                out.append("R[%d] = R[%d] | %d" % (rt, rs, imm))
            return
        if op == 14:
            if rt:
                out.append("R[%d] = R[%d] ^ %d" % (rt, rs, imm))
            return
        if op == 15:
            if rt:
                out.append("R[%d] = %d" % (rt, (imm << 16) & 0xFFFFFFFF))
            return
        if op == 28:  # SPECIAL2: mul / madd family / clz / clo (Allegrex)
            if fn == 2:
                if rd:
                    out.append("R[%d] = (s32(R[%d]) * s32(R[%d])) & 0xFFFFFFFF" % (rd, rs, rt))
                return
            if fn in (0, 1, 4, 5):  # madd/maddu/msub/msubu
                if fn in (0, 4):
                    out.append("_p = s32(R[%d]) * s32(R[%d])" % (rs, rt))
                else:
                    out.append("_p = R[%d] * R[%d]" % (rs, rt))
                out.append("_c = (cpu.hi << 32) | cpu.lo")
                out.append("_c = _c + _p" if fn in (0, 1) else "_c = _c - _p")
                out.append("cpu.lo = _c & 0xFFFFFFFF")
                out.append("cpu.hi = (_c >> 32) & 0xFFFFFFFF")
                return
            if fn in (32, 36):  # clz / dclz
                if rd:
                    out.append("R[%d] = 32 - R[%d].bit_length()" % (rd, rs))
                return
            if fn in (33, 37):  # clo / dclo
                if rd:
                    out.append("R[%d] = 32 - ((~R[%d]) & 0xFFFFFFFF).bit_length()" % (rd, rs))
                return
            if fn == 36:  # mfic
                if rt:
                    out.append("R[%d] = 0" % rt)
                return
            if fn == 38:  # mtic
                return
            return
        if op == 31:  # SPECIAL3 (Allegrex MIPS32r2): seb/seh/wsbh + ext/ins
            if fn == 32 and sh == 16:  # seb
                if rd:
                    out.append("_v = R[%d] & 0xFF" % rt)
                    out.append("R[%d] = (_v | 0xFFFFFF00) if _v & 0x80 else _v" % rd)
            elif fn == 32 and sh == 24:  # seh
                if rd:
                    out.append("_v = R[%d] & 0xFFFF" % rt)
                    out.append("R[%d] = (_v | 0xFFFF0000) if _v & 0x8000 else _v" % rd)
            elif fn == 32 and sh == 2:  # wsbh
                if rd:
                    out.append("_v = R[%d]" % rt)
                    out.append("R[%d] = (((_v & 0x00FF00FF) << 8) | ((_v >> 8) & 0x00FF00FF)) & 0xFFFFFFFF" % rd)
            elif fn == 0 and rt:  # ext rt, rs, pos(sa), size(msbd=rd, so rd+1)
                out.append("R[%d] = (R[%d] >> %d) & %d" % (rt, rs, sh, (1 << (rd + 1)) - 1))
            elif fn == 4:  # ins rt, rs, pos(sa), size(rd-sa+1)
                _sz = rd - sh + 1
                if _sz > 0:
                    out.append("_m = %d" % (((1 << _sz) - 1) << sh))
                    out.append("R[%d] = (R[%d] & ~_m & 0xFFFFFFFF) | ((R[%d] << %d) & _m)" % (rt, rt, rs, sh))
            return
        if op == 16:  # COP0: mfc0 reports 0, mtc0 ignored
            if ((word >> 21) & 31) == 0 and rt:
                out.append("R[%d] = 0" % rt)
            return
        if op in _VFPU_OPCODES:  # VFPU (COP2): one interpreter call per op
            out.append("cpu._vfpu(0x%X)" % word)
            return
        if op in (17, 47, 51):  # COP1 (FPU) via one helper / cache / pref
            if op == 17:
                out.append("cpu._fpu(%d, %d)" % (word, pc))
            return
        # --- memory ops: inline RAM/VRAM fast path, helper fallback otherwise
        addr = "R[%d]" % rs if simm == 0 else "(R[%d] + %d) & 0xFFFFFFFF" % (rs, simm)
        if op in (48, 50):  # ll / sc: ll = lw; sc = store + always succeeds
            if op == 48:
                if rt:
                    out.append("_a = " + addr)
                    out.append("R[%d] = fbl(48, _a, %d)" % (rt, pc))
            else:
                out.append("_a = " + addr)
                out.append("fbs(43, _a, R[%d], %d)" % (rt, pc))
                if rt:
                    out.append("R[%d] = 1" % rt)
            return
        VRB = 0x04000000
        if op == 35:  # lw - VRAM (incl. 0x44/0xA4 mirrors) first, then RAM
            if rt:
                out.append("_a = " + addr)
                out.append("if _a & 0x04000000:")
                out.append("    _o = _a & 0x01FFFFFF")
                out.append("    if _o <= %d and not _a & 3:" % (VRL - 4))
                out.append("        R[%d] = int.from_bytes(vram[_o:_o + 4], 'little')" % rt)
                out.append("    else:")
                out.append("        R[%d] = fbl(35, _a, %d)" % (rt, pc))
                out.append("elif _a < %d and not _a & 3:" % (RL - 3))
                out.append("    R[%d] = int.from_bytes(ram[_a:_a + 4], 'little')" % rt)
                out.append("else:")
                out.append("    R[%d] = fbl(35, _a, %d)" % (rt, pc))
            return
        if op in (33, 37):  # lh / lhu
            if rt:
                out.append("_a = " + addr)
                out.append("if _a & 0x04000000:")
                out.append("    _o = _a & 0x01FFFFFF")
                out.append("    if _o <= %d and not _a & 1:" % (VRL - 2))
                out.append("        _v = int.from_bytes(vram[_o:_o + 2], 'little')")
                out.append("    else:")
                out.append("        _v = fbl(%d, _a, %d)" % (op, pc))
                out.append("elif _a < %d and not _a & 1:" % (RL - 1))
                out.append("    _v = int.from_bytes(ram[_a:_a + 2], 'little')")
                out.append("else:")
                out.append("    _v = fbl(%d, _a, %d)" % (op, pc))
                if op == 33:
                    out.append("R[%d] = _v | 0xFFFF0000 if _v & 0x8000 else _v" % rt)
                else:
                    out.append("R[%d] = _v" % rt)
            return
        if op in (32, 36):  # lb / lbu
            if rt:
                out.append("_a = " + addr)
                out.append("if _a & 0x04000000:")
                out.append("    _o = _a & 0x01FFFFFF")
                out.append("    if _o < %d:" % VRL)
                out.append("        _v = vram[_o]")
                out.append("    else:")
                out.append("        _v = fbl(%d, _a, %d)" % (op, pc))
                out.append("elif _a < %d:" % RL)
                out.append("    _v = ram[_a]")
                out.append("else:")
                out.append("    _v = fbl(%d, _a, %d)" % (op, pc))
                if op == 32:
                    out.append("R[%d] = _v | 0xFFFFFF00 if _v & 0x80 else _v" % rt)
                else:
                    out.append("R[%d] = _v" % rt)
            return
        if op == 43:  # sw - VRAM (incl. mirrors) checked first: the display
            # surface is where most frame-time stores go
            out.append("_a = " + addr)
            out.append("_v = %s" % ("_Z4" if rt == 0 else "R[%d].to_bytes(4, 'little')" % rt))
            out.append("if _a & 0x04000000:")
            out.append("    _o = _a & 0x01FFFFFF")
            out.append("    if _o <= %d and not _a & 3:" % (VRL - 4))
            out.append("        vram[_o:_o + 4] = _v")
            out.append("    else:")
            out.append("        fbs(43, _a, R[%d], %d)" % (rt, pc))
            out.append("elif _a < %d and not _a & 3:" % (RL - 3))
            out.append("    ram[_a:_a + 4] = _v")
            out.append("    if cell[0] <= _a < cell[1]: blocks.clear()")
            out.append("else:")
            out.append("    fbs(43, _a, R[%d], %d)" % (rt, pc))
            return
        if op == 41:  # sh (hardware keeps the low 16 bits of the register,
            # so mask before converting - GCC freely uses li -1 for 0xFFFF)
            out.append("_a = " + addr)
            out.append("_v = %s" % ("_Z2" if rt == 0 else "(R[%d] & 0xFFFF).to_bytes(2, 'little')" % rt))
            out.append("if _a & 0x04000000:")
            out.append("    _o = _a & 0x01FFFFFF")
            out.append("    if _o <= %d and not _a & 1:" % (VRL - 2))
            out.append("        vram[_o:_o + 2] = _v")
            out.append("    else:")
            out.append("        fbs(41, _a, R[%d], %d)" % (rt, pc))
            out.append("elif _a < %d and not _a & 1:" % (RL - 1))
            out.append("    ram[_a:_a + 2] = _v")
            out.append("    if cell[0] <= _a < cell[1]: blocks.clear()")
            out.append("else:")
            out.append("    fbs(41, _a, R[%d], %d)" % (rt, pc))
            return
        if op == 40:  # sb
            out.append("_a = " + addr)
            out.append("_v = %s" % ("0" if rt == 0 else "R[%d] & 0xFF" % rt))
            out.append("if _a & 0x04000000:")
            out.append("    _o = _a & 0x01FFFFFF")
            out.append("    if _o < %d:" % VRL)
            out.append("        vram[_o] = _v")
            out.append("    else:")
            out.append("        fbs(40, _a, R[%d], %d)" % (rt, pc))
            out.append("elif _a < %d:" % RL)
            out.append("    ram[_a] = _v")
            out.append("    if cell[0] <= _a < cell[1]: blocks.clear()")
            out.append("else:")
            out.append("    fbs(40, _a, R[%d], %d)" % (rt, pc))
            return
        if op in (34, 38, 42, 46):  # lwl/lwr/swl/swr - rare, via helper
            out.append("_a = " + addr)
            if op in (34, 38):
                if rt:
                    out.append("R[%d] = fbx(%d, _a, R[%d], %d)" % (rt, word, rt, pc))
            else:
                out.append("fbx(%d, _a, R[%d], %d)" % (word, rt, pc))
            return

    # --------------------------------------- FPU (COP1, single precision) --
    # The Allegrex FPU the way homebrew actually uses it: single-precision
    # arithmetic, int/float conversions and ordered compares. Registers are
    # stored as raw 32-bit patterns so mfc1/mtc1 bit-moves are exact.
    _FPU_CC = {  # cond code (funct & 15) -> lambda(a, b)
        0: lambda a, b: False, 2: lambda a, b: a == b, 3: lambda a, b: a == b,
        4: lambda a, b: a < b, 5: lambda a, b: a < b, 6: lambda a, b: a <= b,
        7: lambda a, b: False, 8: lambda a, b: False, 9: lambda a, b: False,
        10: lambda a, b: a == b, 11: lambda a, b: a == b, 12: lambda a, b: a < b,
        13: lambda a, b: a < b, 14: lambda a, b: a <= b, 15: lambda a, b: a <= b,
    }

    def _fg(self, i):
        import struct as _s
        return _s.unpack("<f", _s.pack("<I", self.fpr[i] & 0xFFFFFFFF))[0]

    def _fs_(self, i, v):
        import struct as _s
        try:
            self.fpr[i] = _s.unpack("<I", _s.pack("<f", v))[0]
        except (OverflowError, ValueError):
            self.fpr[i] = 0x7F800000 | (0x80000000 if v < 0 else 0)  # inf

    def _fpu(self, word, pc):
        R = self.r
        op = word >> 26
        rs = (word >> 21) & 31
        rt = (word >> 16) & 31
        fs = (word >> 11) & 31
        fd = (word >> 6) & 31
        fn = word & 63
        if op == 53:  # ldc1: 64-bit load into an fpr pair
            import struct as _s
            addr = (R[(word >> 21) & 31] + (word & 0xFFFF)
                    - (0x10000 if word & 0x8000 else 0)) & 0xFFFFFFFF
            self.fpr[fs] = self.m.r32(addr)
            self.fpr[fs | 1] = self.m.r32(addr + 4)
            return None
        if op == 61:  # sdc1
            import struct as _s
            addr = (R[(word >> 21) & 31] + (word & 0xFFFF)
                    - (0x10000 if word & 0x8000 else 0)) & 0xFFFFFFFF
            self.m.w32(addr, self.fpr[fs])
            self.m.w32(addr + 4, self.fpr[fs | 1])
            return None
        if rs == 0:  # mfc1
            R[rt] = self.fpr[fs] & 0xFFFFFFFF
            return None
        if rs == 4:  # mtc1
            self.fpr[fs] = R[rt] & 0xFFFFFFFF
            return None
        if rs == 2:  # cfc1
            R[rt] = self.fcsr if rt == 31 else 0
            return None
        if rs == 6:  # ctc1
            if rt == 31:
                self.fcsr = R[rt]
            return None
        if rs == 8:  # bc1f/bc1t (+ likely forms)
            cc = (word >> 18) & 7
            bit = (word >> 16) & 1
            cond = (self.fcsr >> (23 + cc)) & 1
            take = 1 if cond == bit else 0
            simm = word & 0xFFFF
            if simm & 0x8000:
                simm -= 0x10000
            if take:
                return (pc + 4 + (simm << 2)) & 0xFFFFFFFF
            if rt >= 2:  # bc1fl/bc1tl not taken: nullify the delay slot
                self._nullify = True
            return None
        if rs == 20:  # W fmt: cvt.s.w
            if fn == 32:
                v = _s32(self.fpr[fs])
                self._fs_(fd, float(v))
            return None
        if rs == 16:  # S fmt
            a = self._fg(fs)
            if fn in (48, 49, 50, 51, 52, 53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63):
                b = self._fg(ft)
                import math as _m
                if _m.isnan(a) or _m.isnan(b):
                    res = fn & 15 in (1, 3, 5, 7, 9, 11, 13, 15)  # unordered
                else:
                    cc = self._FPU_CC.get(fn & 15)
                    res = cc(a, b) if cc else False
                if res:
                    self.fcsr |= 1 << 23
                else:
                    self.fcsr &= ~(1 << 23) & 0xFFFFFFFF
                return None
            b = self._fg(ft)
            if fn == 0:   # add.s
                self._fs_(fd, a + b)
            elif fn == 1:  # sub.s
                self._fs_(fd, a - b)
            elif fn == 2:  # mul.s
                self._fs_(fd, a * b)
            elif fn == 3:  # div.s
                try:
                    self._fs_(fd, a / b)
                except ZeroDivisionError:
                    self._fs_(fd, float("inf") if a > 0 else
                              float("-inf") if a < 0 else float("nan"))
            elif fn == 5:  # abs.s
                self._fs_(fd, abs(a))
            elif fn == 6:  # mov.s
                self.fpr[fd] = self.fpr[fs]
            elif fn == 7:  # neg.s
                self._fs_(fd, -a)
            elif fn in (12, 13, 14, 15, 8, 9, 10, 11):  # trunc.w.s & friends
                if a != a or a in (float("inf"), float("-inf")):
                    self.fpr[fd] = 0x7FFFFFFF
                else:
                    self.fpr[fd] = int(a) & 0xFFFFFFFF  # trunc toward zero
            else:
                return self._unknown_op(word, pc, "COP1/FPU")
            return None
        return self._unknown_op(word, pc, "COP1")

    # fallbacks used by compiled blocks for the cold paths -------------------
    def _fb_load(self, op, addr, pc):
        m = self.m
        if op == 35 or op == 48:  # lw / ll
            return m.r32(addr)
        if op in (33, 37):
            v = m.r16(addr)
            return (v | 0xFFFF0000) if (op == 33 and v & 0x8000) else v
        if op == 32:
            v = m.r8(addr)
            return (v | 0xFFFFFF00) if v & 0x80 else v
        if op == 36:
            return m.r8(addr)
        self._unknown_op(0x08000000 | (op << 26), pc, "load")
        return 0

    def _fb_store(self, op, addr, val, pc):
        if op == 43:
            self.m.w32(addr, val)
        elif op == 41:
            self.m.w16(addr, val)
        elif op == 40:
            self.m.w8(addr, val)
        else:
            self._unknown_op(0x08000000 | (op << 26), pc, "store")
        return None

    def _fb_exotic(self, word, addr, val, pc):
        m = self.m
        op = word >> 26
        base = addr & ~3
        k = addr & 3
        if op == 34:  # lwl
            b = m.r32(base).to_bytes(4, "little")
            part = b[0 : k + 1]
            n = len(part)
            v = (int.from_bytes(part, "little") << (8 * (4 - n))) & 0xFFFFFFFF
            keep = (1 << (8 * (4 - n))) - 1
            return (val & keep) | v
        if op == 38:  # lwr
            b = m.r32(base).to_bytes(4, "little")
            part = b[k:4]
            n = len(part)
            v = int.from_bytes(part, "little")
            keep = (0xFFFFFFFF ^ ((1 << (8 * n)) - 1)) & 0xFFFFFFFF
            return (val & keep) | v
        if op in (42, 46):  # swl / swr
            if op == 42:
                n = k + 1
                cur = bytearray(m.r32(base).to_bytes(4, "little"))
                vb = val.to_bytes(4, "little")
                cur[0:n] = vb[4 - n : 4]
            else:
                n = 4 - k
                cur = bytearray(m.r32(base).to_bytes(4, "little"))
                vb = val.to_bytes(4, "little")
                cur[k:4] = vb[0:n]
            m.w32(base, int.from_bytes(bytes(cur), "little"))
            cr = self._crange
            if cr[0] <= base < cr[1]:
                self._blocks.clear()
            return 0
        self._unknown_op(word, pc, "exotic")
        return 0

    def _fb_exec(self, word, pc):
        """Scalar fallback for degenerate delay slots (branch-in-branch)."""
        return self._exec(word, pc)

    def _memset_idiom(self, insns, pro_n, branch, dword, tgt):
        """Detect the classic display-clear loop: sw value,0(base); addiu
        base,base,+4; addiu cnt,cnt,-1; bne cnt,0 -> body start; nop delay
        slot. Returns (base, cnt, value_reg, loop_len) or None. When it
        matches, the whole loop compiles to ONE C-speed slice fill instead
        of N Python iterations - the clear is ~93% of every demo frame."""
        body = insns[pro_n:]
        if len(body) != 3:
            return None
        bpc, bword = branch
        if bword >> 26 != 5:      # must be bne
            return None
        if dword != 0:            # delay slot must be a nop
            return None
        w0, w1, w2 = body
        if w0 >> 26 != 43:        # sw
            return None
        if w1 >> 26 != 9 or w2 >> 26 != 9:  # addiu
            return None
        base = (w0 >> 21) & 31
        if ((w1 >> 21) & 31) != base or ((w1 >> 16) & 31) != base:
            return None
        s1 = (w1 & 0xFFFF) - 0x10000 if w1 & 0x8000 else w1 & 0xFFFF
        if s1 != 4:
            return None
        cnt = (w2 >> 21) & 31
        if ((w2 >> 16) & 31) != cnt:
            return None
        s2 = (w2 & 0xFFFF) - 0x10000 if w2 & 0x8000 else w2 & 0xFFFF
        if s2 != -1:
            return None
        if ((bword >> 21) & 31) != cnt or ((bword >> 16) & 31) != 0:
            return None           # branch must test the same counter
        return base, cnt, (w0 >> 16) & 31, 5

    def _compile_block(self, start_pc):
        """Compile the straight-line run starting at start_pc (ends at the
        first branch/jump/syscall, or after 128 instructions) into one
        closure returning (next_pc, steps_used). Cached in self._blocks."""
        m = self.m
        M = 0xFFFFFFFF
        lines = []
        marks = []   # lines-index where each body instruction begins
        insns = []   # word of each line (non-branch) instruction, in order
        pc = start_pc
        count = 0
        branch = None   # (bpc, word)
        sys_end = False
        end_pc = start_pc
        while True:
            if count >= 128:
                end_pc = pc
                break
            word = m.r32(pc)
            cls = self._cls(word)
            if cls == "bad":
                self._unknown_op(word, pc)   # raises unless EBOOT-resilient
                marks.append(len(lines))
                insns.append(word)
                lines.append("pass")   # retail resilience: execute as NOP
                count += 1
                pc += 4
                end_pc = pc
                continue
            if cls == "sys":
                lines.append("cpu._sys(%d)" % pc)
                count += 1
                end_pc = pc + 4
                sys_end = True
                break
            if cls == "branch":
                branch = (pc, word)
                break
            marks.append(len(lines))
            insns.append(word)
            self._emit_line(word, pc, lines)
            count += 1
            pc += 4
            end_pc = pc

        fused = False
        if branch is not None and not sys_end:
            bpc, word = branch
            op = word >> 26
            rs = (word >> 21) & 31
            rt = (word >> 16) & 31
            fn = word & 63
            imm = word & 0xFFFF
            simm = imm - 0x10000 if imm & 0x8000 else imm
            taken = (bpc + 4 + (simm << 2)) & M
            fall = bpc + 8
            count += 2  # the branch and its delay slot
            cond = None
            link = None
            tgt = None
            regjmp = None
            likely = False
            if op == 2:  # j
                tgt = ((bpc + 4) & 0xF0000000) | ((word & 0x03FFFFFF) << 2)
            elif op == 3:  # jal
                link = "R[31] = %d" % ((bpc + 8) & M)
                tgt = ((bpc + 4) & 0xF0000000) | ((word & 0x03FFFFFF) << 2)
            elif op == 4:
                cond = "R[%d] == R[%d]" % (rs, rt)
                tgt = taken
            elif op == 5:
                cond = "R[%d] != R[%d]" % (rs, rt)
                tgt = taken
            elif op == 6:
                cond = "s32(R[%d]) <= 0" % rs
                tgt = taken
            elif op == 7:
                cond = "s32(R[%d]) > 0" % rs
                tgt = taken
            elif op in (20, 21, 22, 23):  # beql / bnel / blezl / bgtzl
                likely = True
                cond = ("R[%d] == R[%d]" % (rs, rt) if op == 20 else
                        "R[%d] != R[%d]" % (rs, rt) if op == 21 else
                        "s32(R[%d]) <= 0" % rs if op == 22 else
                        "s32(R[%d]) > 0" % rs)
                tgt = taken
            elif op == 1:  # REGIMM: bltz/bgez (al/l forms)
                if rt >= 16:  # bltzal/bgezal/bltzall/bgezall link always
                    link = "R[31] = %d" % ((bpc + 8) & M)
                cond = ("s32(R[%d]) < 0" if rt in (0, 16, 2, 18) else "s32(R[%d]) >= 0") % rs
                likely = rt in (2, 3, 18, 19)
                tgt = taken
            elif op == 18 and rs == 8:  # bc2f/bc2t (+ likely): VFPU CC branches
                cond = "cpu._vfpu_cc(%d, %d)" % ((word >> 18) & 3,
                                                 (word >> 16) & 1)
                likely = ((word >> 17) & 1) != 0
                tgt = taken
            else:  # jr / jalr (SPECIAL fn 8 / 9)
                if fn == 9:
                    rd = (word >> 11) & 31
                    link = "R[%d] = %d" % (rd if rd else 31, (bpc + 8) & M)
                regjmp = "R[%d]" % rs
            # condition is computed BEFORE the delay slot runs, exactly like
            # the scalar core reads the registers at branch-execution time
            if cond is not None:
                lines.append("_c = 1 if %s else 0" % cond)
            if link is not None:
                lines.append(link)
            if regjmp is not None:
                lines.append("_t = %s & 0xFFFFFFFF" % regjmp)
            dpc = bpc + 4
            dword = m.r32(dpc)
            dcls = self._cls(dword)
            ds_lines = []
            if dcls == "sys":
                ds_lines.append("cpu._sys(%d)" % dpc)
            elif dcls == "branch":
                # branch in a delay slot: architecturally unpredictable; run
                # it through the scalar core and honor whatever it returns
                ds_lines.append("_r = fbx2(%d, %d)" % (dword, dpc))
            else:
                self._emit_line(dword, dpc, ds_lines)
            em_likely = likely and dcls != "branch" and cond is not None
            if em_likely:
                # branch-likely: the delay slot executes only when taken
                fused = False
                lines.append("if _c:")
                lines.extend("    " + l for l in ds_lines)
                lines.append("    return (%d, %d)" % (tgt, count))
                lines.append("return (%d, %d)" % (fall, count - 1))
            else:
                lines.extend(ds_lines)
                fused = (
                    cond is not None
                    and dcls == "line"
                    and start_pc <= tgt < bpc
                    and (tgt - start_pc) % 4 == 0
                )
            if not fused and not em_likely:
                if dcls == "branch":
                    if cond is not None:
                        lines.append("if _c: return (%d, %d)" % (tgt, count))
                        lines.append("if _r is None: return (%d, %d)" % (fall, count))
                        lines.append("return (_r, %d)" % count)
                    else:
                        lines.append("if _r is None: return (%d, %d)" % (tgt, count))
                        lines.append("return (_r, %d)" % count)
                elif cond is not None:
                    lines.append("if _c: return (%d, %d)" % (tgt, count))
                    lines.append("return (%d, %d)" % (fall, count))
                elif regjmp is not None:
                    lines.append("return (_t, %d)" % count)
                else:
                    lines.append("return (%d, %d)" % (tgt, count))

        ns = {
            "R": self.r,
            "ram": self.m.ram,
            "vram": self.m.vram,
            "cpu": self,
            "blocks": self._blocks,
            "cell": self._crange,
            "fbl": self._fb_load,
            "fbs": self._fb_store,
            "fbx": self._fb_exotic,
            "fbx2": self._fb_exec,
            "s32": _s32,
            "ce": CpuError,
            "me": MemError,
            "_Z4": b"\x00\x00\x00\x00",
            "_Z2": b"\x00\x00",
        }
        hdr = (
            "def _b(R=R, ram=ram, vram=vram, cpu=cpu, blocks=blocks, cell=cell, "
            "fbl=fbl, fbs=fbs, fbx=fbx, fbx2=fbx2, s32=s32, ce=ce, me=me, "
            "_Z4=_Z4, _Z2=_Z2):\n"
        )
        if fused:
            # backward branch into this block: keep the whole loop inside one
            # closure. Instructions before the branch target run once as a
            # prologue; the loop body starts AT the target (otherwise the
            # loop would re-run pre-loop setup every iteration).
            pro_n = (tgt - start_pc) >> 2
            k = marks[pro_n]
            loop_count = count - pro_n
            idiom = self._memset_idiom(insns, pro_n, branch, dword, tgt)
            if idiom is not None:
                # bulk fill: the do-while runs N = max(count,1) iterations;
                # the whole run becomes one slice assignment (C memcpy) plus
                # the register bookkeeping. The scalar loop would write each
                # word and only then segfault if the range crossed out of a
                # region - the bulk path raises without the partial write,
                # which no real display code relies on.
                base_r, cnt_r, val_r, loop_len = idiom
                vexpr = "_Z4" if val_r == 0 else "R[%d].to_bytes(4, 'little')" % val_r
                src = hdr + "".join("    " + l + "\n" for l in lines[:k])
                src += "    _n = %d\n" % pro_n
                src += "    _c0 = R[%d]\n" % cnt_r
                # counter must be 1..4M: 0 would wrap 2^32 times (the scalar
                # loop dies on its runaway guard) and >4M cannot fit any region
                src += "    if not 0 < _c0 <= 4194304: raise ce('runaway bulk fill at 0x%08X')\n" % bpc
                src += "    _nn = _c0\n"
                src += "    _a = R[%d]\n" % base_r
                src += "    _f = %s * _nn\n" % vexpr
                src += "    if _a & 3: raise me('unaligned write32 at 0x%08X' % _a)\n"
                src += "    if not (_a & 0x04000000) and _a + _nn * 4 <= %d:\n" % self._ram_len
                src += "        ram[_a:_a + _nn * 4] = _f\n"
                src += "        if cell[0] < _a + _nn * 4 and cell[1] > _a: blocks.clear()\n"
                src += "    elif _a & 0x04000000 and (_a & 0x01FFFFFF) + _nn * 4 <= %d:\n" % self._vr_len
                src += "        _o = _a & 0x01FFFFFF\n"
                src += "        vram[_o:_o + _nn * 4] = _f\n"
                src += "    else:\n"
                src += "        raise me('segfault: 0x%08X is not mapped' % _a)\n"
                src += "    R[%d] = (_a + _nn * 4) & 0xFFFFFFFF\n" % base_r
                src += "    R[%d] = (_c0 - _nn) & 0xFFFFFFFF\n" % cnt_r
                src += "    _n += _nn * %d\n" % loop_count
                src += "    return (%d, _n)\n" % fall
            else:
                src = hdr + "".join("    " + l + "\n" for l in lines[:k])
                src += "    _n = %d\n" % pro_n
                src += "    while True:\n"
                src += "".join("        " + l + "\n" for l in lines[k:])
                src += "        _n += %d\n" % loop_count
                src += (
                    "        if _n >= 20000000: raise ce('runaway backward loop at 0x%08X')\n"
                    % bpc
                )
                src += "        if not _c: return (%d, _n)\n" % fall
        else:
            src = hdr + "".join("    " + l + "\n" for l in lines)
            if branch is None:
                src += "    return (%d, %d)\n" % (end_pc, count)
        exec(src, ns)
        self._last_src = src  # debugging aid: source of the last compiled block
        blk = (ns["_b"], count)
        self._blocks[start_pc] = blk
        cr = self._crange
        if start_pc < cr[0]:
            cr[0] = start_pc
        if start_pc + count * 4 > cr[1]:
            cr[1] = start_pc + count * 4
        return blk

    @property
    def block_count(self):
        return len(self._blocks)

    def run_frame(self, max_steps=50_000_000):
        """Execute machine code until the next frame boundary: a vsync syscall
        for demos, an HLE vblank import for EBOOTs. Runs on the block cache;
        with trace=True it uses the exact scalar step() per instruction
        instead. Returns instructions executed."""
        if not self.running:
            return 0
        if self.hle is not None and self.hle.sched_active:
            self.hle.frame_done = False
            n = self.hle.schedule(max_steps)
            if n >= max_steps and not self.frame_done:
                self.hle.no_vblank = True   # compute-heavy frame, cut off
            return n
        self.frame_done = False
        if self.trace:
            n = 0
            while not self.frame_done and self.running and n < max_steps:
                self.step()
                n += 1
            return n
        blocks = self._blocks
        hle = self.hle
        hstubs = hle.stubs if hle is not None else None
        pc = self.pc
        steps = 0
        try:
            while not self.frame_done and self.running:
                if steps >= max_steps:
                    if hle is not None:
                        hle.no_vblank = True
                        break  # EBOOT without vblank waits: end the frame anyway
                    raise CpuError(
                        "frame did not finish within {} steps - runaway code?".format(max_steps)
                    )
                if pc & 3:
                    raise CpuError("PC not aligned: 0x%08X" % pc)
                if hstubs is not None:
                    fn = hstubs.get(pc)
                    if fn is not None:
                        newpc = hle.call(fn, pc)
                        steps += 2
                        pc = (newpc if newpc is not None
                              else self.r[31] & 0xFFFFFFFF)
                        continue
                blk = blocks.get(pc)
                if blk is None:
                    blk = self._compile_block(pc)
                ret = blk[0]()
                pc = ret[0]
                steps += ret[1]
        finally:
            self.pc = pc & 0xFFFFFFFF
            self.npc = (pc + 4) & 0xFFFFFFFF
            self.steps += steps
        return steps

    # ============================================================== vfpu ==
    # Allegrex VFPU (COP2), ported from the open-source references:
    # PPSSPP Core/MIPS/InterpreterVFPU.cpp + MIPSVFPUUtils.cpp (register
    # layout, prefix semantics, per-op behavior) and MIPSTables.cpp (opcode
    # tables). Registers are stored as raw 32-bit patterns so the bit-level
    # integer ops (vs2i/vi2s/vc2i/...) are exact.

    def _vfpu_cc(self, cc, tf):
        """bvf/bvt condition: bvf branches when the CC bit is CLEAR (tf=0),
        bvt when SET (tf=1). CC bits 0-3 = lanes, 4 = any, 5 = all."""
        bit = (self.vfpu_ctrl[3] >> cc) & 1
        return (1 - bit) if tf == 0 else bit

    def _vfpu(self, op):
        V = self.v
        C = self.vfpu_ctrl
        top = op >> 26
        if top == 0x12:  # COP2: mfv/mtv/mfc2/mtc2/cfc2/ctc2 (bc2 is a branch)
            rs = (op >> 21) & 31
            rt = (op >> 16) & 31
            imm = op & 0xFF
            if rs == 3:    # mfv: GPR <- VFPU scalar / control (mfvc when imm>=128)
                if rt:
                    self.r[rt] = (V[imm & 127] if imm < 128 else
                                  C[imm - 128] & 0xFFFFFFFF)
            elif rs == 7:  # mtv / mtvc
                if imm < 128:
                    V[imm] = self.r[rt] & 0xFFFFFFFF
                elif imm < 128 + 16:
                    C[imm - 128] = self.r[rt] & 0xFFFFFFFF
            elif rs == 0:  # mfc2: like mfv with the 5-bit fs field
                fs = (op >> 11) & 31
                if rt:
                    self.r[rt] = V[fs] & 0xFFFFFFFF
            elif rs == 4:  # mtc2
                fs = (op >> 11) & 31
                V[fs] = self.r[rt] & 0xFFFFFFFF
            elif rs == 2:  # cfc2: read control reg
                if rt:
                    self.r[rt] = C[(op >> 11) & 31]
            elif rs == 6:  # ctc2
                C[(op >> 11) & 31] = self.r[rt] & 0xFFFFFFFF
            # rs 0x1C(halt)/19(mfic)/25(mtic) and unknown: NOP (retail hw-only)
            return

        if top == 0x37:  # prefixes + viim/vfim (subop in bits 25:23)
            sub = (op >> 23) & 7
            if sub <= 5:
                data = op & 0x000FFFFF
                which = sub >> 1  # 0=s,1=t,2=d
                if which == 2:
                    data &= 0x00000FFF
                C[which] = data
                return
            vt = ((op >> 16) & 31) | ((op & 1) << 5)
            if sub == 6:   # viim.s
                val = _vbits(float(_s16(op & 0xFFFF)))
            else:          # vfim.s: half-float pair -> float
                val = _vfpu_h2f_bits(op & 0xFFFF)
            regs = _vfpu_vregs(vt, 1)
            self._vfpu_write1(regs, val)
            C[0] = C[1] = 0xE4
            C[2] = 0
            return

        if top == 0x34:  # 2-op / conversions / misc (rs selects the table)
            rs = (op >> 21) & 31
            if rs == 0:      # VFPU4: vmov..vrexp2 (optype bits 20:16)
                self._vfpu_v2op(op, (op >> 16) & 31)
                return
            if rs == 1:      # VFPU7: rnds/rndi/rndf/h2f/f2h/byte/color convs
                self._vfpu_conv(op, (op >> 16) & 31)
                return
            if rs == 2:      # VFPU9: vsrt/vbfy/vocp/vfad/vavg/vsgn/vmfvc/vmtvc
                self._vfpu_misc9(op, (op >> 16) & 31)
                return
            idx = (op >> 21) & 31  # VFPU4Jump: vcst/vf2in../vi2f/vcmov/vwbn
            if idx == 3:     # vcst
                c = _VFPU_CST[(op >> 16) & 31]
                regs = _vfpu_vregs(op & 0x7F, _vfpu_size(op))
                self._vfpu_write1(regs, _vbits(c) if regs is regs else 0)
                return
            if idx in (9, 10, 11, 12):   # vf2in/iz/iu/id
                self._vfpu_f2i(op, idx - 9)
                return
            if idx == 13:    # vi2f
                self._vfpu_i2f(op)
                return
            if idx == 14:    # vcmov
                self._vfpu_vcmov(op)
                return
            # vwbn (17-24): rare exponent rewrite - run as vmov (retail-safe)
            self._vfpu_v2op(op, 0)
            return

        if top == 0x3C:  # matrix ops (vmmul/vtfm/vmscl/vcrsp/vqmul/vrot/init)
            self._vfpu_matrix(op)
            return

        if top in (0x32, 0x36):  # lv.s / lv.q
            self._vfpu_lv(op)
            return
        if top == 0x35:          # lvl.q / lvr.q
            self._vfpu_lvlvr(op)
            return
        if top in (0x3A, 0x3E):  # sv.s / sv.q
            self._vfpu_sv(op)
            return
        if top == 0x3D:          # svl.q / svr.q
            self._vfpu_svlvr(op)
            return

        if top in (0x18, 0x19, 0x1B):  # vadd/vsub/vsbn/vdiv, vmul family, vcmp
            self._vfpu_alu(op)
            return

        # 0x1C special2 (halt / mfic / mtic): hardware-only, run as NOP.

    def _vfpu_read(self, size, reg):
        """Read a VFPU vector -> list of raw 32-bit patterns."""
        V = self.v
        mtx = (reg >> 2) & 7
        col = reg & 3
        trans = (reg >> 5) & 1
        if size == 1:
            return [V[mtx * 4 + col + (((reg >> 5) & 3) * 32)]]
        regs = _vfpu_vregs(reg, size)
        return [V[i] for i in regs]

    def _vfpu_write1(self, regs, val):
        """Write one lane honoring the D-prefix mask."""
        dp = self.vfpu_ctrl[2]
        mask = (dp >> 8) if dp else 0xF
        V = self.v
        for i, r in enumerate(regs):
            if (mask >> i) & 1:
                V[r] = val & 0xFFFFFFFF

    def _vfpu_write(self, size, reg, lanes, respect_mask=True):
        dp = self.vfpu_ctrl[2]
        mask = ((dp >> 8) & 0xF) if (dp and respect_mask) else 0xF
        V = self.v
        regs = _vfpu_vregs(reg, size)
        for i, r in enumerate(regs):
            if i < len(lanes) and ((mask >> i) & 1):
                V[r] = lanes[i] & 0xFFFFFFFF

    def _vfpu_apply_s(self, lanes, size, invalid=_vbits(0.0)):
        return _vfpu_prefix_st(self.vfpu_ctrl[0], lanes, size, invalid)

    def _vfpu_apply_t(self, lanes, size, invalid=_vbits(0.0)):
        return _vfpu_prefix_st(self.vfpu_ctrl[1], lanes, size, invalid)

    def _vfpu_apply_d(self, lanes, size, only_mask=False):
        return _vfpu_prefix_d(self.vfpu_ctrl[2], lanes, size, only_mask)

    def _vfpu_eat(self):
        self.vfpu_ctrl[0] = 0xE4
        self.vfpu_ctrl[1] = 0xE4
        self.vfpu_ctrl[2] = 0

    def _vfpu_lanes(self, size, reg):
        return _vfpu_prefix_st(self.vfpu_ctrl[0], self._vfpu_read(size, reg),
                               size)

    def _vfpu_alu(self, op):
        top = op >> 26
        sub = (op >> 23) & 7
        sz = _vfpu_size(op)
        vd, vs, vt = op & 0x7F, (op >> 8) & 0x7F, (op >> 16) & 0x7F
        C = self.vfpu_ctrl
        if top == 0x18:
            if sub == 2:  # vsbn: rewrite exponent (2-op)
                s = self._vfpu_apply_s(self._vfpu_read(sz, vs), sz)
                t = _vfpu_prefix_st(C[1], self._vfpu_read(sz, vt), sz)
                exp = (127 + _s32(t[0])) & 0xFF
                d0 = (s[0] & ~0x7F800000) | (exp << 23)
                prev = s[0] & 0x7F800000
                lanes = [d0 if prev not in (0, 0x7F800000) else s[0]]
                lanes += s[1:]
                self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
                self._vfpu_eat()
                return
            fn = {0: _fadd, 1: _fsub, 7: _fdiv}.get(sub)
            if fn is None:
                self._vfpu_eat()
                return
            s = self._vfpu_lanes(sz, vs)
            t = _vfpu_prefix_st(C[1], self._vfpu_read(sz, vt), sz)
            lanes = [_vbits(fn(_vf32(s[i]), _vf32(t[i]))) for i in range(sz)]
            self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
            self._vfpu_eat()
            return
        if top == 0x19:
            s = self._vfpu_read(sz, vs)
            s = self._vfpu_apply_s(s, sz)
            t = self._vfpu_read(sz, vt)
            t = self._vfpu_apply_t(t, sz)
            if sub == 0:    # vmul
                lanes = [_vbits(_fmul(_vf32(s[i]), _vf32(t[i]))) for i in range(sz)]
                self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
            elif sub == 1:  # vdot
                v = _fsum([_fmul(_vf32(s[i]), _vf32(t[i])) for i in range(sz)])
                self._vfpu_write(1, vd, [_vfpu_dot_result(v)])
                self._vfpu_apply_d([_vfpu_dot_result(v)], 1)
            elif sub == 2:  # vscl (T comes from lane (vt>>5)&3)
                tlane = (vt >> 5) & 3
                ts = [t[tlane] if i == tlane else t[0] for i in range(4)]
                ts = _vfpu_prefix_st(C[1], ts, 4)
                lanes = [_vbits(_fmul(_vf32(s[i]), _vf32(ts[i]))) for i in range(sz)]
                self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
            elif sub == 4:  # vhdp: dot with 1.0 forced on the last S lane
                t4 = (self._vfpu_read(sz, vt) + [0, 0, 0, 0])[:4]
                t4 = self._vfpu_apply_t(t4, 4)
                s4 = (self._vfpu_read(sz, vs) + [0, 0, 0, 0])[:4]
                s4[sz - 1] = _vbits(1.0)
                v = _fsum([_fmul(_vf32(s4[i]), _vf32(t4[i])) for i in range(4)])
                self._vfpu_write(1, vd, [_vfpu_dot_result(v)])
            elif sub == 5:  # vcrs: half cross (forced swizzles)
                s2 = _vfpu_prefix_st(_vfpu_rewrite(C[0], 0x3FFFFFFF, [1, 2, 0, 0]),
                                     self._vfpu_read(sz, vs), sz)
                t2 = _vfpu_prefix_st(_vfpu_rewrite(C[1], 0x3FFFFFFF, [2, 0, 1, 0]),
                                     self._vfpu_read(sz, vt), sz)
                lanes = [_vbits(_fmul(_vf32(s2[i]), _vf32(t2[i]))) for i in range(sz)]
                self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
            elif sub == 6:  # vdet: 2x2 determinant
                s2 = self._vfpu_apply_s(self._vfpu_read(4, vs), 4)
                t2 = _vfpu_prefix_st(_vfpu_rewrite(C[1], 0xFFFFFF3F, [1, 0, 0, 0]),
                                     self._vfpu_read(sz, vt), sz)
                v = _fsum([_fmul(_vf32(s2[0]), _vf32(t2[0])),
                           _fmul(-_vf32(s2[1]), _vf32(t2[1]))])
                self._vfpu_write(1, vd, [_vfpu_dot_result(v)])
            else:
                self._vfpu_eat()
                return
            self._vfpu_eat()
            return
        # 0x1B: compares / min / max / select
        if sub == 0:    # vcmp
            cond = op & 15
            s = self._vfpu_lanes(sz, vs)
            t = _vfpu_prefix_st(C[1], self._vfpu_read(sz, vt), sz)
            cc = 0
            orv = 0
            andv = 1
            aff = (1 << 4) | (1 << 5)
            for i in range(sz):
                a, b = _vf32(s[i]), _vf32(t[i])
                na, nb = math.isnan(a), math.isnan(b)
                ia, ib = math.isinf(a), math.isinf(b)
                c = _VFPU_CMP[cond](a, b, na, nb, ia, ib)
                cc |= c << i
                orv |= c
                andv &= c
                aff |= 1 << i
            C[3] = (C[3] & ~aff) | ((cc | (orv << 4) | (andv << 5)) & aff)
            self._vfpu_eat()
            return
        s = self._vfpu_lanes(sz, vs)
        t = _vfpu_prefix_st(C[1], self._vfpu_read(sz, vt), sz)
        if sub in (6, 7):  # vsge / vslt
            pick = (lambda a, b: a >= b) if sub == 6 else (lambda a, b: a < b)
            lanes = [0 if (math.isnan(_vf32(s[i])) or math.isnan(_vf32(t[i])))
                     else _vbits(1.0 if pick(_vf32(s[i]), _vf32(t[i])) else 0.0)
                     for i in range(sz)]
        elif sub == 5:     # vscmp
            lanes = []
            for i in range(sz):
                a, b = _vf32(s[i]), _vf32(t[i])
                if math.isnan(a - b):
                    sm = s[i] & 0x7FFFFFFF
                    tm = t[i] & 0x7FFFFFFF
                    sb = -(sm if s[i] & 0x80000000 else -sm) - \
                         (-(tm if t[i] & 0x80000000 else -tm))
                    lanes.append(_vbits(1.0 if 0 < sb else (-1.0 if sb < 0 else 0.0)))
                else:
                    lanes.append(_vbits(1.0 if a > b else (-1.0 if a < b else 0.0)))
        else:              # vmin / vmax
            big = sub == 3
            lanes = []
            for i in range(sz):
                su, tu = s[i], t[i]
                sk = _vfpu_minmax_key(su)
                tk = _vfpu_minmax_key(tu)
                lanes.append(su if (sk > tk if big else sk < tk) else tu)
        self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
        self._vfpu_eat()

    def _vfpu_v2op(self, op, kind):
        sz = _vfpu_size(op)
        vd, vs = op & 0x7F, (op >> 8) & 0x7F
        C = self.vfpu_ctrl
        n = sz
        if kind in (16, 17, 18, 19, 20, 21, 22, 23, 24, 26, 28):
            # 1-lane semantics: prefix applies to the last lane as single
            s = self._vfpu_read(sz, vs)
            last = _vfpu_prefix_st(C[0], [s[n - 1]], 1, _vbits(0.0))[0]
            lanes = [_VFPU_V2[kind](_vf32(last)) for _ in range(n)]
            if _vfpu_last_lane_invalid(C[0]):
                lanes[n - 1] = 0
            # D prefix applies to the last lane only
            lastmask = (C[2] & 0x100) << (n - 1)
            lastsat = (C[2] & 3) << (n + n - 2)
            C[2] = lastmask | lastsat
            self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
            self._vfpu_eat()
            return
        s = self._vfpu_lanes(sz, vs)
        if kind in (4, 5, 6, 7, 3):  # sat0/sat1/zero/one/identity builtins
            if kind == 6:
                s = [0] * n
            elif kind == 7:
                s = [_vbits(1.0)] * n
            elif kind == 3:  # vidt: 1 on lane (vd & 3) for quads/triples
                off = vd & (3 if sz >= 3 else 1)
                s = [_vbits(1.0 if i == off else 0.0) for i in range(n)]
        lanes = []
        for i in range(n):
            x = s[i]
            if kind == 0 or kind == 1 or kind == 2:   # vmov/vabs/vneg (prefix did it)
                lanes.append(x)
            elif kind == 4:   # vsat0
                v = _vf32(x)
                if math.isnan(v):
                    lanes.append(x)
                elif v <= 0:
                    lanes.append(0)
                else:
                    lanes.append(_vbits(min(v, 1.0)))
            elif kind == 5:   # vsat1
                v = _vf32(x)
                if math.isnan(v):
                    lanes.append(x)
                else:
                    lanes.append(_vbits(max(-1.0, min(v, 1.0))))
            else:
                lanes.append(x)
        self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
        self._vfpu_eat()

    def _vfpu_conv(self, op, kind):
        sz = _vfpu_size(op)
        vd, vs = op & 0x7F, (op >> 8) & 0x7F
        C = self.vfpu_ctrl
        if kind == 0:      # vrnds: seed
            s = _vfpu_prefix_st(C[0], self._vfpu_read(1, vs), 1)
            self._vrnd_state = _s32(s[0]) & 0xFFFFFFFF
            self._vfpu_eat()
            return
        if kind in (1, 2, 3):  # vrndi/vrndf1/vrndf2
            lanes = []
            for _ in range(sz):
                r = self._vfpu_rand32()
                if kind == 1:
                    lanes.append(r)
                else:
                    lanes.append((0x3F800000 if kind == 2 else 0x40000000) |
                                 (r & 0x007FFFFF))
            self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
            self._vfpu_eat()
            return
        if kind == 18:     # vf2h: two halves per lane out
            s = _vfpu_prefix_st(C[0], self._vfpu_read(sz, vs), sz)
            if sz <= 2:
                lanes = [_vfpu_f2h_bits(_vf32(s[0])) |
                         (_vfpu_f2h_bits(_vf32(s[1])) << 16)]
                out_size = 1
            else:
                lanes = [_vfpu_f2h_bits(_vf32(s[0])) |
                         (_vfpu_f2h_bits(_vf32(s[1])) << 16),
                         _vfpu_f2h_bits(_vf32(s[2])) |
                         (_vfpu_f2h_bits(_vf32(s[3])) << 16)]
                out_size = 2
            self._vfpu_write(out_size, vd, self._vfpu_apply_d(lanes, out_size))
            self._vfpu_eat()
            return
        if kind == 19:     # vh2f
            s = _vfpu_prefix_st(C[0], self._vfpu_read(sz, vs), sz)
            if sz == 1:
                lanes = [_vfpu_h2f_bits(s[0] & 0xFFFF),
                         _vfpu_h2f_bits(s[0] >> 16)]
                out_size = 2
            else:
                lanes = [_vfpu_h2f_bits(s[0] & 0xFFFF),
                         _vfpu_h2f_bits(s[0] >> 16),
                         _vfpu_h2f_bits(s[1] & 0xFFFF),
                         _vfpu_h2f_bits(s[1] >> 16)]
                out_size = 4
            self._vfpu_write(out_size, vd, self._vfpu_apply_d(lanes, out_size))
            self._vfpu_eat()
            return
        if kind == 22:     # vsbz: scale by zero (extract mantissa)
            s = _vfpu_lanes(sz, vs)
            x = s[0]
            if math.isnan(_vf32(x)) or (x & 0x7F800000) == 0:
                lanes = [x] + s[1:]
            else:
                lanes = [(127 << 23) | (x & 0x007FFFFF)] + s[1:]
            self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
            self._vfpu_eat()
            return
        if kind == 23:     # vlgb: exponent extract
            s = _vfpu_lanes(sz, vs)
            x = s[0]
            exp = (x & 0x7F800000) >> 23
            if exp == 0xFF:
                lanes = [x] + s[1:]
            elif exp == 0:
                lanes = [_vbits(float("-inf"))] + s[1:]
            else:
                lanes = [_vbits(float(exp - 127))] + s[1:]
            self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
            self._vfpu_eat()
            return
        if kind in (24, 25, 26, 27):   # vuc2i/vc2i/vus2i/vs2i -> pair-expand
            s = _vfpu_prefix_st(C[0], self._vfpu_read(sz, vs), sz)
            lanes = []
            if kind == 24:
                value = s[0]
                for i in range(4):
                    lanes.append((((value & 0xFF) * 0x01010101) & 0xFFFFFFFF) >> 1)
                    value >>= 8
            elif kind == 25:
                value = s[0]
                lanes = [((value & 0xFF) << 24) & 0xFFFFFFFF,
                         ((value & 0xFF00) << 16) & 0xFFFFFFFF,
                         ((value & 0xFF0000) << 8) & 0xFFFFFFFF,
                         (value & 0xFF000000)]
            else:
                for i in range(sz):
                    value = s[i]
                    lo = (value & 0xFFFF) << (15 if kind == 26 else 16)
                    hi = ((value & 0xFFFF0000) >> 1) if kind == 26 else \
                         (value & 0xFFFF0000)
                    lanes.append(lo & 0xFFFFFFFF)
                    lanes.append(hi & 0xFFFFFFFF)
                if sz == 1:
                    lanes = lanes[:2]
            oz = 4 if kind in (24, 25) or sz == 1 else (4 if sz >= 2 else 2)
            self._vfpu_write(oz, vd, self._vfpu_apply_d(lanes, oz))
            self._vfpu_eat()
            return
        if kind in (28, 29, 30, 31):   # vi2uc/vi2c/vi2us/vi2s -> pair-collapse
            s = _vfpu_prefix_st(C[0], self._vfpu_read(sz, vs), sz)
            s4 = (s + [0, 0, 0, 0])[:4]
            lanes = []
            if kind == 28:
                acc = 0
                for i in range(4):
                    v = max(_s32(s4[i]), 0)
                    acc |= ((v >> 23) & 0xFF) << (i * 8)
                lanes = [acc]
                oz = 1
            elif kind == 29:
                acc = 0
                for i in range(4):
                    acc |= (((s4[i] >> 24) & 0xFF) << (i * 8))
                lanes = [acc]
                oz = 1
            else:
                sh = 15 if kind == 30 else 16
                elems = (sz + 1) // 2
                for i in range(elems):
                    low = max(_s32(s4[i * 2]), 0) >> sh if kind == 30 \
                        else _s32(s4[i * 2]) >> 16
                    high = max(_s32(s4[i * 2 + 1]), 0) >> sh if kind == 30 \
                        else _s32(s4[i * 2 + 1]) >> 16
                    lanes.append((low & 0xFFFF) | ((high & 0xFFFF) << 16))
                oz = 2 if sz >= 3 else 1
            self._vfpu_write(oz, vd, self._vfpu_apply_d(lanes, oz))
            self._vfpu_eat()
            return
        self._vfpu_eat()

    def _vfpu_rand32(self):
        x = self._vrnd_state
        x ^= (x << 13) & 0xFFFFFFFF
        x ^= x >> 17
        x ^= (x << 5) & 0xFFFFFFFF
        self._vrnd_state = x & 0xFFFFFFFF
        return x & 0xFFFFFFFF

    def _vfpu_misc9(self, op, kind):
        sz = _vfpu_size(op)
        vd, vs = op & 0x7F, (op >> 8) & 0x7F
        C = self.vfpu_ctrl
        if kind == 16:     # vmfvc: VI(vd) <- ctrl[imm7]
            imm = (op >> 8) & 0x7F
            self._vfpu_write(1, vd, [C[imm] if imm < 16 else 0])
            return
        if kind == 17:     # vmtvc: ctrl[imm7] <- VI(vs)
            imm = op & 0x7F
            if imm < 16:
                C[imm] = self._vfpu_read(1, vs)[0] & 0xFFFFFFFF
            return
        s = self._vfpu_lanes(sz, vs)
        if kind in (4, 5):  # vocp / vsocp: 1 + (-x)
            lanes = []
            for i in range(sz):
                v = -_vf32(s[i])
                if math.isnan(v):
                    v = abs(v)
                lanes.append(_vbits(1.0 + v))
            self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
            self._vfpu_eat()
            return
        if kind == 6:       # vfad: horizontal add
            t = [_vbits(1.0)] * 4
            t = _vfpu_prefix_st(_vfpu_rewrite(C[1], 0xFFFFFF, [0, 0, 0, 0]), t, 4)
            s4 = (s + [0, 0, 0, 0])[:4]
            v = _fsum([_fmul(_vf32(s4[i]), _vf32(t[i])) for i in range(sz)])
            self._vfpu_write(1, vd, [_vfpu_dot_result(v)])
            self._vfpu_eat()
            return
        if kind == 7:       # vavg: horizontal average
            tc = {1: 0.0, 2: 0.5, 3: 1.0 / 3.0, 4: 1.0 / 4.0}[sz]
            t = [_vbits(tc)] * 4
            t = _vfpu_prefix_st(_vfpu_rewrite(C[1], 0xFF1FFFFF, [0, 0, 0, 0]), t, 4)
            s4 = (s + [0, 0, 0, 0])[:4]
            v = _fsum([_fmul(_vf32(s4[i]), _vf32(t[i])) for i in range(sz)])
            self._vfpu_write(1, vd, [_vfpu_dot_result(v)])
            self._vfpu_eat()
            return
        if kind == 10:      # vsgn
            lanes = []
            for i in range(sz):
                v = _vf32(s[i])
                lanes.append(_vbits(1.0 if v > 0 else (-1.0 if v < 0 else 0.0)))
            self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
            self._vfpu_eat()
            return
        if kind in (2, 3):  # vbfy1 / vbfy2: butterfly (forced swizzle + negates)
            t = _vfpu_prefix_st(
                _vfpu_rewrite(C[1], 0xFFFFFF, [1, 0, 3, 2] if kind == 2 else [2, 3, 0, 1]),
                self._vfpu_read(sz, vs), sz)
            negs = [0, 1, 0, 1] if kind == 2 else [0, 0, 1, 1]
            s2 = _vfpu_prefix_st(
                _vfpu_rewrite(C[0], 0, None, negs),
                self._vfpu_read(sz, vs), sz)
            lanes = [_vbits(_fadd(_vf32(s2[i]), _vf32(t[i]))) for i in range(sz)]
            self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
            self._vfpu_eat()
            return
        if kind in (0, 1, 8, 9):  # vsrt1-4: pair sorts (min/max halves)
            swz = {0: [1, 0, 3, 2], 1: [3, 2, 1, 0],
                   8: [2, 3, 0, 1], 9: [0, 1, 2, 3]}[kind]
            t = _vfpu_prefix_st(_vfpu_rewrite(C[1], 0, swz),
                                self._vfpu_read(sz, vs), sz)
            lanes = []
            for a, b in ((0, 1), (2, 3)):
                lo = t[a] if _vfpu_minmax_key(t[a]) < _vfpu_minmax_key(s[a]) else s[a]
                hi = s[b] if _vfpu_minmax_key(s[b]) > _vfpu_minmax_key(t[b]) else t[b]
                lanes += [lo, hi]
            self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
            self._vfpu_eat()
            return
        # vt4444/vt5551/vt5650 color conversions: run as vmov (rare)
        self._vfpu_v2op(op, 0)

    def _vfpu_f2i(self, op, mode):
        sz = _vfpu_size(op)
        vd, vs = op & 0x7F, (op >> 8) & 0x7F
        mult = float(1 << ((op >> 16) & 31))
        s = self._vfpu_lanes(sz, vs)
        lanes = []
        for i in range(sz):
            a = _vf32(s[i])
            if math.isnan(a):
                lanes.append(0x7FFFFFFF)
                continue
            sv = a * mult
            if sv > 0x7FFFFFFF:
                lanes.append(0x7FFFFFFF)
            elif sv <= -0x80000000:
                lanes.append(0x80000000)
            else:
                if mode == 0:    # n: round-half-up
                    lanes.append(int(math.floor(sv + 0.5)) & 0xFFFFFFFF)
                elif mode == 1:  # z: truncate toward zero
                    lanes.append(int(sv) & 0xFFFFFFFF)
                elif mode == 2:  # u: ceil
                    lanes.append(int(math.ceil(sv)) & 0xFFFFFFFF)
                else:            # d: floor
                    lanes.append(int(math.floor(sv)) & 0xFFFFFFFF)
        self._vfpu_write(sz, vd, lanes)
        self._vfpu_eat()

    def _vfpu_i2f(self, op):
        sz = _vfpu_size(op)
        vd, vs = op & 0x7F, (op >> 8) & 0x7F
        mult = 1.0 / float(1 << ((op >> 16) & 31))
        s = self._vfpu_lanes(sz, vs)
        lanes = [_vbits(_fmul(float(_s32(s[i])), mult)) for i in range(sz)]
        self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
        self._vfpu_eat()

    def _vfpu_vcmov(self, op):
        sz = _vfpu_size(op)
        vd, vs = op & 0x7F, (op >> 8) & 0x7F
        tf = (op >> 19) & 1
        imm3 = (op >> 16) & 7
        s = self._vfpu_lanes(sz, vs)
        d = _vfpu_prefix_st(self.vfpu_ctrl[1], self._vfpu_read(sz, vd), sz)
        cc = self.vfpu_ctrl[3]
        if imm3 == 6:
            lanes = [s[i] if ((cc >> i) & 1) != tf else d[i] for i in range(sz)]
        else:
            if ((cc >> imm3) & 1) != tf:
                lanes = s
            else:
                lanes = d
        self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes, sz))
        self._vfpu_eat()

    def _vfpu_lv(self, op):
        sz = 1 if (op >> 26) == 0x32 else 4
        vt = ((op >> 16) & 31) | ((op & 3) << 5) if sz == 1 else \
            ((op >> 16) & 31) | ((op & 1) << 5)
        rs = (op >> 21) & 31
        imm = _s16(op & 0xFFFC)
        addr = (self.r[rs] + imm) & 0xFFFFFFFF
        m = self.m
        lanes = []
        for i in range(sz):
            a = (addr + 4 * i) & 0xFFFFFFFF
            lanes.append(m.r32(a) if a + 4 <= len(m.ram) else
                         (m.vram32(a & 0x01FFFFFF)
                          if 0x04000000 <= a < 0x04400000 else 0))
        self._vfpu_write(sz, vt, lanes, respect_mask=False)
        return

    def _vfpu_lvlvr(self, op):
        vt = ((op >> 16) & 31) | ((op & 1) << 5)
        rs = (op >> 21) & 31
        imm = _s16(op & 0xFFFC)
        addr = (self.r[rs] + imm) & 0xFFFFFFFF
        m = self.m
        lanes = self._vfpu_read(4, vt)
        off = (addr >> 2) & 3
        for i in range(off + 1):
            a = (addr - 4 * i) & 0xFFFFFFFF
            lanes[3 - i] = m.r32(a) if a + 4 <= len(m.ram) else 0
        self._vfpu_write(4, vt, lanes, respect_mask=False)

    def _vfpu_sv(self, op):
        sz = 1 if (op >> 26) == 0x3A else 4
        vt = ((op >> 16) & 31) | ((op & 3) << 5) if sz == 1 else \
            ((op >> 16) & 31) | ((op & 1) << 5)
        rs = (op >> 21) & 31
        imm = _s16(op & 0xFFFC)
        addr = (self.r[rs] + imm) & 0xFFFFFFFF
        m = self.m
        lanes = self._vfpu_read(sz, vt)
        for i in range(sz):
            a = (addr + 4 * i) & 0xFFFFFFFF
            if a + 4 <= len(m.ram):
                m.ram[a:a + 4] = struct.pack("<I", lanes[i] & 0xFFFFFFFF)
            elif 0x04000000 <= a < 0x04400000:
                vo = a & 0x01FFFFFF
                if vo + 4 <= len(m.vram):
                    m.vram[vo:vo + 4] = struct.pack("<I", lanes[i] & 0xFFFFFFFF)

    def _vfpu_svlvr(self, op):
        vt = ((op >> 16) & 31) | ((op & 1) << 5)
        rs = (op >> 21) & 31
        imm = _s16(op & 0xFFFC)
        addr = (self.r[rs] + imm) & 0xFFFFFFFF
        m = self.m
        lanes = self._vfpu_read(4, vt)
        off = (addr >> 2) & 3
        rng = range(off + 1) if (op & 2) == 0 else range(4 - off)
        for i in rng:
            a = ((addr - 4 * i) if (op & 2) == 0 else (addr + 4 * i)) & 0xFFFFFFFF
            lane = lanes[3 - i] if (op & 2) == 0 else lanes[i]
            if a + 4 <= len(m.ram):
                m.ram[a:a + 4] = struct.pack("<I", lane & 0xFFFFFFFF)
            elif 0x04000000 <= a < 0x04400000:
                vo = a & 0x01FFFFFF
                if vo + 4 <= len(m.vram):
                    m.vram[vo:vo + 4] = struct.pack("<I", lane & 0xFFFFFFFF)

    def _vfpu_matrix(self, op):
        top = op >> 26
        rs = (op >> 21) & 31
        C = self.vfpu_ctrl
        vd, vs, vt = op & 0x7F, (op >> 8) & 0x7F, (op >> 16) & 0x7F
        if top == 0x3C and rs == 0b11100:  # matrix init / vmmov
            kind = (op >> 16) & 15
            msz = _vfpu_msize(op)
            side = msz
            dregs = _vfpu_mregs(vd, msz)
            sregs = _vfpu_mregs(vs, msz)
            V = self.v
            if kind == 0:   # vmmov
                lanes = [V[i] for i in sregs]
                off = (side - 1) * 4
                last = _vfpu_prefix_st(C[0], lanes[off:off + 4], 4)
                lanes[off:off + 4] = _vfpu_prefix_d(C[2], last, 4)
                for i, r in enumerate(dregs):
                    V[r] = lanes[i] & 0xFFFFFFFF
            else:
                for i, r in enumerate(dregs):
                    row = i // 4
                    colx = i % 4
                    if kind == 3:    # vmidt
                        V[r] = _vbits(1.0 if row == colx else 0.0)
                    elif kind == 6:  # vmzero
                        V[r] = 0
                    else:            # vmone
                        V[r] = _vbits(1.0)
            self._vfpu_eat()
            return
        msz = _vfpu_msize(op)
        side = msz
        if rs <= 3:      # vmmul
            s = [self.v[i] for i in _vfpu_mregs(vs, msz)]
            t = [self.v[i] for i in _vfpu_mregs(vt, msz)]
            d = [0] * (side * side)
            for a in range(side):
                for b in range(side):
                    if a == side - 1 and b == side - 1:
                        srow = _vfpu_prefix_st(C[0], s[b * 4:b * 4 + 4], 4)
                        trow = _vfpu_prefix_st(C[1], t[a * 4:a * 4 + 4], 4)
                    else:
                        srow = s[b * 4:b * 4 + 4]
                        trow = t[a * 4:a * 4 + 4]
                    d[a * 4 + b] = _vfpu_dot_result(
                        _fsum([_fmul(_vf32(srow[i]), _vf32(trow[i]))
                               for i in range(4)]))
            lastmask = (C[2] & 0x100) << (side - 1)
            lastsat = (C[2] & 3) << (side + side - 2)
            C[2] = lastmask | lastsat
            dregs = _vfpu_mregs(vd, msz)
            V = self.v
            for i, r in enumerate(dregs):
                V[r] = d[i] & 0xFFFFFFFF
            self._vfpu_eat()
            return
        if 4 <= rs <= 15:  # vtfm2/3/4 (rs 4-7 -> 2x3? no: ins = 1/2/3 rows)
            ins = 1 + ((rs - 4) >> 2) if rs >= 4 else 1
            sz = ins
            t = self._vfpu_read(sz, vt)
            t2 = []
            for i in range(4):
                if i < sz:
                    t2.append(t[i])
                elif i == ins:
                    t2.append(_vbits(1.0))
                else:
                    t2.append(0)
            m = [self.v[i] for i in _vfpu_mregs(vs, ins + 1)]  # (ins+1)^2 matrix
            lanes = []
            for i in range(ins):
                v = _fsum([_fmul(_vf32(m[i * 4 + k]), _vf32(t2[k]))
                           for k in range(4)])
                lanes.append(_vfpu_dot_result(v))
            # final row: S/T prefixes apply; T lanes >= n are forced to the
            # 0.0 constant (PPSSPP Int_Vtfm tprefixRemove/Add semantics)
            srow = _vfpu_prefix_st(C[0], m[ins * 4:ins * 4 + 4], 4)
            n = ins + 1
            tpfx = C[1]
            for i in range(n, 4):
                tpfx &= ~(3 << (i * 2))       # swizzle -> 0 (constant 0.0)
                tpfx |= (1 << (12 + i))       # constant bit
            tw = _vfpu_prefix_st(tpfx, self._vfpu_read(4, vt), 4)
            lanes.append(_vfpu_dot_result(
                _fsum([_fmul(_vf32(srow[k]), _vf32(tw[k])) for k in range(4)])))
            # D prefix applies to the last lane only
            lastmask = (C[2] & 0x100) << ins
            lastsat = (C[2] & 3) << (ins + ins)
            C[2] = lastmask | lastsat
            self._vfpu_write(ins + 1, vd, self._vfpu_apply_d(lanes, ins + 1))
            self._vfpu_eat()
            return
        if 16 <= rs <= 19:  # vmscl
            m = [self.v[i] for i in _vfpu_mregs(vs, msz)]
            tv = self._vfpu_read(1, vt)
            tlane = (vt >> 5) & 3
            t = [tv[0]] * 4
            t = _vfpu_prefix_st(_vfpu_rewrite(C[1], 0xFFFFFF, [tlane] * 4),
                                [tv[tlane]] * 4, 4)
            d = [_vbits(_fmul(_vf32(m[a * 4 + b]), _vf32(t[b % 4])))
                 for a in range(side) for b in range(side)]
            dregs = _vfpu_mregs(vd, msz)
            V = self.v
            for i, r in enumerate(dregs):
                V[r] = d[i] & 0xFFFFFFFF
            self._vfpu_eat()
            return
        if 20 <= rs <= 23:  # vcrsp.t / vqmul.q
            sz = 3 if msz == 3 else (4 if msz == 4 else 2)
            s = self._vfpu_read(sz, vs)
            t = self._vfpu_read(sz, vt)
            lanes = [0] * 4
            if sz == 3:    # vcrsp.t: cross product
                lanes[0] = _vfpu_dot_result(_fsub(
                    _fmul(_vf32(s[1]), _vf32(t[2])), _fmul(_vf32(s[2]), _vf32(t[1]))))
                lanes[1] = _vfpu_dot_result(_fsub(
                    _fmul(_vf32(s[2]), _vf32(t[0])), _fmul(_vf32(s[0]), _vf32(t[2]))))
                lanes[2] = _vfpu_dot_result(_fsub(
                    _fmul(_vf32(s[0]), _vf32(t[1])), _fmul(_vf32(s[1]), _vf32(t[0]))))
            elif sz == 4:  # vqmul.q: quaternion product
                lanes[0] = _vfpu_dot_result(_fsum([
                    _fmul(_vf32(s[0]), _vf32(t[3])), _fmul(_vf32(s[1]), _vf32(t[2])),
                    _fmul(-_vf32(s[2]), _vf32(t[1])), _fmul(_vf32(s[3]), _vf32(t[0]))]))
                lanes[1] = _vfpu_dot_result(_fsum([
                    _fmul(-_vf32(s[0]), _vf32(t[2])), _fmul(_vf32(s[1]), _vf32(t[3])),
                    _fmul(_vf32(s[2]), _vf32(t[0])), _fmul(_vf32(s[3]), _vf32(t[1]))]))
                lanes[2] = _vfpu_dot_result(_fsum([
                    _fmul(_vf32(s[0]), _vf32(t[1])), _fmul(-_vf32(s[1]), _vf32(t[0])),
                    _fmul(_vf32(s[2]), _vf32(t[3])), _fmul(_vf32(s[3]), _vf32(t[2]))]))
                lanes[3] = _vfpu_dot_result(_fsum([
                    _fmul(_vf32(s[3]), _vf32(t[3])), _fmul(-_vf32(s[0]), _vf32(t[0])),
                    _fmul(-_vf32(s[1]), _vf32(t[1])), _fmul(-_vf32(s[2]), _vf32(t[2]))]))
            self._vfpu_write(sz, vd, self._vfpu_apply_d(lanes[:sz], sz))
            self._vfpu_eat()
            return
        if rs == 29:       # vrot
            imm = (op >> 16) & 31
            negsin = (imm & 0x10) != 0
            sin_lane = (imm >> 2) & 3
            cos_lane = imm & 3
            sv = self._vfpu_read(1, vs)
            ang = _vf32(sv[0])
            sine, cosine = _vfpu_sincos(ang)
            if negsin:
                sine = -sine
            lanes = [0] * 4
            for i in range(4):
                lanes[i] = _vbits(sine)
            lanes[cos_lane] = _vbits(cosine)
            # D prefix applies except on the cosine lane
            keep = self.vfpu_ctrl[2]
            keep &= ~(3 << (cos_lane * 2)) & 0xFFFFF
            keep &= ~(1 << (8 + cos_lane)) & 0xFFFFF
            self.vfpu_ctrl[2] = keep
            self._vfpu_write(4, vd, self._vfpu_apply_d(lanes, 4))
            self._vfpu_eat()
            return
        self._vfpu_eat()


# ----------------------------------------------------------- disassembler ---
def disasm_line(word, pc):
    op = word >> 26
    rs = (word >> 21) & 31
    rt = (word >> 16) & 31
    rd = (word >> 11) & 31
    sh = (word >> 6) & 31
    fn = word & 63
    imm = word & 0xFFFF
    simm = imm - 0x10000 if imm & 0x8000 else imm
    tgt = (pc + 4 + (simm << 2)) & 0xFFFFFFFF
    N = REG_NAMES
    if word == 0:
        return "nop"
    if op == 0:
        if fn == 0:
            return "sll {}, {}, {}".format(N[rd], N[rt], sh)
        if fn == 2:
            return "srl {}, {}, {}".format(N[rd], N[rt], sh)
        if fn == 3:
            return "sra {}, {}, {}".format(N[rd], N[rt], sh)
        if fn == 4:
            return "sllv {}, {}, {}".format(N[rd], N[rt], N[rs])
        if fn == 6:
            return "srlv {}, {}, {}".format(N[rd], N[rt], N[rs])
        if fn == 7:
            return "srav {}, {}, {}".format(N[rd], N[rt], N[rs])
        if fn == 8:
            return "jr {}".format(N[rs])
        if fn == 9:
            return "jalr {}, {}".format(N[rd if rd else 31], N[rs])
        if fn == 12:
            return "syscall"
        if fn == 13:
            return "break"
        if fn == 16:
            return "mfhi {}".format(N[rd])
        if fn == 17:
            return "mthi {}".format(N[rs])
        if fn == 18:
            return "mflo {}".format(N[rd])
        if fn == 19:
            return "mtlo {}".format(N[rs])
        if fn == 24:
            return "mult {}, {}".format(N[rs], N[rt])
        if fn == 25:
            return "multu {}, {}".format(N[rs], N[rt])
        if fn == 26:
            return "div {}, {}".format(N[rs], N[rt])
        if fn == 27:
            return "divu {}, {}".format(N[rs], N[rt])
        three = {
            32: "add", 33: "addu", 34: "sub", 35: "subu", 36: "and", 37: "or",
            38: "xor", 39: "nor", 42: "slt", 43: "sltu",
        }
        if fn in three:
            return "{} {}, {}, {}".format(three[fn], N[rd], N[rs], N[rt])
        if fn == 10:
            return "movz {}, {}, {}".format(N[rd], N[rs], N[rt])
        if fn == 11:
            return "movn {}, {}, {}".format(N[rd], N[rs], N[rt])
        return ".word 0x%08X" % word
    if op == 1:
        names = {0: "bltz", 1: "bgez", 16: "bltzal", 17: "bgezal"}
        if rt in names:
            return "{}, {}, 0x{:08X}".format(names[rt], N[rs], tgt)
        return ".word 0x%08X" % word
    if op == 2:
        return "j 0x{:08X}".format(((pc + 4) & 0xF0000000) | ((word & 0x03FFFFFF) << 2))
    if op == 3:
        return "jal 0x{:08X}".format(((pc + 4) & 0xF0000000) | ((word & 0x03FFFFFF) << 2))
    if op in (4, 5):
        return "{}, {}, {}, 0x{:08X}".format("beq" if op == 4 else "bne", N[rs], N[rt], tgt)
    if op == 6:
        return "blez {}, 0x{:08X}".format(N[rs], tgt)
    if op == 7:
        return "bgtz {}, 0x{:08X}".format(N[rs], tgt)
    if op in (8, 9, 10, 11):
        return "{}, {}, {}".format(
            {8: "addi", 9: "addiu", 10: "slti", 11: "sltiu"}[op], N[rt], N[rs]
        ) + " ({})".format(simm)
    if op == 12:
        return "andi {}, {}, 0x{:04X}".format(N[rt], N[rs], imm)
    if op == 13:
        return "ori {}, {}, 0x{:04X}".format(N[rt], N[rs], imm)
    if op == 14:
        return "xori {}, {}, 0x{:04X}".format(N[rt], N[rs], imm)
    if op == 15:
        return "lui {}, 0x{:04X}".format(N[rt], imm)
    if op == 28:
        if fn == 2:
            return "mul {}, {}, {}".format(N[rd], N[rs], N[rt])
        if fn in (0, 1, 4, 5):
            return "{} {}, {}".format(
                {0: "madd", 1: "maddu", 4: "msub", 5: "msubu"}[fn], N[rs], N[rt]
            )
        if fn == 32:
            return "clz {}, {}".format(N[rd], N[rs])
        if fn == 33:
            return "clo {}, {}".format(N[rd], N[rs])
    if op == 31 and fn == 32:
        if sh == 16:
            return "seb {}, {}".format(N[rd], N[rt])
        if sh == 24:
            return "seh {}, {}".format(N[rd], N[rt])
        if sh == 2:
            return "wsbh {}, {}".format(N[rd], N[rt])
    mem_ops = {
        32: "lb", 33: "lh", 34: "lwl", 35: "lw", 36: "lbu", 37: "lhu", 38: "lwr",
        40: "sb", 41: "sh", 42: "swl", 43: "sw", 46: "swr",
    }
    if op in mem_ops:
        return "{} {}, {}({})".format(mem_ops[op], N[rt], simm, N[rs])
    if op in _VFPU_OPCODES:  # minimal VFPU disassembly for trace mode
        names = {24: "vadd/vsub/vsbn/vdiv", 25: "vmul/vdot/vscl/vhdp/vcrs",
                 27: "vcmp/vmin/vmax/vsge/vslt", 18: "cop2 (mfv/mtv/bc2)",
                 50: "lv.s", 52: "vfpu 0x34", 53: "lvl/lvr.q", 54: "lv.q",
                 55: "vpfx/viim/vfim", 58: "sv.s", 60: "vfpu matrix",
                 61: "svl/svr.q", 62: "sv.q"}
        return "{} ({:#x})".format(names.get(op, "vfpu"), word)
    return ".word 0x%08X" % word


# ------------------------------------------------------------- assembler ----
class Asm:
    """Tiny two-pass assembler with labels - used to hand-assemble the demo
    ROMs that run on the CPU core. Every demo IS real MIPS machine code."""

    def __init__(self, base=LOAD_BASE):
        self.base = base
        self.items = []
        self.labels = {}

    def _size(self, it):
        return len(it[1]) if it[0] == "d" else {"b": 4, "j": 4, "la": 8}[it[0]]

    def _addr(self):
        a = self.base
        for it in self.items:
            a += self._size(it)
        return a

    def label(self, name):
        self.labels[name] = self._addr()

    def align(self, n=4):
        while self._addr() % n:
            self.items.append(("d", b"\x00"))

    def raw(self, b):
        self.items.append(("d", bytes(b)))

    def word(self, v):
        self.items.append(("d", struct.pack("<I", v & 0xFFFFFFFF)))

    def half(self, v):
        self.items.append(("d", struct.pack("<H", v & 0xFFFF)))

    def ins(self, *words):
        for w in words:
            self.items.append(("d", struct.pack("<I", w & 0xFFFFFFFF)))

    def b(self, mk, label):
        self.items.append(("b", mk, label))

    def jmp(self, mk, label):
        self.items.append(("j", mk, label))

    def la_label(self, rt, label):
        self.items.append(("la", rt, label))

    def build(self):
        code = bytearray()
        fix = []
        for it in self.items:
            sz = self._size(it)
            if it[0] == "d":
                code += it[1]
            else:
                fix.append((len(code), it))
                code += b"\x00" * sz
        for off, it in fix:
            kind = it[0]
            if kind == "b":
                label = it[2]
                if label not in self.labels:
                    raise IsoError("undefined label: " + label)
                target = self.labels[label]
                imm = ((target - (self.base + off + 4)) >> 2) & 0xFFFF
                code[off : off + 4] = struct.pack("<I", it[1](imm) & 0xFFFFFFFF)
            elif kind == "j":
                label = it[2]
                if label not in self.labels:
                    raise IsoError("undefined label: " + label)
                code[off : off + 4] = struct.pack("<I", it[1](self.labels[label]) & 0xFFFFFFFF)
            elif kind == "la":
                rt, label = it[1], it[2]
                if label not in self.labels:
                    raise IsoError("undefined label: " + label)
                target = self.labels[label]
                hi = (target >> 16) & 0xFFFF
                lo = target & 0xFFFF
                if lo & 0x8000:
                    w1, w2 = lui(rt, (hi + 1) & 0xFFFF), addiu(rt, rt, lo - 0x10000)
                else:
                    w1, w2 = lui(rt, hi), ori(rt, rt, lo)
                code[off : off + 4] = struct.pack("<I", w1)
                code[off + 4 : off + 8] = struct.pack("<I", w2)
        return bytes(code)


def enc_r(rs, rt, rd, sh, fn):
    return (rs << 21) | (rt << 16) | (rd << 11) | (sh << 6) | fn


def enc_i(op, rs, rt, imm):
    return (op << 26) | (rs << 21) | (rt << 16) | (imm & 0xFFFF)


def enc_j(op, addr):
    return (op << 26) | ((addr >> 2) & 0x03FFFFFF)


def sll(rd, rt, sh): return enc_r(0, rt, rd, sh, 0)
def srl(rd, rt, sh): return enc_r(0, rt, rd, sh, 2)
def sra(rd, rt, sh): return enc_r(0, rt, rd, sh, 3)
def jr(rs): return enc_r(rs, 0, 0, 0, 8)
def syscall(): return enc_r(0, 0, 0, 0, 12)
def mflo(rd): return enc_r(0, 0, rd, 0, 18)
def multu(rs, rt): return enc_r(rs, rt, 0, 0, 25)
def divu(rs, rt): return enc_r(rs, rt, 0, 0, 27)
def addu(rd, rs, rt): return enc_r(rs, rt, rd, 0, 33)
def subu(rd, rs, rt): return enc_r(rs, rt, rd, 0, 35)
def slt(rd, rs, rt): return enc_r(rs, rt, rd, 0, 42)
def sltu(rd, rs, rt): return enc_r(rs, rt, rd, 0, 43)
def mul(rd, rs, rt): return (0x1C << 26) | (rs << 21) | (rt << 16) | (rd << 11) | 2
def addiu(rt, rs, imm): return enc_i(9, rs, rt, imm)
def slti(rt, rs, imm): return enc_i(10, rs, rt, imm)
def andi(rt, rs, imm): return enc_i(12, rs, rt, imm)
def ori(rt, rs, imm): return enc_i(13, rs, rt, imm)
def xori(rt, rs, imm): return enc_i(14, rs, rt, imm)
def lui(rt, imm): return enc_i(15, 0, rt, imm)
def lw(rt, off, base): return enc_i(35, base, rt, off)
def sw(rt, off, base): return enc_i(43, base, rt, off)
def lhu(rt, off, base): return enc_i(37, base, rt, off)
def sh_(rt, off, base): return enc_i(41, base, rt, off)
def madd(rs, rt): return (0x1C << 26) | (rs << 21) | (rt << 16) | 0
def maddu(rs, rt): return (0x1C << 26) | (rs << 21) | (rt << 16) | 1
def msub(rs, rt): return (0x1C << 26) | (rs << 21) | (rt << 16) | 4
def msubu(rs, rt): return (0x1C << 26) | (rs << 21) | (rt << 16) | 5
def clz(rd, rs): return (0x1C << 26) | (rs << 21) | (rd << 16) | (rd << 11) | 32
def clo(rd, rs): return (0x1C << 26) | (rs << 21) | (rd << 16) | (rd << 11) | 33


def _bshfl(rd, rt, sa):
    """SPECIAL3 BSHFL group (Allegrex MIPS32r2): sa picks seb/seh/wsbh."""
    return (31 << 26) | (rt << 16) | (rd << 11) | (sa << 6) | 32


def seb(rd, rt): return _bshfl(rd, rt, 16)
def seh(rd, rt): return _bshfl(rd, rt, 24)
def wsbh(rd, rt): return _bshfl(rd, rt, 2)


def la(rt, addr):
    """lui + addiu/ori pair that loads any 32-bit constant exactly."""
    hi = (addr >> 16) & 0xFFFF
    lo = addr & 0xFFFF
    if lo & 0x8000:
        return [lui(rt, (hi + 1) & 0xFFFF), addiu(rt, rt, lo - 0x10000)]
    return [lui(rt, hi), ori(rt, rt, lo)]


def beq(rs, rt): return lambda imm: enc_i(4, rs, rt, imm)
def bne(rs, rt): return lambda imm: enc_i(5, rs, rt, imm)
def blez(rs): return lambda imm: enc_i(6, rs, 0, imm)
def bgtz(rs): return lambda imm: enc_i(7, rs, 0, imm)
def bltz(rs): return lambda imm: enc_i(1, rs, 0, imm)
def bgez(rs): return lambda imm: enc_i(1, rs, 1, imm)
def j_to(): return lambda t: enc_j(2, t)
def jal_to(): return lambda t: enc_j(3, t)


# ------------------------------------------------------------- demo ROMs ----
def _demo_header(a, w, h, fps, input_addr):
    a.raw(b"\x00" * 32)  # placeholder - patched with real values after build


def _finish_demo(a, code, name, w, h, fps, input_addr, data_label=None):
    """Assemble the real 32-byte header now that all labels are known:
    magic, width, height, fps, entry, input address, data address."""
    entry = a.labels["start"] - LOAD_BASE
    data_addr = (a.labels[data_label] - LOAD_BASE) if data_label else 0
    header = struct.pack(
        "<8sHHHIII", b"PZEX1\x00\x00\x00", w, h, fps, entry, input_addr, data_addr
    )
    header += b"\x00" * (32 - len(header))  # header is exactly 32 bytes
    code = header + code[32:]
    return {
        "width": w,
        "height": h,
        "fps": fps,
        "entry": entry,
        "input_addr": input_addr,
        "data_addr": data_addr,
        "name": name,
    }, code


def _demo_starfield():
    a = Asm(LOAD_BASE)
    _demo_header(a, DEMO_WIDTH, DEMO_HEIGHT, 60, 0)
    R = REG
    a.label("start")
    a.ins(*la(R["s0"], VRAM_BASE))
    a.la_label(R["s1"], "stars")
    a.ins(addiu(R["s2"], 0, 60))   # star count
    a.ins(addiu(R["s4"], 0, DEMO_WIDTH))
    a.label("frame")
    # clear VRAM: 120*68 px * 2 bytes = 4080 u32 stores
    a.ins(addu(R["t0"], R["s0"], 0))
    a.ins(addiu(R["t1"], 0, 4080))
    a.label("clear")
    a.ins(sw(0, 0, R["t0"]))
    a.ins(addiu(R["t0"], R["t0"], 4))
    a.ins(addiu(R["t1"], R["t1"], -1))
    a.b(bne(R["t1"], 0), "clear")
    a.ins(sll(0, 0, 0))
    # star loop
    a.ins(addu(R["t2"], R["s1"], 0))
    a.ins(addu(R["s3"], R["s2"], 0))
    a.label("star_loop")
    a.ins(lhu(R["t4"], 0, R["t2"]))   # x
    a.ins(lhu(R["t5"], 2, R["t2"]))   # y
    a.ins(lhu(R["t6"], 4, R["t2"]))   # speed
    a.ins(addu(R["t4"], R["t4"], R["t6"]))
    a.ins(slti(R["t7"], R["t4"], DEMO_WIDTH))
    a.b(bne(R["t7"], 0), "star_ok")
    a.ins(sll(0, 0, 0))
    a.ins(addiu(R["t4"], R["t4"], -DEMO_WIDTH))
    a.label("star_ok")
    a.ins(sh_(R["t4"], 0, R["t2"]))
    # color by speed layer
    a.ins(addiu(R["t7"], 0, 1))
    a.b(beq(R["t6"], R["t7"]), "use_dim")
    a.ins(sll(0, 0, 0))
    a.ins(addiu(R["t7"], 0, 2))
    a.b(beq(R["t6"], R["t7"]), "use_mid")
    a.ins(sll(0, 0, 0))
    a.ins(ori(R["t0"], 0, 0xFFFF))
    a.jmp(j_to(), "star_plot")
    a.ins(sll(0, 0, 0))
    a.label("use_dim")
    a.ins(ori(R["t0"], 0, 0x79F1))
    a.jmp(j_to(), "star_plot")
    a.ins(sll(0, 0, 0))
    a.label("use_mid")
    a.ins(ori(R["t0"], 0, 0xB2FB))
    a.label("star_plot")
    a.ins(mul(R["t3"], R["t5"], R["s4"]))
    a.ins(addu(R["t3"], R["t3"], R["t4"]))
    a.ins(sll(R["t3"], R["t3"], 1))
    a.ins(addu(R["t3"], R["t3"], R["s0"]))
    a.ins(sh_(R["t0"], 0, R["t3"]))
    a.ins(addiu(R["t2"], R["t2"], 6))
    a.ins(addiu(R["s3"], R["s3"], -1))
    a.b(bne(R["s3"], 0), "star_loop")
    a.ins(sll(0, 0, 0))
    a.ins(addiu(R["v0"], 0, 60))
    a.ins(syscall())
    a.jmp(j_to(), "frame")
    a.ins(sll(0, 0, 0))
    # data: 60 stars, (x, y, speed) - pseudo-random, baked in at build time
    import random

    rng = random.Random(20480227)
    a.align(4)
    a.label("stars")
    for _ in range(60):
        a.half(rng.randrange(0, DEMO_WIDTH))
        a.half(rng.randrange(0, DEMO_HEIGHT))
        a.half(rng.choice((1, 1, 2, 2, 3)))
    code = a.build()
    return _finish_demo(a, code, "starfield", DEMO_WIDTH, DEMO_HEIGHT, 60, 0, "stars")


def _demo_pong():
    a = Asm(LOAD_BASE)
    _demo_header(a, DEMO_WIDTH, DEMO_HEIGHT, 60, INPUT_ADDR)
    R = REG
    S = 0x00000E00  # state block
    a.label("start")
    a.ins(*la(R["s0"], VRAM_BASE))
    a.ins(*la(R["s1"], S))
    a.ins(*la(R["s2"], INPUT_ADDR))
    a.ins(addiu(R["s4"], 0, DEMO_WIDTH))
    a.ins(addiu(R["s5"], 0, DEMO_HEIGHT))
    a.jmp(j_to(), "frame")
    a.ins(sll(0, 0, 0))

    # ---- plot subroutine: a0=x a1=y a2=rgb565 (clobbers t9 only)
    a.label("plot")
    a.ins(mul(R["t9"], R["a1"], R["s4"]))
    a.ins(addu(R["t9"], R["t9"], R["a0"]))
    a.ins(sll(R["t9"], R["t9"], 1))
    a.ins(addu(R["t9"], R["t9"], R["s0"]))
    a.ins(sh_(R["a2"], 0, R["t9"]))
    a.ins(jr(R["ra"]))
    a.ins(sll(0, 0, 0))

    a.label("frame")
    # tick++
    a.ins(lw(R["t0"], 32, R["s1"]))
    a.ins(addiu(R["t0"], R["t0"], 1))
    a.ins(sw(R["t0"], 32, R["s1"]))
    # first frame: init state
    a.ins(addiu(R["t1"], 0, 1))
    a.b(beq(R["t0"], R["t1"]), "do_init")
    a.ins(sll(0, 0, 0))
    # ---- move ball
    a.ins(lw(R["t1"], 0, R["s1"]))    # x
    a.ins(lw(R["t4"], 8, R["s1"]))    # vx
    a.ins(addu(R["t1"], R["t1"], R["t4"]))
    a.ins(lw(R["t2"], 4, R["s1"]))    # y
    a.ins(lw(R["t3"], 12, R["s1"]))   # vy
    a.ins(addu(R["t2"], R["t2"], R["t3"]))
    # top / bottom bounce
    a.b(bltz(R["t2"]), "bounce_top")
    a.ins(sll(0, 0, 0))
    a.ins(slti(R["t4"], R["t2"], DEMO_HEIGHT))
    a.b(beq(R["t4"], 0), "bounce_bottom")
    a.ins(sll(0, 0, 0))
    a.jmp(j_to(), "collide_left")
    a.ins(sll(0, 0, 0))
    a.label("bounce_top")
    a.ins(addiu(R["t2"], 0, 0))
    a.ins(addiu(R["t3"], 0, 1))
    a.jmp(j_to(), "collide_left")
    a.ins(sll(0, 0, 0))
    a.label("bounce_bottom")
    a.ins(addiu(R["t2"], 0, DEMO_HEIGHT - 1))
    a.ins(addiu(R["t3"], 0, -1))
    # ---- left paddle: vx<0 and x<=4 and |y-padL|<=3
    a.label("collide_left")
    a.ins(lw(R["t4"], 8, R["s1"]))
    a.b(bgez(R["t4"]), "chk_right")
    a.ins(sll(0, 0, 0))
    a.ins(slti(R["t5"], R["t1"], 5))
    a.b(beq(R["t5"], 0), "chk_right")
    a.ins(sll(0, 0, 0))
    a.ins(lw(R["t6"], 16, R["s1"]))
    a.ins(subu(R["t7"], R["t2"], R["t6"]))
    a.b(bltz(R["t7"]), "abs_l")
    a.ins(sll(0, 0, 0))
    a.jmp(j_to(), "abs_l_done")
    a.ins(sll(0, 0, 0))
    a.label("abs_l")
    a.ins(subu(R["t7"], 0, R["t7"]))
    a.label("abs_l_done")
    a.ins(slti(R["t8"], R["t7"], 4))
    a.b(beq(R["t8"], 0), "chk_right")
    a.ins(sll(0, 0, 0))
    a.ins(addiu(R["t4"], 0, 1))
    a.ins(addiu(R["t1"], 0, 5))
    # ---- right paddle: vx>0 and x>=W-5 and |y-padR|<=3
    a.label("chk_right")
    a.ins(addiu(R["t5"], 0, 1))
    a.b(bne(R["t4"], R["t5"]), "chk_score")
    a.ins(sll(0, 0, 0))
    a.ins(slti(R["t5"], R["t1"], DEMO_WIDTH - 5))
    a.b(bne(R["t5"], 0), "chk_score")
    a.ins(sll(0, 0, 0))
    a.ins(lw(R["t6"], 20, R["s1"]))
    a.ins(subu(R["t7"], R["t2"], R["t6"]))
    a.b(bltz(R["t7"]), "abs_r")
    a.ins(sll(0, 0, 0))
    a.jmp(j_to(), "abs_r_done")
    a.ins(sll(0, 0, 0))
    a.label("abs_r")
    a.ins(subu(R["t7"], 0, R["t7"]))
    a.label("abs_r_done")
    a.ins(slti(R["t8"], R["t7"], 4))
    a.b(beq(R["t8"], 0), "chk_score")
    a.ins(sll(0, 0, 0))
    a.ins(addiu(R["t4"], 0, -1))
    a.ins(addiu(R["t1"], 0, DEMO_WIDTH - 6))
    # ---- scoring
    a.label("chk_score")
    a.b(bltz(R["t1"]), "score_r")
    a.ins(sll(0, 0, 0))
    a.ins(slti(R["t5"], R["t1"], DEMO_WIDTH))
    a.b(beq(R["t5"], 0), "score_l")
    a.ins(sll(0, 0, 0))
    a.jmp(j_to(), "store_ball")
    a.ins(sll(0, 0, 0))
    a.label("score_r")
    a.ins(lw(R["t6"], 28, R["s1"]))
    a.ins(addiu(R["t6"], R["t6"], 1))
    a.ins(sw(R["t6"], 28, R["s1"]))
    a.jmp(j_to(), "reset_ball")
    a.ins(sll(0, 0, 0))
    a.label("score_l")
    a.ins(lw(R["t6"], 24, R["s1"]))
    a.ins(addiu(R["t6"], R["t6"], 1))
    a.ins(sw(R["t6"], 24, R["s1"]))
    a.label("reset_ball")
    a.ins(addiu(R["t1"], 0, DEMO_WIDTH // 2))
    a.ins(addiu(R["t2"], 0, DEMO_HEIGHT // 2))
    a.ins(addiu(R["t3"], 0, 1))
    a.label("store_ball")
    a.ins(sw(R["t1"], 0, R["s1"]))
    a.ins(sw(R["t2"], 4, R["s1"]))
    a.ins(sw(R["t4"], 8, R["s1"]))
    a.ins(sw(R["t3"], 12, R["s1"]))
    # ---- player input: bit2 = up, bit3 = down
    a.ins(lw(R["t0"], 0, R["s2"]))
    a.ins(andi(R["t1"], R["t0"], 4))
    a.b(beq(R["t1"], 0), "no_up")
    a.ins(sll(0, 0, 0))
    a.ins(lw(R["t1"], 16, R["s1"]))
    a.ins(addiu(R["t1"], R["t1"], -1))
    a.ins(sw(R["t1"], 16, R["s1"]))
    a.label("no_up")
    a.ins(andi(R["t1"], R["t0"], 8))
    a.b(beq(R["t1"], 0), "no_down")
    a.ins(sll(0, 0, 0))
    a.ins(lw(R["t1"], 16, R["s1"]))
    a.ins(addiu(R["t1"], R["t1"], 1))
    a.ins(sw(R["t1"], 16, R["s1"]))
    a.label("no_down")
    # clamp padL to 0..H-6
    a.ins(lw(R["t1"], 16, R["s1"]))
    a.b(bltz(R["t1"]), "clamp_l_lo")
    a.ins(sll(0, 0, 0))
    a.ins(slti(R["t2"], R["t1"], DEMO_HEIGHT - 5))
    a.b(bne(R["t2"], 0), "clamp_l_done")
    a.ins(sll(0, 0, 0))
    a.ins(addiu(R["t1"], 0, DEMO_HEIGHT - 6))
    a.ins(sw(R["t1"], 16, R["s1"]))
    a.jmp(j_to(), "ai_tick")
    a.ins(sll(0, 0, 0))
    a.label("clamp_l_lo")
    a.ins(addiu(R["t1"], 0, 0))
    a.ins(sw(R["t1"], 16, R["s1"]))
    a.label("clamp_l_done")
    # ---- AI paddle: moves every other tick toward the ball
    a.label("ai_tick")
    a.ins(lw(R["t0"], 32, R["s1"]))
    a.ins(andi(R["t1"], R["t0"], 1))
    a.b(bne(R["t1"], 0), "draw")
    a.ins(sll(0, 0, 0))
    a.ins(lw(R["t2"], 4, R["s1"]))
    a.ins(lw(R["t3"], 20, R["s1"]))
    a.ins(subu(R["t4"], R["t2"], R["t3"]))
    a.ins(slti(R["t6"], R["t4"], 3))
    a.b(beq(R["t6"], 0), "ai_down")
    a.ins(sll(0, 0, 0))
    a.ins(slti(R["t6"], R["t4"], -2))
    a.b(bne(R["t6"], 0), "ai_up")
    a.ins(sll(0, 0, 0))
    a.jmp(j_to(), "clamp_r")
    a.ins(sll(0, 0, 0))
    a.label("ai_down")
    a.ins(lw(R["t3"], 20, R["s1"]))
    a.ins(addiu(R["t3"], R["t3"], 1))
    a.ins(sw(R["t3"], 20, R["s1"]))
    a.jmp(j_to(), "clamp_r")
    a.ins(sll(0, 0, 0))
    a.label("ai_up")
    a.ins(lw(R["t3"], 20, R["s1"]))
    a.ins(addiu(R["t3"], R["t3"], -1))
    a.ins(sw(R["t3"], 20, R["s1"]))
    a.label("clamp_r")
    a.ins(lw(R["t1"], 20, R["s1"]))
    a.b(bltz(R["t1"]), "clamp_r_lo")
    a.ins(sll(0, 0, 0))
    a.ins(slti(R["t2"], R["t1"], DEMO_HEIGHT - 5))
    a.b(bne(R["t2"], 0), "draw")
    a.ins(sll(0, 0, 0))
    a.ins(addiu(R["t1"], 0, DEMO_HEIGHT - 6))
    a.ins(sw(R["t1"], 20, R["s1"]))
    a.jmp(j_to(), "draw")
    a.ins(sll(0, 0, 0))
    a.label("clamp_r_lo")
    a.ins(addiu(R["t1"], 0, 0))
    a.ins(sw(R["t1"], 20, R["s1"]))
    # ---- draw
    a.label("draw")
    a.ins(addu(R["t0"], R["s0"], 0))
    a.ins(addiu(R["t1"], 0, 4080))
    a.label("clear")
    a.ins(sw(0, 0, R["t0"]))
    a.ins(addiu(R["t0"], R["t0"], 4))
    a.ins(addiu(R["t1"], R["t1"], -1))
    a.b(bne(R["t1"], 0), "clear")
    a.ins(sll(0, 0, 0))
    # net
    a.ins(addiu(R["a0"], 0, DEMO_WIDTH // 2))
    a.ins(addiu(R["a1"], 0, 0))
    a.ins(ori(R["a2"], 0, 0x632C))
    a.label("net_loop")
    a.jmp(jal_to(), "plot")
    a.ins(sll(0, 0, 0))
    a.ins(addiu(R["a1"], R["a1"], 4))
    a.ins(slti(R["t0"], R["a1"], DEMO_HEIGHT))
    a.b(bne(R["t0"], 0), "net_loop")
    a.ins(sll(0, 0, 0))
    # left paddle (x=2, 5 tall)
    a.ins(lw(R["t1"], 16, R["s1"]))
    a.ins(addiu(R["t2"], 0, 0))
    a.label("pl_loop")
    a.ins(addiu(R["a0"], 0, 2))
    a.ins(addu(R["a1"], R["t1"], R["t2"]))
    a.ins(ori(R["a2"], 0, 0xFFFF))
    a.jmp(jal_to(), "plot")
    a.ins(sll(0, 0, 0))
    a.ins(addiu(R["t2"], R["t2"], 1))
    a.ins(slti(R["t0"], R["t2"], 5))
    a.b(bne(R["t0"], 0), "pl_loop")
    a.ins(sll(0, 0, 0))
    # right paddle (x=W-3, 5 tall)
    a.ins(lw(R["t1"], 20, R["s1"]))
    a.ins(addiu(R["t2"], 0, 0))
    a.label("pr_loop")
    a.ins(addiu(R["a0"], 0, DEMO_WIDTH - 3))
    a.ins(addu(R["a1"], R["t1"], R["t2"]))
    a.ins(ori(R["a2"], 0, 0xFFFF))
    a.jmp(jal_to(), "plot")
    a.ins(sll(0, 0, 0))
    a.ins(addiu(R["t2"], R["t2"], 1))
    a.ins(slti(R["t0"], R["t2"], 5))
    a.b(bne(R["t0"], 0), "pr_loop")
    a.ins(sll(0, 0, 0))
    # ball
    a.ins(lw(R["a0"], 0, R["s1"]))
    a.ins(lw(R["a1"], 4, R["s1"]))
    a.ins(ori(R["a2"], 0, 0xFFE0))
    a.jmp(jal_to(), "plot")
    a.ins(sll(0, 0, 0))
    # score blocks (top edge): green left, red right
    a.ins(lw(R["t1"], 24, R["s1"]))
    a.ins(addiu(R["t2"], 0, 0))
    a.label("sl_loop")
    a.ins(slti(R["t0"], R["t2"], 10))
    a.b(beq(R["t0"], 0), "sl_done")
    a.ins(sll(0, 0, 0))
    a.ins(slt(R["t0"], R["t2"], R["t1"]))
    a.b(beq(R["t0"], 0), "sl_done")
    a.ins(sll(0, 0, 0))
    a.ins(addu(R["a0"], R["t2"], R["t2"]))
    a.ins(addiu(R["a0"], R["a0"], 4))
    a.ins(addiu(R["a1"], 0, 1))
    a.ins(ori(R["a2"], 0, 0x07E0))
    a.jmp(jal_to(), "plot")
    a.ins(sll(0, 0, 0))
    a.ins(addiu(R["t2"], R["t2"], 1))
    a.jmp(j_to(), "sl_loop")
    a.ins(sll(0, 0, 0))
    a.label("sl_done")
    a.ins(lw(R["t1"], 28, R["s1"]))
    a.ins(addiu(R["t2"], 0, 0))
    a.label("sr_loop")
    a.ins(slti(R["t0"], R["t2"], 10))
    a.b(beq(R["t0"], 0), "sr_done")
    a.ins(sll(0, 0, 0))
    a.ins(slt(R["t0"], R["t2"], R["t1"]))
    a.b(beq(R["t0"], 0), "sr_done")
    a.ins(sll(0, 0, 0))
    a.ins(addu(R["t3"], R["t2"], R["t2"]))
    a.ins(addiu(R["a0"], 0, DEMO_WIDTH - 4))
    a.ins(subu(R["a0"], R["a0"], R["t3"]))
    a.ins(addiu(R["a1"], 0, 1))
    a.ins(ori(R["a2"], 0, 0xF800))
    a.jmp(jal_to(), "plot")
    a.ins(sll(0, 0, 0))
    a.ins(addiu(R["t2"], R["t2"], 1))
    a.jmp(j_to(), "sr_loop")
    a.ins(sll(0, 0, 0))
    a.label("sr_done")
    # frame done
    a.ins(addiu(R["v0"], 0, 60))
    a.ins(syscall())
    a.jmp(j_to(), "frame")
    a.ins(sll(0, 0, 0))
    # init block
    a.label("do_init")
    a.ins(addiu(R["t1"], 0, DEMO_WIDTH // 2))
    a.ins(sw(R["t1"], 0, R["s1"]))
    a.ins(addiu(R["t1"], 0, DEMO_HEIGHT // 2))
    a.ins(sw(R["t1"], 4, R["s1"]))
    a.ins(addiu(R["t1"], 0, 1))
    a.ins(sw(R["t1"], 8, R["s1"]))
    a.ins(sw(R["t1"], 12, R["s1"]))
    a.ins(addiu(R["t1"], 0, DEMO_HEIGHT // 2 - 3))
    a.ins(sw(R["t1"], 16, R["s1"]))
    a.ins(sw(R["t1"], 20, R["s1"]))
    a.ins(sw(0, 24, R["s1"]))
    a.ins(sw(0, 28, R["s1"]))
    a.ins(addiu(R["v0"], 0, 60))  # init is its own display frame
    a.ins(syscall())
    a.jmp(j_to(), "frame")
    a.ins(sll(0, 0, 0))
    code = a.build()
    return _finish_demo(a, code, "pong", DEMO_WIDTH, DEMO_HEIGHT, 60, INPUT_ADDR)


def _demo_plasma():
    """Per-pixel plasma effect: a horizontal sine wave (A, rebuilt per frame
    into a scratch table) and a vertical one (B, one register load per row)
    sum into a 256-color palette index. Every pixel is real MIPS math - two
    LUT loads, an add, a mask, a palette load - all hand-assembled machine
    code, like the demoscene did it. The waves scroll at different speeds so
    the pattern keeps drifting."""
    import math

    a = Asm(LOAD_BASE)
    _demo_header(a, DEMO_WIDTH, DEMO_HEIGHT, 60, 0)
    R = REG
    a.label("start")
    a.ins(*la(R["s0"], VRAM_BASE))
    a.la_label(R["s1"], "lut")
    a.la_label(R["s2"], "pal")
    a.la_label(R["s5"], "atab")
    a.ins(addiu(R["s3"], 0, 0))          # t = frame counter
    a.ins(addiu(R["s4"], 0, DEMO_WIDTH))
    a.jmp(j_to(), "frame")
    a.ins(sll(0, 0, 0))

    a.label("frame")
    # rebuild the horizontal wave table: atab[x] = LUT[(x + t) & 255]
    a.ins(addiu(R["t8"], 0, 0))
    a.label("atab_loop")
    a.ins(sll(R["t0"], R["t8"], 1))          # 2x horizontal frequency
    a.ins(addu(R["t0"], R["t0"], R["s3"]))
    a.ins(andi(R["t0"], R["t0"], 255))
    a.ins(sll(R["t0"], R["t0"], 1))
    a.ins(addu(R["t0"], R["t0"], R["s1"]))
    a.ins(lhu(R["t0"], 0, R["t0"]))
    a.ins(sll(R["t1"], R["t8"], 1))
    a.ins(addu(R["t1"], R["t1"], R["s5"]))
    a.ins(sh_(R["t0"], 0, R["t1"]))      # atab[x] = value
    a.ins(addiu(R["t8"], R["t8"], 1))
    a.ins(slti(R["t2"], R["t8"], DEMO_WIDTH))
    a.b(bne(R["t2"], 0), "atab_loop")
    a.ins(sll(0, 0, 0))
    a.ins(addiu(R["s6"], 0, 0))          # y = 0
    a.label("y_loop")
    # t9 = LUT[(2*y + 2*t) & 255]  (vertical wave, one load per row)
    a.ins(sll(R["t1"], R["s3"], 1))
    a.ins(sll(R["t2"], R["s6"], 1))          # 2x vertical frequency
    a.ins(addu(R["t1"], R["t2"], R["t1"]))
    a.ins(andi(R["t1"], R["t1"], 255))
    a.ins(sll(R["t1"], R["t1"], 1))
    a.ins(addu(R["t1"], R["t1"], R["s1"]))
    a.ins(lhu(R["t9"], 0, R["t1"]))
    # s7 = VRAM + y*W*2
    a.ins(mul(R["s7"], R["s6"], R["s4"]))
    a.ins(sll(R["s7"], R["s7"], 1))
    a.ins(addu(R["s7"], R["s7"], R["s0"]))
    a.ins(addiu(R["t8"], 0, 0))          # x = 0
    a.label("px_loop")
    a.ins(sll(R["t2"], R["t8"], 1))
    a.ins(addu(R["t2"], R["t2"], R["s5"]))
    a.ins(lhu(R["t0"], 0, R["t2"]))      # A[x]
    a.ins(addu(R["t3"], R["t0"], R["t9"]))
    a.ins(andi(R["t3"], R["t3"], 255))
    a.ins(sll(R["t4"], R["t3"], 1))
    a.ins(addu(R["t4"], R["t4"], R["s2"]))
    a.ins(lhu(R["t6"], 0, R["t4"]))      # PAL[(A[x] + B[y]) & 255]
    a.ins(sh_(R["t6"], 0, R["s7"]))      # plot
    a.ins(addiu(R["s7"], R["s7"], 2))
    a.ins(addiu(R["t8"], R["t8"], 1))
    a.ins(slti(R["t5"], R["t8"], DEMO_WIDTH))
    a.b(bne(R["t5"], 0), "px_loop")
    a.ins(sll(0, 0, 0))
    a.ins(addiu(R["s6"], R["s6"], 1))
    a.ins(slti(R["t5"], R["s6"], DEMO_HEIGHT))
    a.b(bne(R["t5"], 0), "y_loop")
    a.ins(sll(0, 0, 0))
    a.ins(addiu(R["s3"], R["s3"], 1))
    a.ins(addiu(R["v0"], 0, 60))
    a.ins(syscall())
    a.jmp(j_to(), "frame")
    a.ins(sll(0, 0, 0))

    # data: 256-entry sine LUT (0..126), 256-entry plasma palette (RGB565),
    # and 120 halfwords of scratch for the per-frame horizontal wave
    a.align(4)
    a.label("lut")
    # amplitude 0..126: A+B spans the whole 256-entry palette with no extra
    # per-pixel shift - the spread is baked into the LUT itself
    for i in range(256):
        a.half(int(63 + 63.0 * math.sin(2 * math.pi * i / 256.0)))
    a.align(4)
    a.label("pal")
    for i in range(256):
        r = int(127.5 + 127.5 * math.sin(2 * math.pi * i / 255.0))
        g = int(127.5 + 127.5 * math.sin(2 * math.pi * i / 255.0 + 2.0944))
        b = int(127.5 + 127.5 * math.sin(2 * math.pi * i / 255.0 + 4.1888))
        a.half(((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3))
    a.align(4)
    a.label("atab")
    a.raw(b"\x00" * (DEMO_WIDTH * 2))
    code = a.build()
    return _finish_demo(a, code, "plasma", DEMO_WIDTH, DEMO_HEIGHT, 60, 0, "lut")


DEMO_NAMES = ("starfield", "pong", "plasma")


def build_demo(name):
    if name == "starfield":
        return _demo_starfield()
    if name == "pong":
        return _demo_pong()
    if name == "plasma":
        return _demo_plasma()
    raise IsoError("unknown demo '{}' (available: {})".format(name, ", ".join(DEMO_NAMES)))


# ------------------------------------------------------- frame pipeline -----
def vram_to_rows(mem, w=DEMO_WIDTH, h=DEMO_HEIGHT):
    """RGB565 VRAM -> rows of (r,g,b). This IS the emulator's video out."""
    rows = []
    va = 0
    v = mem.vram
    for _y in range(h):
        row = []
        for _x in range(w):
            px = v[va] | (v[va + 1] << 8)
            row.append(
                (
                    ((px >> 11) & 31) * 255 // 31,
                    ((px >> 5) & 63) * 255 // 63,
                    (px & 31) * 255 // 31,
                )
            )
            va += 2
        rows.append(row)
    return rows


# RGB565 -> RGB888 per-byte lookup tables. RGB565 stores little-endian pairs
# (v0, v1): red lives only in v1, blue only in v0, and green splits into two
# 3-bit fields that can be OR-ed back together plane-wise - so the whole
# 565->888 conversion runs as bytes.translate + one big-int OR, all C speed.
_RTAB = bytes(((i >> 3) * 255) // 31 for i in range(256))
_BTAB = bytes(((i & 31) * 255) // 31 for i in range(256))
_GA = bytes(((i >> 5) << 2) for i in range(256))
_GB = bytes((((i & 7) << 5) | ((i >> 1) & 3)) for i in range(256))
_ZTABS = {1: {i: chr(i) for i in range(256)}}


def _zoom_table(zoom):
    t = _ZTABS.get(zoom)
    if t is None:
        t = {i: chr(i) * zoom for i in range(256)}
        _ZTABS[zoom] = t
    return t


def _ppm_planes(rp, gp, bp, w, h, zoom=1):
    """Assemble a P6 PPM from three packed R/G/B planes (w*h bytes each) with
    integer nearest-neighbour zoom - shared by the 565 and 8888 blit paths."""
    n = w * h
    if zoom == 1:
        out = bytearray(3 * n)
        out[0::3] = rp
        out[1::3] = gp
        out[2::3] = bp
    else:
        zw = w * zoom
        t = _zoom_table(zoom)
        rps = rp.decode("latin-1").translate(t).encode("latin-1")
        gps = gp.decode("latin-1").translate(t).encode("latin-1")
        bps = bp.decode("latin-1").translate(t).encode("latin-1")
        if zoom % 2 == 0:
            # fast path: repeat each row zoom/2 times, then double the whole
            # plane with one buffer multiply - 2x fewer row copies (zoom=4:
            # 408 slice copies instead of 816)
            half = zoom // 2
            r4 = bytearray(zw * h * half)
            g4 = bytearray(zw * h * half)
            b4 = bytearray(zw * h * half)
            for y in range(h):
                off = y * half * zw
                src_r = rps[y * zw : (y + 1) * zw]
                src_g = gps[y * zw : (y + 1) * zw]
                src_b = bps[y * zw : (y + 1) * zw]
                for k in range(half):
                    o = off + k * zw
                    r4[o : o + zw] = src_r
                    g4[o : o + zw] = src_g
                    b4[o : o + zw] = src_b
            r4 *= 2
            g4 *= 2
            b4 *= 2
        else:
            r4 = bytearray(zw * h * zoom)
            g4 = bytearray(zw * h * zoom)
            b4 = bytearray(zw * h * zoom)
            for y in range(h):
                src_r = rps[y * zw : (y + 1) * zw]
                src_g = gps[y * zw : (y + 1) * zw]
                src_b = bps[y * zw : (y + 1) * zw]
                for k in range(zoom):
                    off = (y * zoom + k) * zw
                    r4[off : off + zw] = src_r
                    g4[off : off + zw] = src_g
                    b4[off : off + zw] = src_b
        out = bytearray(zw * h * zoom * 3)
        out[0::3] = r4
        out[1::3] = g4
        out[2::3] = b4
    return ("P6\n{} {}\n255\n".format(w * zoom, h * zoom)).encode("ascii") + bytes(out)


def _ppm_565(v, w, h, zoom=1):
    """Packed RGB565 bytes -> PPM. Pure bytes-object operations (translate /
    big-int OR / slice assignment), so the whole conversion - including
    integer zoom - runs at C speed with zero dependencies."""
    n = w * h
    evens = v[0::2]
    odds = v[1::2]
    rp = odds.translate(_RTAB)
    bp = evens.translate(_BTAB)
    ga = evens.translate(_GA)
    gb = odds.translate(_GB)
    gp = (int.from_bytes(ga, "big") | int.from_bytes(gb, "big")).to_bytes(n, "big")
    return _ppm_planes(rp, gp, bp, w, h, zoom)


def vram_to_ppm(mem, w=DEMO_WIDTH, h=DEMO_HEIGHT, zoom=1):
    """VRAM -> PPM bytes: what the tkinter window blits to screen each frame.
    Tk's photo handler decodes P6 natively."""
    return _ppm_565(bytes(mem.vram[: w * h * 2]), w, h, zoom)


def run_frames(cpu, frames, input_bits=0, max_steps=50_000_000):
    """Step the CPU through N display frames. Demo ROMs end a frame with
    syscall 60 (vsync), exactly like real PSP homebrew waits for the display."""
    for _ in range(frames):
        if not cpu.running:
            return
        if input_bits:
            cpu.m.w32(INPUT_ADDR, input_bits)
        cpu.run_frame(max_steps)


# ============================================================ eboot mode ====
# Real homebrew EBOOTs: a .PBP container wrapping a pspsdk-built MIPS ELF/PRX
# that calls PSP SDK functions through NID import stubs. This section loads
# them like the PSP kernel does - segments, relocations, import tables - and
# services the SDK calls in Python (HLE): display, controls, threads, memory,
# files, power, time. The heavy lifting (printf, font rendering, game logic)
# still runs as real machine code on the CPU core.

PSP_USER_BASE = 0x08804000   # where the PSP kernel maps user modules
PSP_STACK_TOP = 0x09FFF000   # main thread stack top
ET_PSP_PRX = 0xFFA0          # e_type of a relocatable PSP PRX
SHT_PSPREL = 0x700000A0      # section type of PSP relocation tables
PSP_FW_WIDTH = 480
PSP_FW_HEIGHT = 272

# our shell key bits -> sceCtrlButtons mask
PSP_BTN = {
    1:  0x00000080,   # Left  -> LEFT
    2:  0x00000020,   # Right -> RIGHT
    4:  0x00000010,   # Up    -> UP
    8:  0x00000040,   # Down  -> DOWN
    16: 0x00004000,   # z     -> CROSS
    32: 0x00002000,   # x     -> CIRCLE
    64: 0x00008000,   # q     -> SQUARE
    128: 0x00001000,  # e     -> TRIANGLE
}
PSP_BTN_START = 0x00000008
PSP_BTN_SELECT = 0x00000001
PSP_BTN_L = 0x00000002
PSP_BTN_R = 0x00000004

# NIDs serviced by the HLE layer: nid -> (lib, name). Names drive dispatch;
# NIDs come from psplibdoc (Sony's own tables).
HLE_NIDS = {}  # filled by _build_hle_table() below


def _build_hle_table():
    """nid -> (lib, function). NIDs are Sony's own, from psplibdoc;
    only functions with an h_ handler here are listed."""
    nid = lambda n: int(n, 16)
    return {
        nid("02BAAD91"): ("sceCtrl", "sceCtrlGetSamplingCycle"),
        nid("03444EB4"): ("sceGe_user", "sceGeListSync"),
        nid("05572A5F"): ("LoadExecForUser", "sceKernelExitGame"),
        nid("05DB22CE"): ("sceGe_user", "sceGeUnsetCallback"),
        nid("06A70004"): ("IoFileMgrForUser", "sceIoMkdir"),
        nid("06FB8A63"): ("UtilsForUser", "sceKernelUtilsMt19937UInt"),
        nid("092968F4"): ("Kernel_Library", "sceKernelCpuSuspendIntr"),
        nid("0AFD0D8B"): ("scePower", "scePowerIsBatteryExist"),
        nid("0CAE832B"): ("sceReg", "sceRegCloseCategory"),
        nid("0D69BF40"): ("sceReg", "sceRegFlushCategory"),
        nid("0E20F177"): ("sceDisplay", "sceDisplaySetMode"),
        nid("109F50BC"): ("IoFileMgrForUser", "sceIoOpen"),
        nid("1117C65F"): ("IoFileMgrForUser", "sceIoRmdir"),
        nid("13F592BC"): ("sceAudio", "sceAudioOutputPannedBlocking"),
        nid("15B6446B"): ("Kernel_Library", "sceKernelUnlockLwMutex"),
        nid("172D316E"): ("StdioForUser", "sceKernelStdin"),
        nid("17943399"): ("sceNetInet", "sceNetInetInit"),
        nid("19CFF145"): ("ThreadManForUser", "sceKernelCreateLwMutex"),
        nid("1C0D95A6"): ("sceGe_user", "sceGeListEnQueueHead"),
        nid("1D8A762E"): ("sceReg", "sceRegOpenCategory"),
        nid("1E490401"): ("scePower", "scePowerIsBatteryCharging"),
        nid("1F4011E6"): ("sceCtrl", "sceCtrlSetSamplingMode"),
        nid("1F803938"): ("sceCtrl", "sceCtrlReadBufferPositive"),
        nid("1FB15A32"): ("ThreadManForUser", "sceKernelSetEventFlag"),
        nid("2085D15D"): ("scePower", "scePowerGetBatteryLifePercent"),
        nid("237DBD4F"): ("SysMemUserForUser", "sceKernelAllocPartitionMemory"),
        nid("278C0DF5"): ("ThreadManForUser", "sceKernelWaitThreadEnd"),
        nid("27CC57F0"): ("UtilsForUser", "sceKernelLibcTime"),
        nid("27EB27B8"): ("IoFileMgrForUser", "sceIoLseek"),
        nid("281928A9"): ("sceNet", "sceNetTerm"),
        nid("289D82FE"): ("sceDisplay", "sceDisplaySetFrameBuf"),
        nid("28A8E98A"): ("sceReg", "sceRegGetKeyValue"),
        nid("28B6489C"): ("ThreadManForUser", "sceKernelDeleteSema"),
        nid("293B45B8"): ("ThreadManForUser", "sceKernelGetThreadId"),
        nid("2A2B3DE0"): ("sceUtility", "sceUtilityLoadModule"),
        nid("2AC9954B"): ("LoadExecForUser", "sceKernelExitGameWithStatus"),
        nid("2BEFDF23"): ("sceNetApctl", "sceNetApctlGetInfo"),
        nid("2E0911AA"): ("ModuleMgrForUser", "sceKernelUnloadModule"),
        nid("328C546A"): ("ThreadManForUser", "sceKernelWaitEventFlagCB"),
        nid("340B7686"): ("sceUmdUser", "sceUmdGetDiscInfo"),
        nid("36CDFADE"): ("sceDisplay", "sceDisplayWaitVblank"),
        nid("39461B4D"): ("sceReg", "sceRegFlushRegistry"),
        nid("39AF39A6"): ("sceNet", "sceNetInit"),
        nid("3A622550"): ("sceCtrl", "sceCtrlPeekBufferPositive"),
        nid("3EE30821"): ("UtilsForUser", "sceKernelDcacheWritebackRange"),
        nid("3F53E640"): ("ThreadManForUser", "sceKernelSignalSema"),
        nid("3F7AD767"): ("sceRtc", "sceRtcGetCurrentTick"),
        nid("402FCF22"): ("ThreadManForUser", "sceKernelWaitEventFlag"),
        nid("42EC03AC"): ("IoFileMgrForUser", "sceIoWrite"),
        nid("446D8DE6"): ("ThreadManForUser", "sceKernelCreateThread"),
        nid("46EBB729"): ("sceUmdUser", "sceUmdCheckMedium"),
        nid("46F186C3"): ("sceDisplay", "sceDisplayWaitVblankStartCB"),
        nid("478FE6F5"): ("scePower", "scePowerGetBusClockFrequency"),
        nid("4AC57943"): ("LoadExecForUser", "sceKernelRegisterExitCallback"),
        nid("4D4E10EC"): ("sceDisplay", "sceDisplayIsVblank"),
        nid("4DB1E739"): ("sceUtility", "sceUtilityNetconfInitStart"),
        nid("4E3A1105"): ("ThreadManForUser", "sceKernelWaitSema"),
        nid("50F0C1EC"): ("ModuleMgrForUser", "sceKernelStartModule"),
        nid("54F5FB11"): ("IoFileMgrForUser", "sceIoDevctl"),
        nid("55C20A00"): ("ThreadManForUser", "sceKernelCreateEventFlag"),
        nid("55F4717D"): ("IoFileMgrForUser", "sceIoChdir"),
        nid("586DB82C"): ("sceUsb", "sceUsbActivate"),
        nid("5DEAC81B"): ("sceNetApctl", "sceNetApctlGetState"),
        nid("5EC81C55"): ("sceAudio", "sceAudioChReserve"),
        nid("5F10D406"): ("Kernel_Library", "sceKernelCpuResumeIntr"),
        nid("60107536"): ("ThreadManForUser", "sceKernelDeleteLwMutex"),
        nid("60B81F86"): ("sceCtrl", "sceCtrlReadBufferNegative"),
        nid("68963324"): ("IoFileMgrForUser", "sceIoLseek32"),
        nid("68DA9E36"): ("ThreadManForUser", "sceKernelDelayThreadCB"),
        nid("6A2774F3"): ("sceCtrl", "sceCtrlSetSamplingCycle"),
        nid("6A638D83"): ("IoFileMgrForUser", "sceIoRead"),
        nid("6B30100F"): ("ThreadManForUser", "sceKernelUnlockMutex"),
        nid("6B4A146C"): ("sceUmdUser", "sceUmdGetDriveStat"),
        nid("6D08A871"): ("IoFileMgrForUser", "sceIoUnassign"),
        nid("6D212BAC"): ("ThreadManForUser", "sceKernelWaitSemaCB"),
        nid("6FC46853"): ("sceAudio", "sceAudioChRelease"),
        nid("71BC9871"): ("ThreadManForUser", "sceKernelChangeThreadPriority"),
        nid("71EC4271"): ("UtilsForUser", "sceKernelLibcGettimeofday"),
        nid("737486F2"): ("scePower", "scePowerSetClockFrequency"),
        nid("779103A0"): ("IoFileMgrForUser", "sceIoRename"),
        nid("79D1C3FA"): ("UtilsForUser", "sceKernelDcacheWritebackAll"),
        nid("7ED59BC4"): ("sceDisplay", "sceDisplaySetHoldMode"),
        nid("809CE29B"): ("ThreadManForUser", "sceKernelExitDeleteThread"),
        nid("810C4BC3"): ("IoFileMgrForUser", "sceIoClose"),
        nid("812346E4"): ("ThreadManForUser", "sceKernelClearEventFlag"),
        nid("82826F70"): ("ThreadManForUser", "sceKernelSleepThreadCB"),
        nid("82BC5777"): ("ThreadManForUser", "sceKernelGetSystemTimeWide"),
        nid("843FBF43"): ("scePower", "scePowerSetCpuClockFrequency"),
        nid("87440F5E"): ("scePower", "scePowerIsPowerOnline"),
        nid("8EB9EC49"): ("sceDisplay", "sceDisplayWaitVblankCB"),
        nid("8EF08FCE"): ("sceUmdUser", "sceUmdWaitDriveStat"),
        nid("8EFB3FA2"): ("scePower", "scePowerGetBatteryLifeTime"),
        nid("92E41280"): ("sceReg", "sceRegOpenRegistry"),
        nid("94AA61EE"): ("ThreadManForUser", "sceKernelGetThreadCurrentPriority"),
        nid("977DE386"): ("ModuleMgrForUser", "sceKernelLoadModule"),
        nid("984C27E7"): ("sceDisplay", "sceDisplayWaitVblankStart"),
        nid("9ACE131E"): ("ThreadManForUser", "sceKernelSleepThread"),
        nid("9D9A5BA1"): ("SysMemUserForUser", "sceKernelGetBlockHeadAddr"),
        nid("9FA03CD3"): ("ThreadManForUser", "sceKernelDeleteThread"),
        nid("A291F107"): ("SysMemUserForUser", "sceKernelMaxFreeMemSize"),
        nid("A4FC06A4"): ("sceGe_user", "sceGeSetCallback"),
        nid("A5DA2406"): ("sceUtility", "sceUtilityGetSystemParamInt"),
        nid("A66B0120"): ("ThreadManForUser", "sceKernelReferEventFlagStatus"),
        nid("A6BAB2E9"): ("StdioForUser", "sceKernelStdout"),
        nid("A9ED66B9"): ("sceNetInet", "sceNetInetTerm"),
        nid("AA73C935"): ("ThreadManForUser", "sceKernelExitThread"),
        nid("AB49E76A"): ("sceGe_user", "sceGeListEnQueue"),
        nid("ACE946E8"): ("IoFileMgrForUser", "sceIoGetstat"),
        nid("AE5DE6AF"): ("sceUsb", "sceUsbStart"),
        nid("B011B11F"): ("ThreadManForUser", "sceKernelLockMutex"),
        nid("B287BD61"): ("sceGe_user", "sceGeDrawSync"),
        nid("B29DDF9C"): ("IoFileMgrForUser", "sceIoDopen"),
        nid("B2A628C1"): ("IoFileMgrForUser", "sceIoAssign"),
        nid("B3EDD0EC"): ("sceNetApctl", "sceNetApctlTerm"),
        nid("B6D61D02"): ("SysMemUserForUser", "sceKernelFreePartitionMemory"),
        nid("B7D098C6"): ("ThreadManForUser", "sceKernelCreateMutex"),
        nid("B7F46618"): ("ModuleMgrForUser", "sceKernelLoadModuleByID"),
        nid("B8A740F4"): ("IoFileMgrForUser", "sceIoChstat"),
        nid("B8D7B3FB"): ("scePower", "scePowerSetBusClockFrequency"),
        nid("BC6FEBC5"): ("ThreadManForUser", "sceKernelReferSemaStatus"),
        nid("BEA46419"): ("Kernel_Library", "sceKernelLockLwMutex"),
        nid("BFA98062"): ("UtilsForUser", "sceKernelDcacheInvalidateRange"),
        nid("C152080A"): ("sceCtrl", "sceCtrlPeekBufferNegative"),
        nid("C21645A4"): ("sceUsb", "sceUsbGetState"),
        nid("C2464FA0"): ("sceUsb", "sceUsbStop"),
        nid("C2DF770E"): ("UtilsForUser", "sceKernelIcacheInvalidateRange"),
        nid("C41C2853"): ("sceRtc", "sceRtcGetTickResolution"),
        nid("C572A9C8"): ("sceUsb", "sceUsbDeactivate"),
        nid("C6183D47"): ("sceUmdUser", "sceUmdActivate"),
        nid("CA3D34C1"): ("scePower", "scePowerUnlock"),
        nid("CEADEB47"): ("ThreadManForUser", "sceKernelDelayThread"),
        nid("D1FF982A"): ("ModuleMgrForUser", "sceKernelStopModule"),
        nid("D4475AA8"): ("sceReg", "sceRegGetKeyInfo"),
        nid("D675EBB8"): ("ModuleMgrForUser", "sceKernelSelfStopUnloadModule"),
        nid("D6D016EF"): ("scePower", "scePowerLock"),
        nid("D6DA4BA1"): ("ThreadManForUser", "sceKernelCreateSema"),
        nid("DA6B76A1"): ("sceCtrl", "sceCtrlGetSamplingMode"),
        nid("E0D68148"): ("sceGe_user", "sceGeListUpdateStallAddr"),
        nid("E2D56B2D"): ("sceAudio", "sceAudioOutputPanned"),
        nid("E2F91F9B"): ("sceNetApctl", "sceNetApctlInit"),
        nid("E3EB004C"): ("IoFileMgrForUser", "sceIoDread"),
        nid("E47E40E4"): ("sceGe_user", "sceGeEdramGetAddr"),
        nid("E49BFE92"): ("sceUtility", "sceUtilityUnloadModule"),
        nid("E7C27D1B"): ("sceRtc", "sceRtcGetCurrentClockLocalTime"),
        nid("E81CAF8F"): ("ThreadManForUser", "sceKernelCreateCallback"),
        nid("E83742BA"): ("sceUmdUser", "sceUmdDeactivate"),
        nid("E860E75E"): ("UtilsForUser", "sceKernelUtilsMt19937Init"),
        nid("EB092469"): ("IoFileMgrForUser", "sceIoDclose"),
        nid("EEDA2E54"): ("sceDisplay", "sceDisplayGetFrameBuf"),
        nid("EF9E4C70"): ("ThreadManForUser", "sceKernelDeleteEventFlag"),
        nid("F27A9C51"): ("IoFileMgrForUser", "sceIoRemove"),
        nid("F475845D"): ("ThreadManForUser", "sceKernelStartThread"),
        nid("F6269B82"): ("sceUtility", "sceUtilityOskInitStart"),
        nid("F78BA90A"): ("StdioForUser", "sceKernelStderr"),
        nid("F8170FBE"): ("ThreadManForUser", "sceKernelDeleteMutex"),
        nid("F919F628"): ("SysMemUserForUser", "sceKernelTotalFreeMemSize"),
        nid("FA8A5739"): ("sceReg", "sceRegCloseRegistry"),
        nid("FEE03A2F"): ("scePower", "scePowerGetCpuClockFrequency"),
        # ---- retail surface: every remaining import seen in CoO's symbol
        # tables (scripts/ref/coo_imports.json), safe immediate-success stubs
        nid("71B19E77"): ("IoFileMgrForUser", "sceIoLseekAsync"),
        nid("A0B5A7C2"): ("IoFileMgrForUser", "sceIoReadAsync"),
        nid("B293727F"): ("IoFileMgrForUser", "sceIoChangeAsyncPriority"),
        nid("3251EA56"): ("IoFileMgrForUser", "sceIoPollAsync"),
        nid("35DBD746"): ("IoFileMgrForUser", "sceIoWaitAsyncCB"),
        nid("89AA9906"): ("IoFileMgrForUser", "sceIoOpenAsync"),
        nid("E23EEC33"): ("IoFileMgrForUser", "sceIoWaitAsync"),
        nid("BD2F1094"): ("LoadExecForUser", "sceKernelLoadExec"),
        nid("13A5ABEF"): ("SysMemUserForUser", "sceKernelPrintf"),
        nid("342061E5"): ("SysMemUserForUser", "sceKernelSetCompiledSdkVersion370"),
        nid("F77D77CB"): ("SysMemUserForUser", "sceKernelSetCompilerVersion"),
        nid("D979E9BF"): ("ThreadManForUser", "sceKernelAllocateFpl"),
        nid("ED1410E0"): ("ThreadManForUser", "sceKernelDeleteFpl"),
        nid("EDBA5844"): ("ThreadManForUser", "sceKernelDeleteCallback"),
        nid("F6414A71"): ("ThreadManForUser", "sceKernelFreeFpl"),
        nid("349D6D6C"): ("ThreadManForUser", "sceKernelCheckCallback"),
        nid("369ED59D"): ("ThreadManForUser", "sceKernelGetSystemTimeLow"),
        nid("383F7BCC"): ("ThreadManForUser", "sceKernelTerminateDeleteThread"),
        nid("C07BB470"): ("ThreadManForUser", "sceKernelCreateFpl"),
        nid("27E22EC2"): ("ThreadManForUser", "sceKernelResumeDispatchThread"),
        nid("3AD58B8C"): ("ThreadManForUser", "sceKernelSuspendDispatchThread"),
        nid("58B1F937"): ("ThreadManForUser", "sceKernelPollSema"),
        nid("616403BA"): ("ThreadManForUser", "sceKernelTerminateThread"),
        nid("17C1684E"): ("ThreadManForUser", "sceKernelReferThreadStatus"),
        nid("D592AD1C"): ("ThreadManForUser", "sceKernelWakeupThread"),
        nid("75156E8F"): ("ThreadManForUser", "sceKernelSuspendThread"),
        nid("115AD2DE"): ("ThreadManForUser", "sceKernelResumeThread"),
        nid("A7144800"): ("sceCtrl", "sceCtrlSetIdleCancelThreshold"),
        nid("9C6EAAD7"): ("sceDisplay", "sceDisplayGetVcount"),
        nid("DBA6C4C4"): ("sceDisplay", "sceDisplayGetFramePerSec"),
        nid("1F6752AD"): ("sceGe_user", "sceGeEdramGetSize"),
        nid("4C06E472"): ("sceGe_user", "sceGeContinue"),
        nid("B77905EA"): ("sceGe_user", "sceGeEdramSetAddrTranslation"),
        nid("EBD177D6"): ("scePower", "scePowerSetClockFrequency350"),
        nid("04B7766E"): ("scePower", "scePowerRegisterCallback"),
        nid("DFA8BAF8"): ("scePower", "scePowerUnregisterCallback"),
        nid("56202973"): ("sceUmdUser", "sceUmdWaitDriveStatWithTimer"),
        nid("B55249D2"): ("Kernel_Library", "sceKernelIsCpuIntrEnable"),
    }


# ============================================================== ge ==
# Minimal software GE (the PSP's GPU command processor). Ports the command
# register map from PPSSPP GPU/ge_constants.h, the vertex layout from
# GPU/Common/VertexDecoderCommon.cpp (weights -> uv -> color -> normal ->
# position, per-component alignment), and the screen transform from
# GPU/Software/TransformUnit.cpp (clip -> viewport -> 4.4 screen coords).
# Covers clears, textured/flat sprites and triangles with the blend and
# texture formats retail splash screens use - enough for a boot path, not
# a full GPU.

_GE_CMD_PRIM = 0x04
_GE_CMD_VADDR = 0x01
_GE_CMD_IADDR = 0x02
_GE_CMD_BASE = 0x10
_GE_CMD_VERTEXTYPE = 0x12
_GE_CMD_END = 0x0C
_GE_CMD_FINISH = 0x0F
_GE_CMD_FRAMEBUFPTR = 0x9C
_GE_CMD_FRAMEBUFWIDTH = 0x9D
_GE_CMD_FRAMEBUFPIXFORMAT = 0xD2
_GE_CMD_CLEARMODE = 0xD3
_GE_CMD_SCISSOR1 = 0xD4
_GE_CMD_SCISSOR2 = 0xD5
_GE_CMD_TEXADDR0 = 0xA0
_GE_CMD_TEXBUFWIDTH0 = 0xA8
_GE_CMD_TEXSIZE0 = 0xB8
_GE_CMD_TEXFORMAT = 0xC3
_GE_CMD_TEXMODE = 0xC2
_GE_CMD_TEXSCALEU = 0x48
_GE_CMD_TEXSCALEV = 0x49
_GE_CMD_TEXOFFSETU = 0x4A
_GE_CMD_TEXOFFSETV = 0x4B
_GE_CMD_TEXMAPMODE = 0xC0
_GE_CMD_TEXFUNC = 0xC9
_GE_CMD_LOADCLUT = 0xC4
_GE_CMD_CLUTFORMAT = 0xC5
_GE_CMD_CLUTADDR = 0xB0
_GE_CMD_CLUTADDRUPPER = 0xB1
_GE_CMD_ALPHABLENDENABLE = 0x21
_GE_CMD_BLENDMODE = 0xDF
_GE_CMD_OFFSETX = 0x4C
_GE_CMD_OFFSETY = 0x4D
_GE_CMD_VIEWPORTXSCALE = 0x42
_GE_CMD_VIEWPORTYSCALE = 0x43
_GE_CMD_VIEWPORTZSCALE = 0x44
_GE_CMD_VIEWPORTXCENTER = 0x45
_GE_CMD_VIEWPORTYCENTER = 0x46
_GE_CMD_VIEWPORTZCENTER = 0x47
_GE_CMD_WORLDMATRIXNUMBER = 0x3A
_GE_CMD_WORLDMATRIXDATA = 0x3B
_GE_CMD_VIEWMATRIXNUMBER = 0x3C
_GE_CMD_VIEWMATRIXDATA = 0x3D
_GE_CMD_PROJMATRIXNUMBER = 0x3E
_GE_CMD_PROJMATRIXDATA = 0x3F
_GE_CMD_TEXMAPENABLE = 0x1E
_GE_CMD_SHADEMODE = 0x50
_GE_CMD_MINZ = 0xD6
_GE_CMD_MAXZ = 0xD7

_G24 = struct.Struct("<f")


def _f24(word):
    """GE 24-bit float (bits 31:8 of the command word)."""
    try:
        return _G24.unpack(struct.pack("<I", (word & 0xFFFFFF) << 8))[0]
    except (struct.error, OverflowError):
        return 0.0


_G24_1 = (0x3F800000 >> 8)  # 1.0 as a float24 command word


class GeEngine:
    def __init__(self, hle):
        self.hle = hle
        self.regs = [0] * 256
        self.regs[_GE_CMD_CLEARMODE] = 0
        self.world = [1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0]
        self.view = list(self.world)
        self.proj = list(self.world)
        self.mtx_idx = 0
        self.mtx_bank = {0x3A: self.world, 0x3C: self.view, 0x3E: self.proj}
        self.regs[_GE_CMD_VIEWPORTXSCALE] = 0x3FC00000 >> 8   # 1.5 default?
        self.lists = []
        self.drawn_lists = 0

    # --------------------------------------------------------- reg ops ---
    def _cmd(self, cmd, data):
        R = self.regs
        if cmd == _GE_CMD_WORLDMATRIXNUMBER or \
                cmd == _GE_CMD_VIEWMATRIXNUMBER or \
                cmd == _GE_CMD_PROJMATRIXNUMBER:
            self.mtx_idx = data & 15
            self.mtx_bank[cmd] = self.world if cmd == _GE_CMD_WORLDMATRIXNUMBER \
                else self.view if cmd == _GE_CMD_VIEWMATRIXNUMBER else self.proj
            return
        if cmd in (_GE_CMD_WORLDMATRIXDATA, _GE_CMD_VIEWMATRIXDATA,
                   _GE_CMD_PROJMATRIXDATA):
            bank = self.mtx_bank[cmd & 0xFF and cmd or cmd]
            bank = {0x3B: self.world, 0x3D: self.view,
                    0x3F: self.proj}[cmd]
            if self.mtx_idx < 16:
                bank[self.mtx_idx] = _f24(data)
                self.mtx_idx += 1
            return
        R[cmd] = data

    # ------------------------------------------------------- transforms --
    def _to_screen(self, vx, vy, vz):
        """3D vertex (post world/view/proj) -> 4.4 fixed screen coords."""
        R = self.regs
        w = 1.0
        if w == 0:
            w = 1.0
        xs = _f24(R[_GE_CMD_VIEWPORTXSCALE])
        ys = _f24(R[_GE_CMD_VIEWPORTYSCALE])
        zs = _f24(R[_GE_CMD_VIEWPORTZSCALE])
        xc = _f24(R[_GE_CMD_VIEWPORTXCENTER])
        yc = _f24(R[_GE_CMD_VIEWPORTYCENTER])
        zc = _f24(R[_GE_CMD_VIEWPORTZCENTER])
        sx = vx / w * xs + xc
        sy = vy / w * ys + yc
        sz = vz / w * zs + zc
        px = int(math.floor(sx * 16.0)) - (R[_GE_CMD_OFFSETX] & 0xFFFF)
        py = int(math.floor(sy * 16.0)) - (R[_GE_CMD_OFFSETY] & 0xFFFF)
        return px, py, max(0, min(65535, int(sz)))

    def _to_screen_through(self, vx, vy, vz):
        """Through-mode vertices are already in 4.4 fixed screen coords."""
        return (int(vx * 16.0) & 0xFFFF, int(vy * 16.0) & 0xFFFF,
                max(0, min(65535, int(vz * 65535.0 if abs(vz) <= 1.0 else vz))))

    # -------------------------------------------------------- vertex rw --
    _TCSIZE = (0, 2, 4, 8)
    _TCALIGN = (0, 1, 2, 4)
    _COLSIZE = (0, 0, 0, 0, 2, 2, 2, 4)
    _COLALIGN = (0, 0, 0, 0, 2, 2, 2, 4)
    _NRMSIZE = (0, 3, 6, 12)
    _NRMALIGN = (0, 1, 2, 4)
    _POSSIZE = (3, 3, 6, 12)
    _POSALIGN = (1, 1, 2, 4)
    _WTSIZE = (0, 1, 2, 4)

    def _vsize(self, vtype):
        tc = vtype & 3
        col = (vtype >> 2) & 7
        nrm = (vtype >> 5) & 3
        pos = (vtype >> 7) & 3
        wt = (vtype >> 9) & 3
        nw = ((vtype >> 14) & 7) + 1
        size = 0
        size += self._WTSIZE[wt] * nw if wt else 0
        size = (size + self._TCALIGN[tc] - 1) & ~(self._TCALIGN[tc] - 1) \
            if tc else size
        size += self._TCSIZE[tc] if tc else 0
        size = (size + self._COLALIGN[col] - 1) & ~(self._COLALIGN[col] - 1) \
            if col else size
        size += self._COLSIZE[col] if col else 0
        size = (size + self._NRMALIGN[nrm] - 1) & ~(self._NRMALIGN[nrm] - 1) \
            if nrm else size
        size += self._NRMSIZE[nrm] if nrm else 0
        size = (size + self._POSALIGN[pos] - 1) & ~(self._POSALIGN[pos] - 1) \
            if pos else size
        size += self._POSSIZE[pos]
        return size

    def _read_u8(self, a):
        off = self.hle._buf_off(a, 1)
        return off[0][off[1]] if off else 0

    def _read_u16(self, a):
        off = self.hle._buf_off(a, 2)
        if not off:
            return 0
        return off[0][off[1]] | (off[0][off[1] + 1] << 8)

    def _read_u32(self, a):
        off = self.hle._buf_off(a, 4)
        if not off:
            return 0
        return int.from_bytes(off[0][off[1]:off[1] + 4], "little")

    def _read_f32(self, a):
        b = self._read_u32(a)
        try:
            return struct.unpack("<f", struct.pack("<I", b))[0]
        except (struct.error, OverflowError):
            return 0.0

    def _read_vertex(self, vtype, addr):
        """Decode one vertex -> (x, y, z, col8888, u, v) with through flag."""
        tc = vtype & 3
        col = (vtype >> 2) & 7
        pos = (vtype >> 7) & 3
        wt = (vtype >> 9) & 3
        nw = ((vtype >> 14) & 7) + 1
        through = (vtype >> 23) & 1
        R = self.regs
        off = 0
        u = v = 0.0
        rgba = 0
        if wt:
            off += self._WTSIZE[wt] * nw
        if tc:
            off = (off + self._TCALIGN[tc] - 1) & ~(self._TCALIGN[tc] - 1)
            if tc == 1:
                u = float(self._read_u8(addr + off)) / 128.0
                v = float(self._read_u8(addr + off + 1)) / 128.0
                off += 2
            elif tc == 2:
                u = float(self._read_u16(addr + off)) / 32768.0
                v = float(self._read_u16(addr + off + 2)) / 32768.0
                off += 4
            else:
                u = self._read_f32(addr + off)
                v = self._read_f32(addr + off + 4)
                off += 8
            us = _f24(R[_GE_CMD_TEXSCALEU])
            vs = _f24(R[_GE_CMD_TEXSCALEV])
            uo = _f24(R[_GE_CMD_TEXOFFSETU])
            vo = _f24(R[_GE_CMD_TEXOFFSETV])
            u = u * us + uo
            v = v * vs + vo
        if col:
            off = (off + self._COLALIGN[col] - 1) & ~(self._COLALIGN[col] - 1)
            if col == 4:   # 5650
                px = self._read_u16(addr + off)
                rgba = 0xFF000000 | ((px & 31) * 255 // 31) | \
                    ((px >> 5 & 63) * 255 // 63 << 8) | \
                    ((px >> 11 & 31) * 255 // 31 << 16)
                off += 2
            elif col == 5:  # 5551
                px = self._read_u16(addr + off)
                rgba = ((0xFF if px & 0x8000 else 0) << 24) | \
                    ((px & 31) * 255 // 31) | \
                    ((px >> 5 & 31) * 255 // 31 << 8) | \
                    ((px >> 10 & 31) * 255 // 31 << 16)
                off += 2
            elif col == 6:  # 4444
                px = self._read_u16(addr + off)
                rgba = ((px & 0xF000) << 16) | ((px & 0xF00) << 12) | \
                    ((px & 0xF0) << 8) | (px & 0xF)
                rgba |= (rgba >> 4) & 0x0F0F0F0F
                off += 2
            else:           # 8888 (ABGR in memory = RGBA word)
                rgba = self._read_u32(addr + off)
                off += 4
        if (vtype >> 5) & 3:   # normal: skip its bytes
            nrm = (vtype >> 5) & 3
            off = (off + self._NRMALIGN[nrm] - 1) & ~(self._NRMALIGN[nrm] - 1)
            off += self._NRMSIZE[nrm]
        if pos == 1:
            x = float(struct.unpack("<b", bytes([self._read_u8(addr + off)]))[0])
            y = float(struct.unpack("<b", bytes([self._read_u8(addr + off + 1)]))[0])
            z = float(struct.unpack("<b", bytes([self._read_u8(addr + off + 2)]))[0])
            off += 3
        elif pos == 2:
            x = float(struct.unpack("<h", struct.pack("<H", self._read_u16(addr + off)))[0])
            y = float(struct.unpack("<h", struct.pack("<H", self._read_u16(addr + off + 2)))[0])
            z = float(struct.unpack("<h", struct.pack("<H", self._read_u16(addr + off + 4)))[0])
            off += 6
        else:
            x = self._read_f32(addr + off)
            y = self._read_f32(addr + off + 4)
            z = self._read_f32(addr + off + 8)
        # UV gen mode 1-3 (env map etc.) unsupported: pass through
        return x, y, z, rgba, u, v, through

    # --------------------------------------------------------- textures --
    def _sample_tex(self, u, v):
        R = self.regs
        tw = 1 << (R[_GE_CMD_TEXSIZE0] & 0xF)
        th = 1 << ((R[_GE_CMD_TEXSIZE0] >> 8) & 0xF)
        fmt = R[_GE_CMD_TEXFORMAT] & 7
        tu = int(math.floor(u))
        tv = int(math.floor(v))
        tu &= tw - 1
        tv &= th - 1
        addr = (R[_GE_CMD_TEXADDR0] & 0xFFFFF0) | \
            ((R[_GE_CMD_TEXBUFWIDTH0] << 8) & 0x0F000000)
        bufw = ((R[_GE_CMD_TEXBUFWIDTH0] & 0x3F) + 1) * 8
        swizzled = R[_GE_CMD_TEXMODE] & 1
        if swizzled:
            texel = tv * bufw + tu
            n = texel & ~0x1F
            x = texel & 0x1F
            x = ((x & 4) << 3) | ((x & 0x10) << 1) | ((x & 1) << 2) | \
                ((x & 2) << 5) | ((x >> 5) & 3)
            texel = n + x
        else:
            texel = tv * bufw + tu
        if fmt == 0:    # 5650
            px = self._read_u16(addr + texel * 2)
            return 0xFF000000 | ((px & 31) * 255 // 31) | \
                ((px >> 5 & 63) * 255 // 63 << 8) | \
                ((px >> 11 & 31) * 255 // 31 << 16)
        if fmt == 1:    # 5551
            px = self._read_u16(addr + texel * 2)
            return ((0xFF if px & 0x8000 else 0) << 24) | \
                ((px & 31) * 255 // 31) | \
                ((px >> 5 & 31) * 255 // 31 << 8) | \
                ((px >> 10 & 31) * 255 // 31 << 16)
        if fmt == 2:    # 4444
            px = self._read_u16(addr + texel * 2)
            out = ((px & 0xF000) << 16) | ((px & 0xF00) << 12) | \
                ((px & 0xF0) << 8) | (px & 0xF)
            return out | (out >> 4) & 0x0F0F0F0F
        if fmt == 3:    # 8888
            return self._read_u32(addr + texel * 4)
        # indexed formats through the CLUT
        clut_addr = ((R[_GE_CMD_CLUTADDRUPPER] & 0xFF) << 24) | \
            (R[_GE_CMD_CLUTADDR] & 0xFFFFFF)
        cfmt = R[_GE_CMD_CLUTFORMAT] & 3
        if fmt == 4:    # T4
            b = self._read_u8(addr + texel // 2)
            idx = (b >> 4) if (tu & 1) == 0 else (b & 0xF)
        elif fmt == 5:  # T8
            idx = self._read_u8(addr + texel)
        elif fmt == 6:  # T16
            idx = self._read_u16(addr + texel * 2)
        else:           # T32
            idx = self._read_u32(addr + texel * 4)
        if cfmt == 0:
            px = self._read_u16(clut_addr + idx * 2)
            return 0xFF000000 | ((px & 31) * 255 // 31) | \
                ((px >> 5 & 63) * 255 // 63 << 8) | \
                ((px >> 11 & 31) * 255 // 31 << 16)
        if cfmt == 1:
            px = self._read_u16(clut_addr + idx * 2)
            return ((0xFF if px & 0x8000 else 0) << 24) | \
                ((px & 31) * 255 // 31) | \
                ((px >> 5 & 31) * 255 // 31 << 8) | \
                ((px >> 10 & 31) * 255 // 31 << 16)
        if cfmt == 2:
            px = self._read_u16(clut_addr + idx * 2)
            out = ((px & 0xF000) << 16) | ((px & 0xF00) << 12) | \
                ((px & 0xF0) << 8) | (px & 0xF)
            return out | (out >> 4) & 0x0F0F0F0F
        return self._read_u32(clut_addr + idx * 4)

    # ---------------------------------------------------------- target ---
    def _fb_setup(self):
        R = self.regs
        addr = 0x04000000 | (R[_GE_CMD_FRAMEBUFPTR] & 0x1FFFFC)
        # FRAMEBUFWIDTH carries the stride in pixels (0x9D data = width)
        stride = (R[_GE_CMD_FRAMEBUFWIDTH] & 0x3FF)
        fmt = R[_GE_CMD_FRAMEBUFPIXFORMAT] & 3
        return addr, stride * (4 if fmt == 3 else 2), fmt

    def _fb_write(self, addr, stride, fmt, x, y, px8888):
        off = self.hle._buf_off(addr + y * stride + x * (2 if fmt != 3 else 4), 4)
        if off is None:
            return
        buf, o = off
        if fmt == 3:      # 8888: px8888 is ABGR (PSP native word)
            buf[o:o + 4] = struct.pack("<I", px8888)
        elif fmt == 0:    # 5650: R = byte0, G = byte1, B = byte2
            r = (px8888 >> 0) & 0xF8
            g = (px8888 >> 8) & 0xFC
            b = (px8888 >> 16) & 0xF8
            buf[o:o + 2] = struct.pack("<H", (r >> 3) | (g << 3) | (b << 8))
        elif fmt == 1:    # 5551
            r = (px8888 >> 0) & 0xF8
            g = (px8888 >> 8) & 0xF8
            b = (px8888 >> 16) & 0xF8
            a = 0x8000 if (px8888 >> 24) & 0x80 else 0
            buf[o:o + 2] = struct.pack("<H", a | (r >> 3) | (g << 2) | (b << 7))
        else:             # 4444
            buf[o:o + 2] = struct.pack(
                "<H", ((px8888 >> 20) & 0xF000) | ((px8888 >> 16) & 0xF00) |
                ((px8888 >> 8) & 0xF0) | (px8888 & 0xF))

    def _fb_read(self, addr, stride, fmt, x, y):
        sz = 4 if fmt == 3 else 2
        off = self.hle._buf_off(addr + y * stride + x * sz, sz)
        if off is None:
            return 0
        buf, o = off
        raw = int.from_bytes(buf[o:o + sz], "little")
        if fmt == 3:
            return raw
        if fmt == 0:
            r = (raw >> 11) & 31
            g = (raw >> 5) & 63
            b = raw & 31
            return 0xFF000000 | (r * 255 // 31) | \
                (g * 255 // 63 << 8) | (b * 255 // 31 << 16)
        if fmt == 1:
            return ((0xFF if raw & 0x8000 else 0) << 24) | \
                ((raw & 31) * 255 // 31) | \
                ((raw >> 5 & 31) * 255 // 31 << 8) | \
                ((raw >> 10 & 31) * 255 // 31 << 16)
        out = ((raw & 0xF000) << 16) | ((raw & 0xF00) << 12) | \
            ((raw & 0xF0) << 8) | (raw & 0xF)
        return out | (out >> 4) & 0x0F0F0F0F

    # ------------------------------------------------------ rasterizer ---
    def _draw_prim(self, prim, count, vtype):
        R = self.regs
        vaddr = ((R[_GE_CMD_BASE] & 0xF0000) << 8) | \
            (R[_GE_CMD_VADDR] & 0x00FFFFFF)
        vsz = self._vsize(vtype)
        clearmode = R[_GE_CMD_CLEARMODE] & 0xF00
        tex_on = (R[_GE_CMD_TEXMAPENABLE] & 1) != 0 and not clearmode
        through = (vtype >> 23) & 1
        fbaddr, stride, fmt = self._fb_setup()
        x1r = (R[_GE_CMD_SCISSOR2] & 0x3FF) + 1
        y1r = ((R[_GE_CMD_SCISSOR2] >> 10) & 0x3FF) + 1
        V = []

        def readv(i):
            a = vaddr + i * vsz
            v = self._read_vertex(vtype, a)
            if through:
                px, py, z = self._to_screen_through(v[0], v[1], v[2])
            else:
                cx, cy, cz, cw = self._transform(v[0], v[1], v[2])
                px, py, z = self._to_screen(cx, cy, cz)
            return (px >> 4, py >> 4, z, v[3], v[4], v[5])

        for i in range(count):
            try:
                V.append(readv(i))
            except Exception:
                V.append((0, 0, 0, 0xFF000000, 0.0, 0.0))

        if prim == 6:      # sprites: 2 verts = rect
            for i in range(0, count - 1, 2):
                a, b = V[i], V[i + 1]
                col = a[3]
                x0, y0 = min(a[0], b[0]), min(a[1], b[1])
                x1, y1 = max(a[0], b[0]), max(a[1], b[1])
                self._fill_rect(fbaddr, stride, fmt, x0, y0, x1, y1, col,
                                 a[4], a[5], b[4], b[5], tex_on, clearmode,
                                 a[2], x1r, y1r)
        elif prim in (3, 4, 5):   # triangles / strip / fan
            idx = []
            if prim == 3:
                idx = [(i, i + 1, i + 2) for i in range(0, count - 2, 3)]
            elif prim == 4:
                for i in range(count - 2):
                    if i % 2 == 0:
                        idx.append((i, i + 1, i + 2))
                    else:
                        idx.append((i + 1, i, i + 2))
            else:
                for i in range(1, count - 1):
                    idx.append((0, i, i + 1))
            for (ia, ib, ic) in idx:
                if ia >= count or ib >= count or ic >= count:
                    continue
                self._fill_tri(fbaddr, stride, fmt, V[ia], V[ib], V[ic],
                               tex_on, clearmode, x1r, y1r)
        else:              # points / lines: draw points
            for i in range(count - 1):
                a, b = V[i], V[i + 1]
                self._fill_rect(fbaddr, stride, fmt, a[0], a[1], a[0] + 1,
                                a[1] + 1, a[3], a[4], a[5], b[4], b[5],
                                tex_on, clearmode, a[2], x1r, y1r)

    def _transform(self, x, y, z):
        """world -> view -> proj (row-major 4x4 as the GE stores them)."""
        w, vi, p = self.world, self.view, self.proj

        def mul(m, v):
            return (
                m[0] * v[0] + m[1] * v[1] + m[2] * v[2] + m[3],
                m[4] * v[0] + m[5] * v[1] + m[6] * v[2] + m[7],
                m[8] * v[0] + m[9] * v[1] + m[10] * v[2] + m[11],
                m[12] * v[0] + m[13] * v[1] + m[14] * v[2] + m[15],
            )
        c1 = mul(w, (x, y, z, 1.0))
        c2 = mul(vi, c1)
        return mul(p, c2)

    def _fill_rect(self, fb, stride, fmt, x0, y0, x1, y1, col, u0, v0, u1, v1,
                   tex_on, clearmode, z, scx, scy):
        if x1 <= x0 or y1 <= y0:
            return
        if clearmode & 0x100:   # color clear: whole rect with vertex color
            col = col if col else 0xFF000000
            du = (u1 - u0) / max(1, x1 - x0) if x1 != x0 else 0.0
            dv = (v1 - v0) / max(1, y1 - y0) if y1 != y0 else 0.0
            for yy in range(max(0, y0), min(scy, y1)):
                for xx in range(max(0, x0), min(scx, x1)):
                    self._fb_write(fb, stride, fmt, xx, yy, col)
        elif clearmode:
            return
        else:
            du = ((u1 - u0) / max(1, (x1 - x0))) if x1 != x0 else 0.0
            dv = ((v1 - v0) / max(1, (y1 - y0))) if y1 != y0 else 0.0
            for yy in range(max(0, y0), min(scy, y1)):
                uu = u0 + dv * 0 * 0 + (yy - y0) * dv * 0
                vv = v0 + (yy - y0) * dv
                for xx in range(max(0, x0), min(scx, x1)):
                    c = self._sample_tex(uu, vv) if tex_on else col
                    self._fb_write(fb, stride, fmt, xx, yy, c)
                    uu += du

    def _fill_tri(self, fb, stride, fmt, a, b, c, tex_on, clearmode, scx, scy):
        if clearmode:
            return
        x0, y0 = min(a[0], min(b[0], c[0])), min(a[1], min(b[1], c[1]))
        x1, y1 = max(a[0], max(b[0], c[0])), max(a[1], max(b[1], c[1]))
        if x1 - x0 > 4096 or y1 - y0 > 4096:
            return    # degenerate guard: skip absurd triangles
        area = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
        if area == 0:
            return
        for yy in range(max(0, y0), min(scy, y1 + 1)):
            for xx in range(max(0, x0), min(scx, x1 + 1)):
                w0 = ((b[0] - a[0]) * (yy - a[1]) -
                      (b[1] - a[1]) * (xx - a[0]))
                w1 = ((c[0] - b[0]) * (yy - b[1]) -
                      (c[1] - b[1]) * (xx - b[0]))
                w2 = ((a[0] - c[0]) * (yy - c[1]) -
                      (a[1] - c[1]) * (xx - c[0]))
                ok = (w0 >= 0 and w1 >= 0 and w2 >= 0) if area > 0 else \
                    (w0 <= 0 and w1 <= 0 and w2 <= 0)
                if not ok:
                    continue
                la = w1 / area if area else 0.0
                lb = w2 / area if area else 0.0
                lc = 1.0 - la - lb
                if tex_on:
                    u = lc * a[4] + la * b[4] + lb * c[4]
                    v = lc * a[5] + la * b[5] + lb * c[5]
                    px = self._sample_tex(u, v)
                else:
                    px = a[3]
                self._fb_write(fb, stride, fmt, xx, yy, px)

    # ------------------------------------------------------------ lists --
    def enqueue(self, start, stall=None):
        self.lists.append(start & 0xFFFFFFFE)
        self._run(start & 0xFFFFFFFE)

    def _run(self, start):
        hle = self.hle
        pc = start
        n = 0
        base = 0
        while True:
            try:
                word = hle.m.r32(0x08000000 | (pc & 0x07FFFFFC))
            except Exception:
                break
            cmd = (word >> 24) & 0xFF
            data = word & 0xFFFFFF
            if cmd == _GE_CMD_END and (data & 0x01) == 0x01:
                break
            if cmd == _GE_CMD_FINISH and (data & 0x01) == 0x01:
                break
            if cmd == _GE_CMD_PRIM:
                count = (data >> 16) & 0xFFFF
                prim = data & 0xFF
                if prim <= 6 and count:
                    self._draw_prim(prim, count, self.regs[_GE_CMD_VERTEXTYPE])
            elif cmd <= 0xFF:
                self._cmd(cmd, data)
            n += 1
            if n > 400000:
                break
            pc += 4
        self.drawn_lists += 1


class PspThread:
    """One schedulable PSP thread: saved register context + wait state."""

    __slots__ = ("tid", "name", "entry", "prio", "stack_top", "stack_size",
                 "state", "wait_kind", "wait_id", "wait_need", "wait_mode",
                 "out_ptr", "wake_frame", "regs", "rseq", "suspend_depth",
                 "prev_state")

    def __init__(self, tid, name, entry, prio, stack_top):
        self.tid = tid
        self.name = name
        self.entry = entry
        self.prio = prio          # lower = higher priority (PSP convention)
        self.stack_top = stack_top
        self.stack_size = 0
        self.state = "dormant"    # dormant/ready/run/wait/suspended/dead
        self.wait_kind = None     # vblank/delay/sleep/sema/flag/threadend
        self.wait_id = None
        self.wait_need = 0
        self.wait_mode = 0
        self.out_ptr = 0
        self.wake_frame = 0
        self.regs = None
        self.rseq = 0             # round-robin sequence within a priority
        self.suspend_depth = 0
        self.prev_state = "ready"


def _thread_state(cpu):
    """Snapshot the live CPU context into a dict for a PspThread."""
    return {
        "r": list(cpu.r), "hi": cpu.hi, "lo": cpu.lo,
        "fpr": list(cpu.fpr), "fcsr": cpu.fcsr,
        "v": list(cpu.v), "vfpu_ctrl": list(cpu.vfpu_ctrl),
        "vrnd": cpu._vrnd_state, "pc": cpu.pc & 0xFFFFFFFF,
    }


def _thread_restore(cpu, st):
    cpu.r[:] = st["r"]
    cpu.hi = st["hi"]
    cpu.lo = st["lo"]
    cpu.fpr[:] = st["fpr"]
    cpu.fcsr = st["fcsr"]
    cpu.v[:] = st["v"]
    cpu.vfpu_ctrl[:] = st["vfpu_ctrl"]
    cpu._vrnd_state = st["vrnd"]


def _fresh_state():
    return {
        "r": [0] * 32, "hi": 0, "lo": 0,
        "fpr": [0] * 32, "fcsr": 0,
        "v": [0] * 128, "vfpu_ctrl": [0xE4, 0xE4, 0, 0] + [0] * 12,
        "vrnd": 0x12345678, "pc": 0,
    }


class PspHLE:
    """Services PSP SDK imports for a running EBOOT. stubs maps each import
    stub address to its NID; the CPU dispatches to call() whenever execution
    lands on one. Handler semantics are minimal-but-honest: enough for
    pspsdk text/framebuffer homebrew to behave like it does on hardware."""

    def __init__(self, mem, root_dir=None, iso=None):
        self.m = mem
        self.iso = iso          # IsoReader for disc0:/ (mounted UMD image)
        self.stubs = {}          # stub addr -> nid
        self.names = {}          # nid -> "lib/name" for diagnostics
        self.missing = []        # first unimplemented NIDs that got called
        self.unknown = {}        # nid -> call count
        self.fb = (0x04000000, 512, 0, 1)  # ptr, stride, fmt, sync
        self.fb_w, self.fb_h = PSP_FW_WIDTH, PSP_FW_HEIGHT
        self.buttons = 0         # PSP ctrl button mask (set by the shell)
        self.stdout = []         # captured prints (strings)
        self.parked = False      # app finished (ExitThread/ExitGame)
        self.exit_status = None
        self.no_vblank = False   # frame was cut off by the step cap
        self.frames = 0
        self.uses_ge = False     # app imports the GPU - expect a blank screen
        self._tid = 0x11
        self._thread_entry = None
        self._heap = 0
        self._blocks = {}
        self._fds = {}
        self._dirs = {}
        self._dir_paths = {}
        self._rng = None
        self._t0 = time.monotonic()
        self._warned = set()
        # ---- thread scheduler state
        self.threads = {}        # tid -> PspThread
        self.semas = {}          # uid -> {count, max, init, name}
        self.flags = {}          # uid -> {bits, name}
        self._next_tid = 0x11
        self._uid = 0x60
        self._frame_index = 0
        self._rr_seq = 0
        self._next_rr = 0
        self._cur = None
        self.frame_done = False        # scheduler-side frame boundary
        self.sched_active = False
        self._stack_top = 0x09FFF000   # thread stacks grow downward
        self.ge = None            # GeEngine (created lazily)
        self._table = _build_hle_table()
        for nid, (lib, name) in self._table.items():
            self.names[nid] = "%s/%s" % (lib, name)
        # dispatch by (lib, name) so the table stays readable
        self._disp = {}
        for meth in dir(self):
            if meth.startswith("h_"):
                self._disp[meth[2:]] = getattr(self, meth)

    # ------------------------------------------------------------- call ----
    def call(self, nid, pc):
        """Run one import. Returns the new PC (thread start) or None to
        return to the caller (ra)."""
        R = self.cpu.r
        key = self._table.get(nid)
        name = key[1] if key else self.names.get(nid, "0x%08X" % nid)
        if key is None or key[1] not in self._disp:
            self.unknown[nid] = self.unknown.get(nid, 0) + 1
            if nid not in self._warned:
                self._warned.add(nid)
                if len(self.missing) < 12:
                    self.missing.append(self.names.get(nid, name))
            R[2] = 0  # pretend success
            return None
        return self._disp[key[1]]()

    # ------------------------------------------------------------ args -----
    def _args(self, n=4):
        R = self.cpu.r
        vals = [R[4], R[5], R[6], R[7]]
        sp = R[29]
        while len(vals) < n:
            vals.append(self.m.r32(sp + 16 + 4 * (len(vals) - 4)))
        return vals

    def _cstr(self, addr, cap=1024):
        out = bytearray()
        a = addr
        while len(out) < cap:
            b = self.m.r8(a)
            if b == 0:
                break
            out.append(b)
            a += 1
        return out.decode("utf-8", "replace")

    def _buf_off(self, addr, n):
        a = addr & 0xFFFFFFFF
        if a & 0x80000000:
            a &= 0x1FFFFFFF
        if a & 0x04000000:
            voff = a & 0x01FFFFFF
            if voff + n <= len(self.m.vram):
                return self.m.vram, voff
            return None
        if a + n <= len(self.m.ram):
            return self.m.ram, a
        return None

    # ---------------------------------------------------------- display ----
    def h_sceDisplaySetMode(self):
        a = self._args(3)
        self.fb_w, self.fb_h = a[1], a[2]
        return None

    def h_sceDisplaySetFrameBuf(self):
        a = self._args(4)
        if a[0]:
            self.fb = (a[0], a[1] or self.fb_w, a[2] & 3, a[3])
        return None

    def h_sceDisplayGetFrameBuf(self):
        a = self._args(4)
        self.m.w32(a[0], self.fb[0])
        self.m.w32(a[1], self.fb[1])
        self.m.w32(a[2], self.fb[2])
        return None

    def _vblank_block(self):
        """WaitVblank family: block the current thread until the next vblank;
        other threads keep running the rest of the frame."""
        t = self._cur
        if t is not None:
            t.state = "wait"
            t.wait_kind = "vblank"
        else:
            self.cpu.frame_done = True   # legacy no-scheduler path

    def h_sceDisplayWaitVblankStart(self):
        self._vblank_block()
        return None

    def h_sceDisplayWaitVblank(self):
        self._vblank_block()
        return None

    def h_sceDisplayWaitVblankCB(self):
        self._vblank_block()
        return None

    def h_sceDisplayWaitVblankStartCB(self):
        self._vblank_block()
        return None

    def h_sceDisplayIsVblank(self):
        return None  # v0 = 0 (not in vblank) - pacing is shell-side anyway

    def h_sceDisplayIsVblankStart(self):
        return None

    def h_sceDisplaySetHoldMode(self):
        return None

    # ------------------------------------------------------------ ctrl -----
    def _ctrl_struct(self, ptr, buttons):
        now = int((time.monotonic() - self._t0) * 1000000) & 0xFFFFFFFF
        data = struct.pack("<II", now, buttons) + bytes(
            [128, 128, 0, 0, 0, 0, 0, 0])
        off = self._buf_off(ptr, 16)
        if off is not None:
            off[0][off[1]:off[1] + 16] = data

    def h_sceCtrlReadBufferPositive(self):
        a = self._args(2)
        self._ctrl_struct(a[0], self.buttons)
        self.cpu.r[2] = a[1] or 1
        return None

    def h_sceCtrlPeekBufferPositive(self):
        a = self._args(2)
        self._ctrl_struct(a[0], self.buttons)
        self.cpu.r[2] = a[1] or 1
        return None

    def h_sceCtrlReadBufferNegative(self):
        a = self._args(2)
        self._ctrl_struct(a[0], (~self.buttons) & 0x000FFFFF)
        self.cpu.r[2] = a[1] or 1
        return None

    def h_sceCtrlPeekBufferNegative(self):
        a = self._args(2)
        self._ctrl_struct(a[0], (~self.buttons) & 0x000FFFFF)
        self.cpu.r[2] = a[1] or 1
        return None

    def h_sceCtrlSetSamplingCycle(self):
        return None

    def h_sceCtrlGetSamplingCycle(self):
        return None

    def h_sceCtrlSetSamplingMode(self):
        return None

    def h_sceCtrlGetSamplingMode(self):
        return None

    # ---------------------------------------------------------- threads ----
    # Real cooperative scheduler (the PSP model): threads own register
    # contexts, run in priority order with round-robin quanta, and actually
    # block on semaphores / event flags / delays / vblank. Retail games
    # spawn worker threads that hand off through sync objects - without
    # this they stall on the first wait and the screen stays black.
    QUANTUM = 100_000          # instructions per scheduling turn
    USEC_PER_FRAME = 16683     # 1 frame @ 59.94 Hz, for DelayThread

    def spawn_main(self):
        """Capture the running CPU state as the initial (module_start)
        thread and activate the scheduler."""
        if self._cur is not None:
            return
        c = self.cpu
        t = PspThread(self._next_tid, "main", c.pc, 0x20, PSP_STACK_TOP)
        self._next_tid += 1
        t.regs = _thread_state(c)
        self.threads[t.tid] = t
        self._cur = t
        t.state = "ready"   # schedule() picks it up on the first turn
        self.sched_active = True

    def _save_cur(self):
        if self._cur is not None:
            self._cur.regs = _thread_state(self.cpu)

    def _load_cur(self, t):
        _thread_restore(self.cpu, t.regs)
        self._cur = t

    def _wake_for_frame(self):
        """A new frame begins: wake vblank waiters and expired delays."""
        now = self._frame_index
        for t in self.threads.values():
            if t.state == "wait" and t.wait_kind == "vblank":
                t.state = "ready"
            elif t.state == "wait" and t.wait_kind == "delay" \
                    and now >= t.wake_frame:
                t.state = "ready"
        self._next_rr = 0

    def _pick(self):
        ready = [t for t in self.threads.values() if t.state == "ready"]
        if not ready:
            return None
        ready.sort(key=lambda t: (t.prio, t.rseq))
        # round-robin within the same priority: rotate the ready sequence
        top = ready[0].prio
        same = [t for t in ready if t.prio == top]
        t = same[self._next_rr % len(same)]
        self._next_rr = self._next_rr + 1
        for x in same:
            x.rseq = self._rr_seq = self._rr_seq + 1
        t.state = "run"
        return t

    def _yield_current(self):
        """Return the current thread to the ready queue (quantum expiry)."""
        t = self._cur
        if t is not None and t.state == "run":
            t.state = "ready"

    def _any_waiters(self):
        return any(t.state == "wait" for t in self.threads.values())

    def _switch_threads(self):
        """Save the live CPU state, pick the next runnable thread, restore
        it. Returns True if a live thread is loaded."""
        cur = self._cur
        if cur is not None and cur.state == "run":
            cur.state = "ready"
        t = self._pick()
        if t is None:
            self._cur = None
            return False
        self._save_cur()
        self._load_cur(t)
        self.cpu.pc = t.regs["pc"] & 0xFFFFFFFF
        self.cpu.npc = (t.regs["pc"] + 4) & 0xFFFFFFFF
        return True

    def schedule(self, max_steps):
        """One frame of multi-threaded execution. Frame boundary: every
        thread has blocked (vblank waiters wake next frame) or the step
        budget ran out."""
        cpu = self.cpu
        # spawn_main() happens once at boot (boot_elf); the scheduler only
        # picks existing threads here - re-spawning would duplicate main.
        self._frame_index += 1
        self._wake_for_frame()
        steps = 0
        while steps < max_steps and cpu.running and not self.frame_done:
            t = self._pick()
            if t is None:
                if self._any_waiters() or not self.threads:
                    self.frame_done = True   # everyone asleep till next frame
                    break
                self.parked = True           # all threads dead/blocked forever
                self.exit_status = 0
                cpu.running = False
                break
            # load the picked thread's register context into the live CPU
            _thread_restore(cpu, t.regs)
            self._cur = t
            cpu.pc = t.regs["pc"] & 0xFFFFFFFF
            cpu.npc = (cpu.pc + 4) & 0xFFFFFFFF
            n = self._run_thread(t, min(self.QUANTUM, max_steps - steps))
            steps += n
            if t.state == "run":              # quantum expired -> back to ready
                t.state = "ready"
        return steps

    def _run_thread(self, t, budget):
        """Run one thread until it blocks, dies, exhausts its quantum, or
        the frame ends. Mirrors the single-thread run_frame block loop."""
        cpu = self.cpu
        hstubs = self.stubs
        blocks = cpu._blocks
        pc = cpu.pc & 0xFFFFFFFF
        steps = 0
        blocked = False
        try:
            while steps < budget and not self.frame_done and cpu.running:
                if t.state != "run":          # blocked or dead inside an HLE call
                    blocked = True
                    break
                if pc & 3:
                    raise CpuError("PC not aligned: 0x%08X" % pc)
                fn = hstubs.get(pc)
                if fn is not None:
                    newpc = self.call(fn, pc)
                    steps += 2
                    if newpc is not None:
                        pc = newpc & 0xFFFFFFFF
                    else:
                        pc = cpu.r[31] & 0xFFFFFFFF
                    continue
                blk = blocks.get(pc)
                if blk is None:
                    blk = cpu._compile_block(pc)
                ret = blk[0]()
                pc = ret[0]
                steps += ret[1]
        finally:
            t.regs = _thread_state(cpu)
            t.regs["pc"] = pc & 0xFFFFFFFF
            cpu.pc = pc & 0xFFFFFFFF
            cpu.npc = (pc + 4) & 0xFFFFFFFF
            cpu.steps += steps
            self._cur = t if not blocked else self._cur
        if blocked:
            t.regs["pc"] = pc & 0xFFFFFFFF
            self._cur = None    # thread parked; scheduler picks another
        return steps

    def _alloc_stack(self, size):
        """Allocate a thread stack from the descending stack heap."""
        size = max(4096, ((size or 4096) + 0xFF) & ~0xFF)
        self._stack_top -= size
        return self._stack_top

    # ---------------------------------------------------- thread imports ---
    def h_sceKernelCreateThread(self):
        a = self._args(6)
        name = self._cstr(a[0])[:31] if a[0] else "thread"
        prio = a[2] if a[2] else 0x20
        stack_size = a[3]
        stack_top = self._alloc_stack(stack_size)
        t = PspThread(self._next_tid, name, a[1], prio, stack_top)
        t.stack_size = stack_size
        self._next_tid += 1
        self.threads[t.tid] = t     # DORMANT until StartThread
        self.cpu.r[2] = t.tid
        return None

    def h_sceKernelStartThread(self):
        a = self._args(3)
        t = self.threads.get(a[0])
        if t is None:
            self.cpu.r[2] = 0x800201CB   # SCE_KERNEL_ERROR_UNKNOWN_THID
            return None
        arglen = min(a[1], 4096) if a[1] else 0
        argp = a[2]
        sp = t.stack_top
        if arglen:
            sp = (t.stack_top - arglen) & 0xFFFFFFF0
            off = self._buf_off(sp, arglen)
            src = self._buf_off(argp, arglen)
            if off is not None and src is not None:
                off[0][off[1]:off[1] + arglen] = \
                    bytes(src[0][src[1]:src[1] + arglen])
        if t.state not in ("dormant",):
            self.cpu.r[2] = 0x80020209
            return None
        t.regs = _fresh_state()
        t.regs["pc"] = t.entry
        Rn = t.regs["r"]
        Rn[29] = (sp - 64) & 0xFFFFFFFF
        Rn[4] = arglen
        Rn[5] = sp
        Rn[6] = 0
        Rn[7] = 0
        Rn[31] = 0     # thread entry returns nowhere; ExitThread ends it
        t.state = "ready"
        self._rr_seq = self._rr_seq + 1
        t.rseq = self._rr_seq
        self.cpu.r[2] = 0
        return None

    def h_sceKernelDeleteThread(self):
        a = self._args(1)
        t = self.threads.get(a[0])
        if t is not None and t is not self._cur and t.state != "run":
            del self.threads[a[0]]
        return None

    def _exit_current(self):
        t = self._cur
        self.exit_status = _s32(self.cpu.r[4])
        if t is not None:
            t.state = "dead"
            self._cur = None
        else:
            # legacy single-thread path (HLE used without the scheduler)
            self.parked = True
            self.cpu.frame_done = True
            return
        # wake threads waiting on this thread's end
        for x in self.threads.values():
            if x.state == "wait" and x.wait_kind == "threadend" \
                    and x.wait_id == t.tid:
                x.state = "ready"
                self._rr_seq += 1
                x.rseq = self._rr_seq
        alive = [x for x in self.threads.values()
                 if x.state in ("run", "ready", "wait")]
        if not alive:
            self.parked = True   # whole app finished
            self.cpu.frame_done = True
        elif t is not None and t.name == "main" and len(self.threads) <= 1:
            self.parked = True
            self.cpu.frame_done = True

    def h_sceKernelExitThread(self):
        self._exit_current()
        return None

    def h_sceKernelExitDeleteThread(self):
        t = self._cur
        if t is not None:
            self.threads.pop(t.tid, None)
        self._exit_current()
        return None

    def h_sceKernelSleepThread(self):
        t = self._cur
        if t is None:
            self.cpu.frame_done = True
            return None
        t.state = "wait"
        t.wait_kind = "sleep"
        return None

    def h_sceKernelSleepThreadCB(self):
        return self.h_sceKernelSleepThread()

    def h_sceKernelWakeupThread(self):
        a = self._args(1)
        t = self.threads.get(a[0])
        if t is not None and t.state == "wait" and t.wait_kind == "sleep":
            t.state = "ready"
            self._rr_seq = self._rr_seq + 1
            t.rseq = self._rr_seq
            self.cpu.r[2] = 0
        else:
            self.cpu.r[2] = 0x80020200
        return None

    def h_sceKernelDelayThread(self):
        t = self._cur
        a = self._args(1)
        if t is None:
            self.cpu.frame_done = True   # legacy path: 1 frame per delay
            return None
        t.state = "wait"
        t.wait_kind = "delay"
        t.wake_frame = self._frame_index + max(1, a[0] // self.USEC_PER_FRAME)
        return None

    def h_sceKernelDelayThreadCB(self):
        return self.h_sceKernelDelayThread()

    def h_sceKernelSuspendThread(self):
        a = self._args(1)
        t = self.threads.get(a[0])
        if t is not None and t.state in ("ready", "run", "wait"):
            t.suspend_depth += 1
            if t.state != "wait":
                t.prev_state = t.state
                t.state = "suspended"
            self.cpu.r[2] = 0
        else:
            self.cpu.r[2] = 0x80020200
        return None

    def h_sceKernelResumeThread(self):
        a = self._args(1)
        t = self.threads.get(a[0])
        if t is not None and t.state == "suspended":
            t.suspend_depth = max(0, t.suspend_depth - 1)
            if t.suspend_depth == 0:
                t.state = t.prev_state or "ready"
            self.cpu.r[2] = 0
        else:
            self.cpu.r[2] = 0
        return None

    def h_sceKernelTerminateDeleteThread(self):
        a = self._args(1)
        t = self.threads.get(a[0])
        if t is not None:
            if t is self._cur:
                self._exit_current()
            else:
                del self.threads[a[0]]
        self.cpu.r[2] = 0
        return None

    def h_sceKernelTerminateThread(self):
        a = self._args(1)
        t = self.threads.get(a[0])
        if t is not None and t is not self._cur:
            t.state = "dead"
        self.cpu.r[2] = 0
        return None

    def h_sceKernelGetThreadId(self):
        self.cpu.r[2] = self._cur.tid if self._cur is not None \
            else self._next_tid - 1
        return None

    def h_sceKernelGetThreadCurrentPriority(self):
        self.cpu.r[2] = self._cur.prio if self._cur is not None else 0x20
        return None

    def h_sceKernelChangeThreadPriority(self):
        a = self._args(2)
        t = self.threads.get(a[0])
        if t is not None:
            t.prio = a[1]
        return None

    def h_sceKernelWaitThreadEnd(self):
        a = self._args(2)
        t = self.threads.get(a[0])
        cur = self._cur
        if t is not None and cur is not None and t.state != "dead":
            cur.state = "wait"
            cur.wait_kind = "threadend"
            cur.wait_id = a[0]
        return None

    def h_sceKernelReferThreadStatus(self):
        a = self._args(2)
        if a[1]:
            off = self._buf_off(a[1], 96)
            if off is not None:
                off[0][off[1]:off[1] + 96] = bytes(96)
        self.cpu.r[2] = 0
        return None

    def h_sceKernelCreateCallback(self):
        self.cpu.r[2] = 0x51
        return None

    def h_sceKernelGetSystemTimeWide(self):
        self.cpu.r[2] = int((time.monotonic() - self._t0) * 1000000) & 0xFFFFFFFF
        return None

    def h_sceKernelGetSystemTimeLow(self):
        self.cpu.r[2] = int((time.monotonic() - self._t0) * 1000000) & 0xFFFFFFFF
        return None

    # ------------------------------------------------- sync primitives ----
    def h_sceKernelCreateSema(self):
        a = self._args(5)
        self._uid += 1
        self.semas[self._uid] = {"count": a[2], "max": a[3] or 1,
                                 "init": a[2], "name": self._cstr(a[0])[:31]}
        self.cpu.r[2] = self._uid
        return None

    def h_sceKernelDeleteSema(self):
        a = self._args(1)
        self.semas.pop(a[0], None)
        for t in self.threads.values():
            if t.state == "wait" and t.wait_kind == "sema" \
                    and t.wait_id == a[0]:
                t.state = "ready"
        return None

    def _sema_take(self, sid, t):
        s = self.semas.get(sid)
        if s is None:
            self.cpu.r[2] = 0x800201C9
            return False
        if s["count"] > 0:
            s["count"] -= 1
            self.cpu.r[2] = 0
            return True
        if t is None:
            self.cpu.r[2] = 0x800201C9   # would block (poll)
            return False
        t.state = "wait"
        t.wait_kind = "sema"
        t.wait_id = sid
        return False

    def h_sceKernelWaitSema(self):
        self._sema_take(self._args(2)[0], self._cur)
        return None

    def h_sceKernelWaitSemaCB(self):
        return self.h_sceKernelWaitSema()

    def h_sceKernelPollSema(self):
        self._sema_take(self._args(2)[0], None)
        return None

    def h_sceKernelSignalSema(self):
        a = self._args(2)
        s = self.semas.get(a[0])
        if s is None:
            self.cpu.r[2] = 0x800201C9
            return None
        s["count"] = min(s["max"], s["count"] + a[1])
        # wake one waiting thread per unit signaled
        for _ in range(a[1]):
            waiter = None
            for t in sorted(self.threads.values(),
                            key=lambda x: (x.prio, x.rseq)):
                if t.state == "wait" and t.wait_kind == "sema" \
                        and t.wait_id == a[0]:
                    waiter = t
                    break
            if waiter is None:
                break
            waiter.state = "ready"
            self._rr_seq = self._rr_seq + 1
            waiter.rseq = self._rr_seq
            s["count"] -= 1
        self.cpu.r[2] = 0
        return None

    def h_sceKernelReferSemaStatus(self):
        return None

    def h_sceKernelCreateEventFlag(self):
        a = self._args(4)
        self._uid += 1
        self.flags[self._uid] = {"bits": a[2], "name": self._cstr(a[0])[:31]}
        self.cpu.r[2] = self._uid
        return None

    def h_sceKernelDeleteEventFlag(self):
        a = self._args(1)
        self.flags.pop(a[0], None)
        return None

    def _flag_check(self, pat, need, mode):
        if mode == 1:                # OR
            return (pat & need) != 0, pat & need
        return (pat & need) == need, pat & need   # AND (mode 0/2)

    def h_sceKernelSetEventFlag(self):
        a = self._args(2)
        f = self.flags.get(a[0])
        if f is None:
            self.cpu.r[2] = 0x800201C9
            return None
        f["bits"] |= a[1]
        for t in sorted(self.threads.values(), key=lambda x: (x.prio, x.rseq)):
            if t.state == "wait" and t.wait_kind == "flag" \
                    and t.wait_id == a[0]:
                ok, got = self._flag_check(f["bits"], t.wait_need, t.wait_mode)
                if ok:
                    t.state = "ready"
                    self._rr_seq = self._rr_seq + 1
                    t.rseq = self._rr_seq
                    if t.out_ptr:
                        off = self._buf_off(t.out_ptr, 4)
                        if off is not None:
                            struct.pack_into("<I", off[0], off[1], got)
        self.cpu.r[2] = 0
        return None

    def h_sceKernelClearEventFlag(self):
        a = self._args(2)
        f = self.flags.get(a[0])
        if f is not None:
            f["bits"] &= ~(a[1] & 0xFFFFFFFF) & 0xFFFFFFFF
        return None

    def _flag_wait(self, cb=False):
        a = self._args(5)
        f = self.flags.get(a[0])
        t = self._cur
        if f is None or t is None:
            self.cpu.r[2] = 0x800201C9
            return None
        ok, got = self._flag_check(f["bits"], a[1], a[2])
        if ok:
            if a[4]:
                off = self._buf_off(a[4], 4)
                if off is not None:
                    struct.pack_into("<I", off[0], off[1], got)
            self.cpu.r[2] = 0
            return None
        t.state = "wait"
        t.wait_kind = "flag"
        t.wait_id = a[0]
        t.wait_need = a[1]
        t.wait_mode = a[2]
        t.out_ptr = a[4]
        return None

    def h_sceKernelWaitEventFlag(self):
        return self._flag_wait()

    def h_sceKernelWaitEventFlagCB(self):
        return self._flag_wait()

    def h_sceKernelReferEventFlagStatus(self):
        return None

    # ---- async IO: complete the request synchronously (retail games fire
    # OpenAsync/ReadAsync then WaitAsync; we just do the work immediately)
    def h_sceIoOpenAsync(self):
        return self.h_sceIoOpen()

    def h_sceIoReadAsync(self):
        return self.h_sceIoRead()

    def h_sceIoLseekAsync(self):
        return self.h_sceIoLseek()

    def h_sceIoWaitAsync(self):
        self.cpu.r[2] = 0
        return None

    def h_sceIoWaitAsyncCB(self):
        self.cpu.r[2] = 0
        return None

    def h_sceIoPollAsync(self):
        self.cpu.r[2] = 0
        return None

    def h_sceIoChangeAsyncPriority(self):
        return None

    def h_sceKernelPrintf(self):
        a = self._args(1)
        text = self._cstr(a[0], 512)
        self.stdout.append(text)
        if len(self.stdout) > 40:
            del self.stdout[: len(self.stdout) - 40]
        self.cpu.r[2] = 0
        return None

    def h_sceKernelCheckCallback(self):
        self.cpu.r[2] = 0
        return None

    def h_sceKernelCreateFpl(self):
        self.cpu.r[2] = self._uid + 1
        self._uid += 1
        return None

    def h_sceKernelAllocateFpl(self):
        a = self._args(2)
        addr = (self._heap + 0xFF) & ~0xFF
        self._heap = addr + 0x400
        self.cpu.r[2] = 0x09800000 + addr
        return None

    def h_sceKernelFreeFpl(self):
        self.cpu.r[2] = 0
        return None

    def h_sceKernelDeleteFpl(self):
        return None

    def h_sceKernelSuspendDispatchThread(self):
        self.cpu.r[2] = 1   # fake saved dispatch state
        return None

    def h_sceKernelResumeDispatchThread(self):
        return None

    def h_sceKernelLoadExec(self):
        # reboot request: pretend success (games only do this on exit)
        self.cpu.r[2] = 0
        return None

    def h_sceKernelIsCpuIntrEnable(self):
        self.cpu.r[2] = 1
        return None

    # ---- display / GE / power extras
    def h_sceDisplayGetVcount(self):
        self.cpu.r[2] = self._frame_index & 0xFFFFFFFF
        return None

    def h_sceDisplayGetFramePerSec(self):
        import struct as _st
        self.cpu.r[2] = _st.unpack("<I", _st.pack("<f", 59.9424))[0]
        return None

    def h_sceGeEdramGetSize(self):
        self.cpu.r[2] = 0x00200000   # 2 MB eDRAM
        return None

    def h_sceGeEdramSetAddrTranslation(self):
        return None

    def h_sceGeContinue(self):
        return None

    def h_sceCtrlSetIdleCancelThreshold(self):
        return None

    def h_scePowerSetClockFrequency350(self):
        return None

    def h_scePowerRegisterCallback(self):
        self.cpu.r[2] = self._uid + 1
        self._uid += 1
        return None

    def h_scePowerUnregisterCallback(self):
        return None

    def h_sceUmdWaitDriveStatWithTimer(self):
        self.cpu.r[2] = 0
        return None


    def h_sceKernelCreateLwMutex(self):
        return None

    def h_sceKernelDeleteLwMutex(self):
        return None

    def h_sceKernelLockLwMutex(self):
        return None

    def h_sceKernelUnlockLwMutex(self):
        return None

    def h_sceKernelCreateMutex(self):
        self.cpu.r[2] = 0x80
        return None

    def h_sceKernelDeleteMutex(self):
        return None

    def h_sceKernelLockMutex(self):
        return None

    def h_sceKernelUnlockMutex(self):
        return None

    # ---------------------------------------------------------- sysmem -----
    def h_sceKernelMaxFreeMemSize(self):
        self.cpu.r[2] = 0x00E00000  # ~14 MB of user heap
        return None

    def h_sceKernelAllocPartitionMemory(self):
        a = self._args(5)
        size = a[1]
        addr = (self._heap + 0xFF) & ~0xFF
        self._heap = addr + max(16, size)
        if self._heap > 0x00700000:  # heap lives at 0x09800000: stay inside RAM
            self.cpu.r[2] = 0x80000000  # out of memory
            return None
        self._blocks[len(self._blocks) + 1] = 0x09800000 + addr
        self.cpu.r[2] = len(self._blocks)
        return None

    def h_sceKernelFreePartitionMemory(self):
        return None

    def h_sceKernelGetBlockHeadAddr(self):
        a = self._args(1)
        self.cpu.r[2] = self._blocks.get(a[0], 0x09800000)
        return None

    def h_sceKernelTotalFreeMemSize(self):
        self.cpu.r[2] = 0x00E00000
        return None

    # -------------------------------------------------------------- io -----
    def _host_path(self, addr):
        p = self._cstr(addr)
        low = p.lower()
        for pre in ("ms0:/", "ms0:", "ef0:/", "ef0:"):
            if low.startswith(pre):
                rel = p[len(pre):].lstrip("/")
                base = self.root_dir or "."
                return os.path.join(base, "memstick", rel)
        return None  # unsupported device - caller reports not-found

    def _split_path(self, addr):
        """(device, relative path) for a guest path; device is 'disc0'
        (mounted image), 'host' (ms0:/ef0:) or None (unknown)."""
        p = self._cstr(addr)
        low = p.lower()
        for pre in ("disc0:/", "disc0:"):
            if low.startswith(pre):
                return "disc0", p[len(pre):].lstrip("/")
        for pre in ("ms0:/", "ms0:", "ef0:/", "ef0:"):
            if low.startswith(pre):
                return "host", p[len(pre):].lstrip("/")
        return None, p

    def _next_fd(self):
        return max(4, len(self._fds) + 4)

    @staticmethod
    def _stat_bytes(mode, size):
        # SceIoStat: mode, attr, size(u64), st_ctime/atime/mtime (16 each)
        return struct.pack("<IIQ", mode, 0, size) + bytes(48)

    def h_sceIoOpen(self):
        a = self._args(3)
        dev, rel = self._split_path(a[0])
        if dev == "disc0":
            if self.iso is None:
                self.cpu.r[2] = 0x80020321  # no image mounted
                return None
            try:
                rec = self.iso.find(rel)
                if rec.get("dir"):
                    self.cpu.r[2] = 0x80020321
                    return None
                f = _IsoFile(self.iso, rec["lba"], rec["size"])
            except IsoError:
                self.cpu.r[2] = 0x80020321
                return None
            fd = self._next_fd()
            self._fds[fd] = f
            self.cpu.r[2] = fd
            return None
        hp = self._host_path(a[0])
        if hp is None:
            self.cpu.r[2] = 0x80020321  # SCE_KERNEL_ERROR_NODEV
            return None
        flags = a[1]
        try:
            os.makedirs(os.path.dirname(hp) or ".", exist_ok=True)
            if flags & 0x0300:  # create/trunc
                f = open(hp, "w+b" if flags & 0x0200 else "r+b" if os.path.exists(hp) else "w+b")
            else:
                f = open(hp, "rb")
        except OSError:
            self.cpu.r[2] = 0x80020321
            return None
        fd = self._next_fd()
        self._fds[fd] = f
        self.cpu.r[2] = fd
        return None

    def h_sceIoClose(self):
        a = self._args(1)
        f = self._fds.pop(a[0], None)
        if f is not None:
            try:
                f.close()
            except OSError:
                pass
        self.cpu.r[2] = 0
        return None

    def h_sceIoRead(self):
        a = self._args(3)
        f = self._fds.get(a[0])
        if f is None:
            self.cpu.r[2] = 0
            return None
        data = f.read(a[2])
        off = self._buf_off(a[1], len(data))
        if off is not None:
            off[0][off[1]:off[1] + len(data)] = data
        self.cpu.r[2] = len(data)
        return None

    def h_sceIoWrite(self):
        a = self._args(3)
        if a[0] in (1, 2):  # stdout / stderr
            data = b""
            src = self._buf_off(a[1], min(a[2], 8192))
            if src is not None:
                data = bytes(src[0][src[1]:src[1] + min(a[2], 8192)])
            text = data.decode("utf-8", "replace")
            self.stdout.append(text)
            if len(self.stdout) > 40:
                del self.stdout[: len(self.stdout) - 40]
            self.cpu.r[2] = a[2]
            return None
        f = self._fds.get(a[0])
        if f is None:
            self.cpu.r[2] = 0
            return None
        src = self._buf_off(a[1], a[2])
        data = bytes(src[0][src[1]:src[1] + a[2]]) if src is not None else b""
        try:
            f.write(data)
            self.cpu.r[2] = a[2]
        except OSError:
            self.cpu.r[2] = 0
        return None

    def h_sceIoLseek(self):
        a = self._args(4)
        f = self._fds.get(a[0])
        if f is None:
            self.cpu.r[2] = 0
            return None
        off64 = a[1] | (self.m.r32(self.cpu.r[29] + 16) << 32)  # 64-bit offset on stack
        if a[1] & 0x80000000:
            off64 = _s32(a[1])
        f.seek(off64, {0: 0, 1: 1, 2: 2}.get(a[2], 0))
        self.cpu.r[2] = f.tell() & 0xFFFFFFFF
        return None

    def h_sceIoLseek32(self):
        a = self._args(3)
        f = self._fds.get(a[0])
        if f is None:
            self.cpu.r[2] = 0
            return None
        f.seek(_s32(a[1]), {0: 0, 1: 1, 2: 2}.get(a[2], 0))
        self.cpu.r[2] = f.tell() & 0xFFFFFFFF
        return None

    def h_sceIoGetstat(self):
        a = self._args(2)
        dev, rel = self._split_path(a[0])
        if dev == "disc0":
            if self.iso is None:
                self.cpu.r[2] = 0x80020321
                return None
            try:
                rec = self.iso.find(rel)
            except IsoError:
                self.cpu.r[2] = 0x80020321
                return None
            mode = 0x11FF if rec.get("dir") else 0x21FF
            data = self._stat_bytes(mode, rec["size"])
            off = self._buf_off(a[1], len(data))
            if off is not None:
                off[0][off[1]:off[1] + len(data)] = data
            self.cpu.r[2] = 0
            return None
        hp = self._host_path(a[0])
        if hp is None or not os.path.exists(hp):
            self.cpu.r[2] = 0x80020321
            return None
        st = os.stat(hp)
        mode = 0x21FF if os.path.isfile(hp) else 0x11FF  # SCE_S_IFREG/IFDIR | 0777
        data = self._stat_bytes(mode, st.st_size)
        off = self._buf_off(a[1], len(data))
        if off is not None:
            off[0][off[1]:off[1] + len(data)] = data
        self.cpu.r[2] = 0
        return None

    def h_sceIoChstat(self):
        return None

    def h_sceIoRemove(self):
        a = self._args(1)
        hp = self._host_path(a[0])
        if hp:
            try:
                os.remove(hp)
            except OSError:
                pass
        return None

    def h_sceIoMkdir(self):
        a = self._args(2)
        hp = self._host_path(a[0])
        if hp:
            try:
                os.makedirs(hp, exist_ok=True)
            except OSError:
                pass
        return None

    def h_sceIoRmdir(self):
        a = self._args(1)
        hp = self._host_path(a[0])
        if hp:
            try:
                os.rmdir(hp)
            except OSError:
                pass
        return None

    def h_sceIoChdir(self):
        return None

    def h_sceIoRename(self):
        return None

    def h_sceIoDevctl(self):
        self.cpu.r[2] = 0x80020321
        return None

    def h_sceIoAssign(self):
        return None

    def h_sceIoUnassign(self):
        return None

    def h_sceIoDopen(self):
        a = self._args(1)
        dev, rel = self._split_path(a[0])
        if dev == "disc0":
            if self.iso is None:
                self.cpu.r[2] = 0x80020321
                return None
            try:
                entries = [(n, d, s) for n, d, _lba, s in self.iso.listdir(rel)]
            except IsoError:
                self.cpu.r[2] = 0x80020321
                return None
            did = len(self._dirs) + 1
            self._dirs[did] = entries
            self._dir_paths[did] = "disc0:/" + rel
            self.cpu.r[2] = did
            return None
        hp = self._host_path(a[0])
        if hp is None or not os.path.isdir(hp):
            self.cpu.r[2] = 0x80020321
            return None
        did = len(self._dirs) + 1
        self._dirs[did] = [(n, os.path.isdir(os.path.join(hp, n)),
                            os.path.getsize(os.path.join(hp, n))
                            if os.path.exists(os.path.join(hp, n)) else 0)
                           for n in sorted(os.listdir(hp))]
        self._dir_paths[did] = hp
        self.cpu.r[2] = did
        return None

    def h_sceIoDread(self):
        a = self._args(2)
        entries = self._dirs.get(a[0])
        if not entries:
            self.cpu.r[2] = 0  # end of directory
            return None
        name, is_dir, size = entries.pop(0)
        mode = 0x11FF if is_dir else 0x21FF
        rec = self._stat_bytes(mode, size)
        rec = rec + name.encode("utf-8", "replace")[:250].ljust(256, b"\x00") + b"\x00" * 4
        off = self._buf_off(a[1], len(rec))
        if off is not None:
            off[0][off[1]:off[1] + len(rec)] = rec
        self.cpu.r[2] = 1
        return None

    def h_sceIoDclose(self):
        self._dirs.pop(self.cpu.r[4], None)
        return None

    # ----------------------------------------------------------- stdio -----
    def h_sceKernelStdout(self):
        self.cpu.r[2] = 1
        return None

    def h_sceKernelStderr(self):
        self.cpu.r[2] = 2
        return None

    def h_sceKernelStdin(self):
        self.cpu.r[2] = 0
        return None

    # ------------------------------------------------------ module/exit ----
    def h_sceKernelExitGame(self):
        self.parked = True
        self.exit_status = 0
        self.cpu.frame_done = True
        return None

    def h_sceKernelExitGameWithStatus(self):
        self.parked = True
        self.exit_status = _s32(self.cpu.r[4])
        self.cpu.frame_done = True
        return None

    def h_sceKernelRegisterExitCallback(self):
        return None

    def h_sceKernelLoadModule(self):
        self.cpu.r[2] = 0x80020130  # SCE_KERNEL_ERROR_UNSUPPORTED_PRX_TYPE
        return None

    def h_sceKernelLoadModuleByID(self):
        self.cpu.r[2] = 0x80020130
        return None

    def h_sceKernelStartModule(self):
        self.cpu.r[2] = 2
        return None

    def h_sceKernelStopModule(self):
        return None

    def h_sceKernelUnloadModule(self):
        return None

    def h_sceKernelSelfStopUnloadModule(self):
        self.parked = True
        self.cpu.frame_done = True
        return None

    def h_sceKernelCpuSuspendIntr(self):
        self.cpu.r[2] = 0
        return None

    def h_sceKernelCpuResumeIntr(self):
        return None

    # ----------------------------------------------------------- power -----
    def h_scePowerSetClockFrequency(self):
        return None

    def h_scePowerSetCpuClockFrequency(self):
        return None

    def h_scePowerSetBusClockFrequency(self):
        return None

    def h_scePowerGetCpuClockFrequency(self):
        self.cpu.r[2] = 333
        return None

    def h_scePowerGetBusClockFrequency(self):
        self.cpu.r[2] = 166
        return None

    def h_scePowerIsPowerOnline(self):
        self.cpu.r[2] = 1
        return None

    def h_scePowerIsBatteryExist(self):
        self.cpu.r[2] = 1
        return None

    def h_scePowerIsBatteryCharging(self):
        return None

    def h_scePowerGetBatteryLifePercent(self):
        self.cpu.r[2] = 88
        return None

    def h_scePowerGetBatteryLifeTime(self):
        self.cpu.r[2] = 200
        return None

    def h_scePowerLock(self):
        self.cpu.r[2] = 1
        return None

    def h_scePowerUnlock(self):
        self.cpu.r[2] = 1
        return None

    # ------------------------------------------------------------- rtc -----
    def h_sceRtcGetTickResolution(self):
        self.cpu.r[2] = 1000000
        return None

    def h_sceRtcGetCurrentTick(self):
        a = self._args(1)
        us = int((time.monotonic() - self._t0) * 1000000)
        off = self._buf_off(a[0], 8)
        if off is not None:
            off[0][off[1]:off[1] + 8] = struct.pack("<Q", us)
        return None

    def h_sceRtcGetCurrentClockLocalTime(self):
        a = self._args(1)
        t = time.localtime()
        rec = struct.pack("<HHHHHHHHI", t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour,
                          t.tm_min, t.tm_sec, t.tm_yday, t.tm_isdst, 0)
        off = self._buf_off(a[0], 16)
        if off is not None:
            off[0][off[1]:off[1] + 16] = rec
        return None

    # ----------------------------------------------------------- utils -----
    def h_sceKernelUtilsMt19937Init(self):
        a = self._args(1)
        self._rng = _mt19937(a[0] or 5489)
        return None

    def h_sceKernelUtilsMt19937UInt(self):
        self.cpu.r[2] = self._rng() if self._rng else 0
        return None

    def h_sceKernelLibcGettimeofday(self):
        a = self._args(2)
        us = int((time.monotonic() - self._t0) * 1000000)
        rec = struct.pack("<II", us // 1000000, us % 1000000)
        off = self._buf_off(a[0], 8)
        if off is not None:
            off[0][off[1]:off[1] + 8] = rec
        return None

    def h_sceKernelLibcTime(self):
        self.cpu.r[2] = 1729400000  # a fixed, sane epoch time
        return None

    def h_sceKernelDcacheWritebackAll(self):
        return None

    def h_sceKernelDcacheWritebackRange(self):
        return None

    def h_sceKernelDcacheInvalidateRange(self):
        return None

    def h_sceKernelIcacheInvalidateRange(self):
        return None

    # --------------------------------------- benign: ge/audio/net/usb/etc --
    def h_sceGeEdramGetAddr(self):
        self.cpu.r[2] = 0x04000000
        return None

    def h_sceGeListEnQueue(self):
        self.uses_ge = True
        a = self._args(4)
        if self.ge is None:
            self.ge = GeEngine(self)
        try:
            self.ge.enqueue(a[0], a[1])
        except Exception:
            pass
        self.cpu.r[2] = 1
        return None

    def h_sceGeListEnQueueHead(self):
        return self.h_sceGeListEnQueue()

    def h_sceGeListUpdateStallAddr(self):
        return None

    def h_sceGeListSync(self):
        self.cpu.r[2] = 0   # lists complete synchronously
        return None

    def h_sceGeDrawSync(self):
        self.cpu.r[2] = 0
        return None

    def h_sceGeSetCallback(self):
        self.cpu.r[2] = 0x90
        return None

    def h_sceGeUnsetCallback(self):
        return None

    def h_sceAudioChReserve(self):
        self.cpu.r[2] = 8
        return None

    def h_sceAudioChRelease(self):
        self.cpu.r[2] = 0
        return None

    def h_sceAudioOutputPannedBlocking(self):
        return None

    def h_sceAudioOutputPanned(self):
        return None

    def h_sceNetInit(self):
        return None

    def h_sceNetTerm(self):
        return None

    def h_sceNetApctlInit(self):
        self.cpu.r[2] = 0
        return None

    def h_sceNetApctlTerm(self):
        return None

    def h_sceNetApctlGetInfo(self):
        self.cpu.r[2] = 0x80010000
        return None

    def h_sceNetApctlGetState(self):
        self.cpu.r[2] = 0
        return None

    def h_sceNetInetInit(self):
        return None

    def h_sceNetInetTerm(self):
        return None

    def h_sceUmdCheckMedium(self):
        return None

    def h_sceUmdGetDiscInfo(self):
        self.cpu.r[2] = 0x80010000
        return None

    def h_sceUmdActivate(self):
        return None

    def h_sceUmdDeactivate(self):
        return None

    def h_sceUmdGetDriveStat(self):
        self.cpu.r[2] = 0x10  # ready
        return None

    def h_sceUmdWaitDriveStat(self):
        return None

    def h_sceRegOpenRegistry(self):
        self.cpu.r[2] = 0x7
        return None

    def h_sceRegCloseRegistry(self):
        return None

    def h_sceRegOpenCategory(self):
        self.cpu.r[2] = 0x80020321
        return None

    def h_sceRegCloseCategory(self):
        return None

    def h_sceRegFlushRegistry(self):
        return None

    def h_sceRegFlushCategory(self):
        return None

    def h_sceRegGetKeyInfo(self):
        self.cpu.r[2] = 0x80020321
        return None

    def h_sceRegGetKeyValue(self):
        self.cpu.r[2] = 0x80020321
        return None

    def h_sceUtilityGetSystemParamInt(self):
        a = self._args(2)
        val = 1  # PSP_SYSTEMPARAM_INT_PARAM? benign default
        off = self._buf_off(a[1], 4)
        if off is not None:
            off[0][off[1]:off[1] + 4] = struct.pack("<I", val)
        return None

    def h_sceUtilityLoadModule(self):
        return None

    def h_sceUtilityUnloadModule(self):
        return None

    def h_sceUtilityNetconfInitStart(self):
        self.cpu.r[2] = 0x80020321
        return None

    def h_sceUtilityOskInitStart(self):
        self.cpu.r[2] = 0x80020321
        return None

    def h_sceUsbStart(self):
        self.cpu.r[2] = 0
        return None

    def h_sceUsbStop(self):
        return None

    def h_sceUsbGetState(self):
        self.cpu.r[2] = 0x80020321
        return None

    def h_sceUsbActivate(self):
        return None

    def h_sceUsbDeactivate(self):
        return None


def _mt19937(seed):
    """MT19937 generator (host-side, matches the PSP's algorithm)."""
    state = [0] * 624
    state[0] = seed & 0xFFFFFFFF
    for i in range(1, 624):
        state[i] = (1812433253 * (state[i - 1] ^ (state[i - 1] >> 30)) + i) & 0xFFFFFFFF
    idx = 624

    def gen():
        nonlocal idx
        while True:
            if idx >= 624:
                for i in range(624):
                    y = (state[i] & 0x80000000) | (state[(i + 1) % 624] & 0x7FFFFFFF)
                    state[i] = state[(i + 397) % 624] ^ (y >> 1)
                    if y & 1:
                        state[i] ^= 0x9908B0DF
                idx = 0
            y = state[idx]
            idx += 1
            y ^= y >> 11
            y ^= (y << 7) & 0x9D2C5680
            y ^= (y << 15) & 0xEFC60000
            y ^= y >> 18
            yield y & 0xFFFFFFFF

    g = gen()
    return lambda: next(g)


# ======================================================= kirk decryption ====
# The PSP's crypto engine ("kirk") and the encrypted-module loader, ported
# from open source implementations:
#   - kirk engine: Draan kirk-engine as vendored in PPSSPP (ext/libkirk),
#     GPLv3 - keyvault, kirk1 key, CMD1 / CMD7 semantics
#   - module decryption: pspdecrypt PrxDecrypter.cpp (John-K fork), GPLv2+ -
#     ~PSP header layout, per-tag key tables, decrypt types 0 / 1 / 2
#   - loader flow: PPSSPP sceKernelModule.cpp - how a decrypted ~PSP module
#     becomes an ELF (gzip payload, or a plain ELF behind the header)
# Everything is pure Python on the stdlib: AES-128 is implemented from
# scratch (tables generated from GF(2^8) math, no hardcoded S-box), SHA-1
# comes from hashlib. This is what lets retail EBOOT.BIN payloads - the
# ones the PSP ships encrypted - unpack into a loadable ELF.

PSP_MAGIC = b"~PSP"
PSP_HEADER_SIZE = 0x150  # ~PSP module header


def _build_aes_tables():
    """Generate every AES-128 lookup table from GF(2^8) math (poly 0x11B).

    Returns (sbox, inv_sbox, te0..te3, td0..td3) with te*/td* as u32 T-tables
    (MSB-first packing, rotation-baked for MixColumns / InvMixColumns)."""
    # log/antilog over GF(2^8), generator 3 (2 is not primitive here)
    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x = x ^ ((x << 1) ^ 0x11B if x & 0x80 else (x << 1)) & 0x1FF
    for i in range(255, 512):
        exp[i] = exp[i - 255]

    def mul(a, b):
        if a == 0 or b == 0:
            return 0
        return exp[log[a] + log[b]]

    def rotl8(v, n):
        return ((v << n) | (v >> (8 - n))) & 0xFF

    sbox = bytearray(256)
    for i in range(256):
        inv = exp[255 - log[i]] if i else 0
        sbox[i] = (inv ^ rotl8(inv, 1) ^ rotl8(inv, 2) ^ rotl8(inv, 3)
                   ^ rotl8(inv, 4) ^ 0x63)
    inv_sbox = bytearray(256)
    for i, s in enumerate(sbox):
        inv_sbox[s] = i

    te0 = [0] * 256
    for i, s in enumerate(sbox):
        te0[i] = ((mul(s, 2) << 24) | (s << 16) | (s << 8) | mul(s, 3))
    te1 = [((v & 0xFF) << 24) | (v >> 8) for v in te0]
    te2 = [((v & 0xFFFF) << 16) | (v >> 16) for v in te0]
    te3 = [((v & 0xFFFFFF) << 8) | (v >> 24) for v in te0]

    td0 = [0] * 256
    for i, s in enumerate(inv_sbox):
        td0[i] = ((mul(s, 14) << 24) | (mul(s, 9) << 16)
                  | (mul(s, 13) << 8) | mul(s, 11))
    td1 = [((v & 0xFF) << 24) | (v >> 8) for v in td0]
    td2 = [((v & 0xFFFF) << 16) | (v >> 16) for v in td0]
    td3 = [((v & 0xFFFFFF) << 8) | (v >> 24) for v in td0]
    return (bytes(sbox), bytes(inv_sbox), te0, te1, te2, te3,
            td0, td1, td2, td3)


_AES_SBOX, _AES_INV_SBOX, _TE0, _TE1, _TE2, _TE3, _TD0, _TD1, _TD2, _TD3 = (
    _build_aes_tables())
_AES_SBOX_B = bytes(_AES_SBOX)
_AES_INV_SBOX_B = bytes(_AES_INV_SBOX)
_AES_RCON = [0x00, 0x01]  # indexed by i//4; Rcon[1]=01, doubling after
while len(_AES_RCON) < 12:
    r = _AES_RCON[-1]
    _AES_RCON.append(((r << 1) ^ 0x11B) & 0xFF if r & 0x80 else (r << 1) & 0xFF)


class Aes128:
    """AES-128 block cipher: key schedule + encrypt/decrypt one 16-byte
    block, plus zero-IV CBC and CMAC - exactly the modes kirk uses."""

    def __init__(self, key):
        if len(key) != 16:
            raise ValueError("AES-128 key must be 16 bytes")
        # key schedule: 44 u32 words, each word = one column (MSB = row 0)
        w = [int.from_bytes(key[i * 4:i * 4 + 4], "big") for i in range(4)]
        for i in range(4, 44):
            v = w[i - 1]
            if i % 4 == 0:
                v = ((v << 8) | (v >> 24)) & 0xFFFFFFFF  # RotWord
                v = (_AES_SBOX[(v >> 24) & 0xFF] << 24
                     | _AES_SBOX[(v >> 16) & 0xFF] << 16
                     | _AES_SBOX[(v >> 8) & 0xFF] << 8
                     | _AES_SBOX[v & 0xFF])  # SubWord
                v ^= _AES_RCON[i // 4] << 24
            w.append((w[i - 4] ^ v) & 0xFFFFFFFF)
        self.ek = w
        # decrypt schedule: reversed groups, middle ones fed through
        # InvMixColumns (the equivalent inverse cipher, FIPS-197 5.3.5)
        dk = [w[(10 - r) * 4 + c] for r in range(11) for c in range(4)]
        for g in range(1, 10):
            for c in range(4):
                dk[g * 4 + c] = self._inv_mix_word(dk[g * 4 + c])
        self.dk = dk

    def _inv_mix_word(self, wv):
        a = [(wv >> s) & 0xFF for s in (24, 16, 8, 0)]
        exp, log = _AES_MUL_EXP, _AES_MUL_LOG
        def m(a, b):
            return exp[log[a] + log[b]] if a and b else 0
        return ((m(14, a[0]) ^ m(11, a[1]) ^ m(13, a[2]) ^ m(9, a[3])) << 24
                | (m(9, a[0]) ^ m(14, a[1]) ^ m(11, a[2]) ^ m(13, a[3])) << 16
                | (m(13, a[0]) ^ m(9, a[1]) ^ m(14, a[2]) ^ m(11, a[3])) << 8
                | (m(11, a[0]) ^ m(13, a[1]) ^ m(9, a[2]) ^ m(14, a[3])))

    def encrypt_block(self, block):
        T0, T1, T2, T3, ek = _TE0, _TE1, _TE2, _TE3, self.ek
        b = int.from_bytes(block, "big")
        s = [b >> 96 & 0xFFFFFFFF ^ ek[0], b >> 64 & 0xFFFFFFFF ^ ek[1],
             b >> 32 & 0xFFFFFFFF ^ ek[2], b & 0xFFFFFFFF ^ ek[3]]
        for rnd in range(9):
            k = rnd * 4 + 4
            t0 = (T0[s[0] >> 24] ^ T1[(s[1] >> 16) & 0xFF]
                  ^ T2[(s[2] >> 8) & 0xFF] ^ T3[s[3] & 0xFF] ^ ek[k])
            t1 = (T0[s[1] >> 24] ^ T1[(s[2] >> 16) & 0xFF]
                  ^ T2[(s[3] >> 8) & 0xFF] ^ T3[s[0] & 0xFF] ^ ek[k + 1])
            t2 = (T0[s[2] >> 24] ^ T1[(s[3] >> 16) & 0xFF]
                  ^ T2[(s[0] >> 8) & 0xFF] ^ T3[s[1] & 0xFF] ^ ek[k + 2])
            t3 = (T0[s[3] >> 24] ^ T1[(s[0] >> 16) & 0xFF]
                  ^ T2[(s[1] >> 8) & 0xFF] ^ T3[s[2] & 0xFF] ^ ek[k + 3])
            s = (t0, t1, t2, t3)
        S = _AES_SBOX
        k = 40
        g0 = ((S[s[0] >> 24] << 24 | S[(s[1] >> 16) & 0xFF] << 16
               | S[(s[2] >> 8) & 0xFF] << 8 | S[s[3] & 0xFF]) ^ ek[k])
        g1 = ((S[s[1] >> 24] << 24 | S[(s[2] >> 16) & 0xFF] << 16
               | S[(s[3] >> 8) & 0xFF] << 8 | S[s[0] & 0xFF]) ^ ek[k + 1])
        g2 = ((S[s[2] >> 24] << 24 | S[(s[3] >> 16) & 0xFF] << 16
               | S[(s[0] >> 8) & 0xFF] << 8 | S[s[1] & 0xFF]) ^ ek[k + 2])
        g3 = ((S[s[3] >> 24] << 24 | S[(s[0] >> 16) & 0xFF] << 16
               | S[(s[1] >> 8) & 0xFF] << 8 | S[s[2] & 0xFF]) ^ ek[k + 3])
        return ((g0 << 96) | (g1 << 64) | (g2 << 32) | g3).to_bytes(16, "big")

    def decrypt_block(self, block):
        T0, T1, T2, T3, dk = _TD0, _TD1, _TD2, _TD3, self.dk
        b = int.from_bytes(block, "big")
        s = [b >> 96 & 0xFFFFFFFF ^ dk[0], b >> 64 & 0xFFFFFFFF ^ dk[1],
             b >> 32 & 0xFFFFFFFF ^ dk[2], b & 0xFFFFFFFF ^ dk[3]]
        for rnd in range(9):
            k = rnd * 4 + 4
            t0 = (T0[s[0] >> 24] ^ T1[(s[3] >> 16) & 0xFF]
                  ^ T2[(s[2] >> 8) & 0xFF] ^ T3[s[1] & 0xFF] ^ dk[k])
            t1 = (T0[s[1] >> 24] ^ T1[(s[0] >> 16) & 0xFF]
                  ^ T2[(s[3] >> 8) & 0xFF] ^ T3[s[2] & 0xFF] ^ dk[k + 1])
            t2 = (T0[s[2] >> 24] ^ T1[(s[1] >> 16) & 0xFF]
                  ^ T2[(s[0] >> 8) & 0xFF] ^ T3[s[3] & 0xFF] ^ dk[k + 2])
            t3 = (T0[s[3] >> 24] ^ T1[(s[2] >> 16) & 0xFF]
                  ^ T2[(s[1] >> 8) & 0xFF] ^ T3[s[0] & 0xFF] ^ dk[k + 3])
            s = (t0, t1, t2, t3)
        S = _AES_INV_SBOX
        k = 40
        g0 = ((S[s[0] >> 24] << 24 | S[(s[3] >> 16) & 0xFF] << 16
               | S[(s[2] >> 8) & 0xFF] << 8 | S[s[1] & 0xFF]) ^ dk[k])
        g1 = ((S[s[1] >> 24] << 24 | S[(s[0] >> 16) & 0xFF] << 16
               | S[(s[3] >> 8) & 0xFF] << 8 | S[s[2] & 0xFF]) ^ dk[k + 1])
        g2 = ((S[s[2] >> 24] << 24 | S[(s[1] >> 16) & 0xFF] << 16
               | S[(s[0] >> 8) & 0xFF] << 8 | S[s[3] & 0xFF]) ^ dk[k + 2])
        g3 = ((S[s[3] >> 24] << 24 | S[(s[2] >> 16) & 0xFF] << 16
               | S[(s[1] >> 8) & 0xFF] << 8 | S[s[0] & 0xFF]) ^ dk[k + 3])
        return ((g0 << 96) | (g1 << 64) | (g2 << 32) | g3).to_bytes(16, "big")

    def cbc_decrypt(self, data):
        """AES-CBC decrypt, IV = 0 - kirk CMD7/CMD1 mode."""
        if len(data) % 16 or not data:
            raise KirkError("kirk data must be 16-byte aligned")
        out = bytearray(len(data))
        prev = bytes(16)
        for i in range(0, len(data), 16):
            blk = data[i:i + 16]
            out[i:i + 16] = (int.from_bytes(self.decrypt_block(blk), "big")
                             ^ int.from_bytes(prev, "big")).to_bytes(16, "big")
            prev = blk
        return bytes(out)

    def cbc_encrypt(self, data):
        """AES-CBC encrypt, IV = 0 - the CMD7 inverse (test files)."""
        if len(data) % 16 or not data:
            raise KirkError("kirk data must be 16-byte aligned")
        out = bytearray(len(data))
        prev = bytes(16)
        for i in range(0, len(data), 16):
            blk = (int.from_bytes(data[i:i + 16], "big")
                   ^ int.from_bytes(prev, "big")).to_bytes(16, "big")
            prev = self.encrypt_block(blk)
            out[i:i + 16] = prev
        return bytes(out)

    def cmac(self, data):
        """AES-CMAC (SP 800-38B / RFC 4493) - the kirk CMD1 signature check.
        Rb (0x87) is XORed into the least significant byte, per spec."""
        L = int.from_bytes(self.encrypt_block(bytes(16)), "big")
        k1 = (L << 1) & ((1 << 128) - 1)
        if L & (1 << 127):
            k1 ^= 0x87
        k2 = (k1 << 1) & ((1 << 128) - 1)
        if k1 & (1 << 127):
            k2 ^= 0x87
        n = (len(data) + 15) // 16 or 1
        full = len(data) and len(data) % 16 == 0
        last = data[16 * (n - 1):]
        if full:
            m = int.from_bytes(last, "big") ^ k1
        else:
            pad = last + b"\x80" + b"\x00" * (15 - len(last))
            m = int.from_bytes(pad, "big") ^ k2
        x = 0
        for i in range(n - 1):
            x = int.from_bytes(
                self.encrypt_block((x ^ int.from_bytes(data[16 * i:16 * i + 16],
                                                       "big")).to_bytes(16, "big")),
                "big")
        return self.encrypt_block((x ^ m).to_bytes(16, "big"))


# GF tables shared by the key schedule's InvMixColumns pass
_AES_MUL_EXP = [0] * 512
_AES_MUL_LOG = [0] * 256
_x = 1
for _i in range(255):
    _AES_MUL_EXP[_i] = _x
    _AES_MUL_LOG[_x] = _i
    _x = _x ^ ((_x << 1) ^ 0x11B if _x & 0x80 else (_x << 1)) & 0x1FF
for _i in range(255, 512):
    _AES_MUL_EXP[_i] = _AES_MUL_EXP[_i - 255]

# ---- key material: parsed from open-source kirk implementations ----
# keyvault + kirk1 key: PPSSPP ext/libkirk (Draan kirk-engine, GPLv3)
# tag key tables: pspdecrypt PrxDecrypter.cpp (John-K fork, GPLv2+)
_KIRK_KEYVAULT = bytes.fromhex(
    "2c92e5902b86c106b72eea6cd4ec7248058dc80b33a5bf9d5698fae0d3715e1f"
    "b813c35ec64441e3dc3c16f5b45e64849802c4e6ec9e9e2ffc634ce42fbb4668"
    "99244cd258f51bcbb0619ca73830075f0225d7ba63ecb94a9d237601b3f6ac17"
    "6099f28170560e5f747cb520c0cdc23c76368b438f77d87efe5fb6115939885c"
    "14a115eb434a1ba4905e03b617a15c04e65803d9a71aa87f059d229daf5453d0"
    "ba3480b428a7ca5f216412f70fbb732372ad35ac9ac3130a778cb19d88550b0c"
    "8485c848750843bc9b9aeca79c7f6018b5b16ede23a97b0ea17cdba2dcdec46e"
    "c871fdb3bcc5d2f2e2d7729ddf8268820abb336c96d4cdd8cb5f4be0badb9e03"
    "32295bd5eaf7a34216c88e48ff50d37146f25e8e4d2aa540730bc46e47ee6f0a"
    "5dc71139d01938bc027fdddcb0837d9d51dd65f071a4e5ea6aaf12194129b8f4"
    "03763c6865c69b0ffe8fd8eea43616a07d50b85caf6769f0e54aa8098b0ebe1c"
    "72684b32ac3b332f2a7afc9e14d56f6b201d31964ad99fbf32d5d61c491bd9fc"
    "f8d84463d610d12a448e9690a6bb0bad5cd4057fa13060440ad9b6745f244f4e"
    "f48ad678599c22c1d411933df845b893cae7d287a2ecc1cd94542b5e1d9488b2"
    "de26d37a39956c2ad8c3a6af21ebb3017cb68b4da38d1dd932679ca99ffb2852"
    "a0b556b469ab368f36dec9092ecb41b1939de19b725feee2452abc1706d14769"
    "a4a4e621382ef1af7b177ae842ad0031c37f13e8cf84db34747bc3a0f19d3a73"
    "2bf7838ad898e95fa5f901da61fe35bbc704621e714a66ea62e04b203db8c2e5"
    "c933859aab00cdce4d8b8e9f3de6c00f1842561f2b5f34e3513eb78977431a65"
    "dcb0a0065a50a14e59ac973f1758a3a3c4dbae83e29cf254a3dd374e807bf425"
    "bfaeeb498265c57c64b8c17e19064409797cecc3b3ee0ac03bd8e6c1e0a8b1a4"
    "7534fe0bd6d0c28d68d4e02ae7d5d155fab35326974f4edfe4c3a814c32f0f88"
    "ec97b386b433c6bf4e539d95ebb979e4b320a204cf480629b5dd8efc98d4177b"
    "5dfc0d4f2c39da684a3374ed4958a73ad75a5422ced9a3d62b557d8de8bec7ec"
    "6b4aee4345ae7007cf8dcf4e4ae93cfa2b522f664c2d114cfe61318c56784ea6"
    "3aa34e44c66faf7bfae55327efcfcc242b5c78bfc38e499d41c33c5c7b2796ce"
    "f37eead2c0c8231da99bfa495db7081b708d4e6fd1f66f1d1e1fcb02f9b39926"
    "0f6716e180699c51fcc7ad6e4fb846c9560a494a844c8ed982ee0b6dc57d208d"
    "12468d7e1c42209bba5426835eb03303c43bb6d653ee67493ea95fbc0ced6f8a"
    "2cc3cf8c2878a5a663e2af2d715e86ba833da70ced6a2012d196e6fe5c4d37c5"
    "c743d06742ee90b8ca75503520adbcce8ae3663f8d9e82a1ede68c9ce8256daa"
    "7fc96f0bb1485ca55dd364b77af5e4ea91b765788bcb8bd402ed553a6662d0ad"
    "2824f9101b8d0f7b6eb263b5b55b2ebb30e2575de0a249cee8cf2b5e4d9f52c7"
    "5ee50439623202fa85393f72bb77fd1af88174b1bde9bfdd45e2f55589cf46ab"
    "7df49265e3fad678d6fe78adbb3dfb63747fd62dc7a1ca96e27aceffaa723ff7"
    "1e58ebd065bbf168c5bdf746ba7be10024347daf5e4b35727a52276ba05474db"
    "09b1c705c35f536677c0eb3677df8307ccbe615c05a20033378e5964a7dd703d"
    "0d4750bbfcb0028130e184dea8d484130cfd679af9b4724fd78dd6e99642288b"
    "7ad31a8b4befc2c2b39901a9fe76b987be787817c7f16f1ae0ef3bde4cc2d786"
    "7cd8b891910a4314d0533dd84c45be1632722c8807cf357d4a2f511944ae68da"
    "7e6bbff6f687b898eeb51b3216e46e5d08ea5a8349b59db53e0779b19a59a354"
    "f31281bfe69f51d164082521ffbb2261affe8eb13dd17ed80a61241c959256b6"
    "92cdb4c25bf2355a2309e819c9144235e1c65b226be1da02ba18fa21349ef96d"
    "14ec76ce97f38a0a34506c539a5c9ab41c9bc490e3066481fa59fdb600bb2870"
    "43a5cacc0d6c2d3f2bd989676b3f7f5700effd1808a405893c38fb2572706106"
    "eeaf49e009879befaad6326a3213c4298d26b90f431dbb08db1ddac5b52c92ed"
    "577c3060ae6ebeae3aab1819c571680b115a5d20d53a8dd39cc5af410f0f186f"
    "0d4d51ab2379bf803abfb90e75fc14bf9993da3e7d2e5b15f252a4e66bb85a98"
    "f42830a5fb0d8d760ea671c22bde669dfb5feb7fc7dcdd693701979b29035c47"
    "02326ae7d396ce7f1c419dd65207ed099c9b1372f8c640cf1c62f5d592ddb582"
    "03b302e85ff381b13b8daa2a90ff5e61bcd7f9d32facf847c0fb4d2f309abda6"
    "f55596e97faf867facb33ae69c8b6f93ee297093f94e445944171f8e86e170fc"
    "e434520cf088cfc8cd781b6ccf8c48c4c1bf66818ef953f2e1266b6f550cc9cd"
    "560fff8f3c9649144516f1bcbfcea30c2408dc753760a29f0554b5f243857399"
    "ddd5b56a59c55ae83b9667c75c2ae2dcaa686772e02d44d5cdbb6504bcd5bf4e"
    "1f17f014e777a2fe4b136b56cd7ef7e9c93548cf558d7503896b2eeb618ca902"
    "de34c541e7ca86e8bea7c31cece4360fdde5ff551b74f6f4e016d7ab22311b6a"
    "b0e93521333fd7bab4762ccb4d8008d8381469c4c3f91b9633638e4d5f3df029"
    "fa486ad98e6716ef6ab087f589457f2a321a091250148a3e963dea025932e18f"
    "4b00be29bcb02864cefd43a96fd95ced577dc4ff0244e28091f4ca0a7569fda8"
    "835336c61803e43e4eb30f6b6e799b7a5c9265fd7b596aa37a2f509d85e927f8"
    "9a39fb89df55b2601424cea6d9650a9d8b75be91a8c75ad2d7a594a01cbb9591"
    "95c21b8d05acf5ec5aee77812395c4d7b9a461643633fa5d9488e2d3281e01a2"
    "b8b084fb9f4cfaf730fe7325a2ab897d5f8c179fc1b21df1f6367a9cf7d3d47c"
)

_KIRK1_KEY = bytes.fromhex(
    "98c940975c1d10e87fe60ea3fd03a8ba"
)

# ~PSP tag -> (0x90-byte xor key, kirk7 key code, extra code).
# Used by decrypt type 0 / 1: game EBOOT.BIN 1.xx-3.xx, gameshare, demos.
_TAG_INFO_1 = [
    (0x00000000, bytes.fromhex(
        "bef3217b1d5e9c29715e9c1c4546cb96e01b9b3c3dde85eb22207f4aaa6e20c265320bd5"
        "670577554008083cf2551d98f3f6d85fc5b08eee52814d94518627f8faba052733e52084"
        "e94a152732aa194840aaa35965cfb32c6d4674f20556653a8ff8b021268db1c55190c164"
        "4ec969d6f23570e809593a9d02714e6fce46a9dc1b881684a597b0bac625912472084cb3"
        ), 0x42, 0x00),
    (0x02000000, bytes.fromhex(
        "32a9fdcc766fc051cfcc6d041e82e1494c023b7d6558da9d25988cccb57de9d1cbd87468"
        "87c97134fcb3ed725d36c8813ae361e159db92fcecb10920e44ca9b16b69032fd836e287"
        "e98c2b3b84e70503830871f939db39b037ea3b8905684de7bd385c2a13c88db07523b315"
        "2545be4690fd0301a2870ea96aa6ab52807bbf8563cee845d316d74d2d0de3f556e43aaf"
        ), 0x45, 0x00),
    (0x03000000, bytes.fromhex(
        "caf5c8a680c0676d3a4d4f926aa07c049702640858a7d44f875a68bdc201279b352ab683"
        "3c536b720cfa22e5b4064bc2ac1c9d457b41c5a8a262ea4f42d71506098d623014ab4fc4"
        "5e71ff697d83d8d28b0bedbeae576e1e02c4e861067a36be5e2b3f5458c03edb752085be"
        "cc4d7e1e55ea6415b42578ecad8c53c07f2cf770d0c3e849c57ea9eda4b092f42ab05ee0"
        ), 0x46, 0x00),
    (0x06000000, bytes.fromhex(
        "17869e499f90836f199d8d38cc3c2ce8ebec18c3e88579ac31643741a5bddc29c727d3d5"
        "bde4b3d29d545f837d55fdb81cef314795dbe2a9bf55bfc51e29b9404baf70d46a094dd4"
        "7bdfeba9e8d3d1ec47db0ed51fce0285e5a3878e8a0cd221d6b14b0cb8d72d3431321abd"
        "08b42bf3d1dfcf6651997f36a937d0eba1baad0de2ff01273fae448823ca1a8d49950432"
        ), 0x49, 0x00),
    (0x07000000, bytes.fromhex(
        "af00cb762fe61c11367eb2b7f9e88d6d6af14bd57303e9d982d999750e2bf851ad036163"
        "35bc408e942c332fe9aa13f5e9fe2ad2873934040cb85bfc899d3412bb81a414e83aed25"
        "4f0e507d57b7d143adfd597b34bffb4c3674d1c3db21dac1808c4da35d232b964805423e"
        "fe9fcf095c3f88d4b59c0ed9e9f4ae00e96d88f05b8aa5624655a552b5411997ac9fb7f5"
        ), 0x4A, 0x00),
    (0x08000000, bytes.fromhex(
        "ef69cb1812898e15bb0ef9de23fbb04c18ee87366e4a8d8656c7b5191d5516ee6c2dcbe7"
        "60c647973f1495ce77f45629de4a8203f19d0c2124eb29509fe6df81009bc839918b0cb0"
        "c2f92deffc933ae1a8a4948b9dd01d490d406a68e4c7d4cec9b7c89628dcaa1e840b17a4"
        "dc5d5d50cfc3a65d2dfa5d0eb519796ec7295ece94dbacaadd0cf7452537a7623d56e6cc"
        ), 0x4B, 0x00),
    (0x09000000, bytes.fromhex(
        "e8531b72c6313efca2a25bf872acf03caba7ee54cbbf59596b83b854131343bccff29e98"
        "b236cef0f84cba9831c971e9c85d37a0a02fe50826d40dac01d6e457c7616ec58ab91aef"
        "f4f8d9d108a7e95f079df03e8c1a0cfa5cea1ea9c582f4580203802cc3f6e67ebbbb6aff"
        "d0d01021887a29d3d31200987bc859dc9257dc7fa65d3fdb87b723fcd38e692212e880b6"
        ), 0x4C, 0x00),
    (0x0A000000, bytes.fromhex(
        "c483db26e7e7f44b614ef5bf3ce8b5fe2f50d04994a17676eff37e452c29fff876ee221d"
        "aed71fc5b3e193dca7bd95a2a006b9e80e2d1c68e0466fe41a9ce49a93767708069d0e81"
        "abdbb2d6d1e3a33c04d73de1d16015faa9b325a47fd2a1de6850f9e8105a302a171971cc"
        "c54632f1af1dd6041d466f0db4617889eb7aaca23b0923d3b84f54a262919e27c7931e32"
        ), 0x4D, 0x00),
    (0x0B000000, bytes.fromhex(
        "bf3c60a5412448d7cc6457f60b06901f453ea74e92d151e58a5db7e76e505a462210fb40"
        "5033272c44da96808e19479977ee8d272e065d7445fa48c1af822583da86db5fcec415cb"
        "2fc62425b1c32e6c9ee39b36c41febf71ace511ef43605d7d8394dc313fb1874e14dc8e3"
        "3cf018b14e8d01a20d77d8e690f320574163f9178fa6a46028dd2713644c9405124c2c0c"
        ), 0x4E, 0x00),
    (0x0C000000, bytes.fromhex(
        "2f10bf1a71d096d5b252c56f1f53f2d4d9cd25f003af9aafcf57cfe0c49454255e670370"
        "84c87b90e44e2d000d7a680b4fa43a9e81da8ff58cac26ec9db4c93a37c071344d83f3b0"
        "1144dc1031ea32a26bfae5e2034b5945871c3ae4d1d9da310370cd08df2f9cfa251d895a"
        "34195c9be566f322324a085fd51655699fbe452205d76d4fa1b8b8c400a613bc3bfcb777"
        ), 0x4F, 0x00),
    (0x0E000000, bytes.fromhex(
        "a00cff959724d07e1f076331c0fb266e879cccf9d23e9da647c604f07fa356018b333d9f"
        "301ce4754b14bee65b35f635132e6681b59566db1609bdcb9a90a4ab55f51f9255e60489"
        "c30ee6647c993785d35e78ff1cd1770f2de8e1479061347ae6c46fd5e40eabe91ea62e2f"
        "377c3874db975373dbb64c593b7524538c76880d412b2ce3baee941e73cf5d17b6f0141a"
        ), 0x51, 0x00),
    (0x0F000000, bytes.fromhex(
        "bcfe81a3c9d5b9998d0a566c959f3030cc4626795e4eb682ad51391ac42e180ab43161c4"
        "8a0cc577c6165f322e94d102c48aa30ac60a942a2647036733b12de50721efd2901ec885"
        "ba64d1c81dce8dc375a28b940346b80d373647e2dafc74cd663d8e5822e8286d8b541e89"
        "6df53cf566dbbd0baa86b2c44bbceb2bf41f26fc05e7b8925269eedce542045e217feb8b"
        ), 0x52, 0x00),
    (0x862648D1, bytes.fromhex(
        "98d6bf1124b3f9d7274952dd865b21166dc34a5017b2435847daa0e5e7a173bb35db1529"
        "3afd5c3705a970bbcaef2b279107962ebb9907eac8e65ab873f7cac941e60e259e4ae706"
        "5d894452a555674653af849a744102e11e03baeeceb980ed725f31bc7f062158583031e8"
        "06e7d0d23e93d8e6b47fd1d7c49650503b0ba5fd3dae35468a9c48eb2d762d4231328b5a"
        ), 0x52, 0x52),
    (0x4467415D, bytes.fromhex(
        "05e080ef9f68543acd9cc943be27771b3800b85c62fe2edd2cf969f3c5940f1619005629"
        "c5103cbf6655cef226c6a2ce6f8101b61e48e764bdde340cb09cf298d704c53ff039fbc8"
        "d8b32102a236f96300483a9ae332cc6efd0c128e231636b089e6e1aeeb0255741cc6a6e4"
        "b43ef2741358fad7eb1619b057843212d297bcd2d8256464a5808332b18ada43c92a124b"
        ), 0x59, 0x59),
    (0x207BBF2F, bytes.fromhex(
        "0008b533cd5f2ff31f88143c952a8a6ed5effe29e3ea941343d46bbd83c02108d379b3fa"
        "65e113e6d354a7f552298b10151e4b0abadeea61df6575550153463bc3ec54ae09334261"
        "19ffc970ece50a5b26f19d985f7a989d0e75bc5527ba6ec6e888e92dda0066f7cbdc8203"
        "f2f569556212438ed3e38f2887216f659c2ed137b49e532f8e9992a4f75839ed2365e939"
        ), 0x5A, 0x5A),
    (0x3ACE4DCE, bytes.fromhex(
        "697087671756bd3adcb13ac27d5057ab407f6a06b9f9de24e459f706b124f5dc5e3e7913"
        "2d025903a2e1e7aafab2b9764003169aba2f8287bb8fe219028a339e9a7e00d8f17a31ea"
        "de7106637cca670baf92518626353cea8e8c442b5492598bcbe90246da6ce14dbbd564e1"
        "8ed8ec07f8e5ff99c1008876ed91b05334740484bcdb26b4bb48f9365821144692b49b74"
        ), 0x5B, 0x5B),
    (0xC0CB167C, bytes.fromhex(
        "fa368eda4774d95d7498c176af7ee597bd09ab1cc6ba35988192d303cf05b20334e78228"
        "63f614e775276eb9c7af8abd29ecd31d6ca1a4ec87ec695f921e988521aefc7c16dde9ba"
        "0478a9e6fc02ee2e3d8adf61640531dd49e197963b3f45c256841df9c86bda39f5fee5b3"
        "a393c589bc8a5cfb12720b6ccbd30de1a8b2d0984718d65f5723dcf06a160177683b5c0f"
        ), 0x5D, 0x5D),
    (0x207BBF2F, bytes.fromhex(
        "0008b533cd5f2ff31f88143c952a8a6ed5effe29e3ea941343d46bbd83c02108d379b3fa"
        "65e113e6d354a7f552298b10151e4b0abadeea61df6575550153463bc3ec54ae09334261"
        "19ffc970ece50a5b26f19d985f7a989d0e75bc5527ba6ec6e888e92dda0066f7cbdc8203"
        "f2f569556212438ed3e38f2887216f659c2ed137b49e532f8e9992a4f75839ed2365e939"
        ), 0x5A, 0x5A),
    (0xBB67C59F, bytes.fromhex(
        "c757a7943398d39f718350f8290b8b32dab9bc2cc6b91829ba504c94d0e7dcf166390c64"
        "083d0bc9ba17adf44bf8a06c677c76f75aa5d3a46a5c084a7170b26bfb388bfab831db3f"
        "f296718b4aed9bdb845b6251b481144c08f584f67047b430748eaa93bc79c5908dc86e24"
        "0212052e2e8474c797d985a1dd3a2b7a6d5b83fe4d188f50134f4cebd393190ed2df96ba"
        ), 0x5E, 0x5E),
    (0x7F24BDCD, bytes.fromhex(
        "b482522aa5dd06871cec884c8e7004d5d24d6372602f2eddb5fdd5e37d6350e0ac695c29"
        "7df5617bb0124459ce25d913dde86b2ae69495bc398a4a1f09596bc5f7b2cf529f08ee03"
        "217aa55c0f0964dbf3569a5e3366c5131d8dc4d97259a0cdb2139ed0dfd3ed7dbb874336"
        "887420cb3f4bc1be110d9c7c40ed169919959065b3b15bc584e097e98b4383b455d2a2b8"
        ), 0x60, 0x60),
    # DRM BB install package module (decrypt mode 18) - JPCSP KeyVault only.
    # key_E42C2303 words serialized little-endian per word (like every other
    # u32[] key here - see JPCSP TAG_INFO.intArrayToTagArray).
    (0xE42C2303, bytes.fromhex(
        "6d79f2f6373db7bea273a1ae8870c9a300000000f0902b0b39f7df19d710ea9f"
        "02db3fb1109f266b000000000000000988d776f5b76dec0e000b85e64a379bc9"
        "0095ea7aad66670905f2095247278e4e5783f75d1f90110eeff6973983a165d0"
        "11ca64967aefc9186b7d977af03228a6e2e38664dfae03d2ad7e7f462e5f0295"
        "e9355c17ad4254628466c9359c7b2afa"
        ), 0x49, 0x00),
]

# ~PSP tag -> (16-byte seed key, kirk7 key code, prx type).
# Used by decrypt type 2: game EBOOT.BIN 2.71+/5.xx/6.xx, kernel modules.
_TAG_INFO_2 = [
    (0x4C9494F0, bytes.fromhex(
        "76f26c0aca3aba4eac76d240f5c3bff9"
        ), 0x43),
    (0x4C9495F0, bytes.fromhex(
        "7a3e5575b96afc4f3ee3dfb36ce82a82"
        ), 0x43),
    (0x4C9490F0, bytes.fromhex(
        "fa790936e619e8a4a94137188102e9b3"
        ), 0x43),
    (0x4C9491F0, bytes.fromhex(
        "85931fed2c4da453599c3f16f350de46"
        ), 0x43),
    (0x4C9493F0, bytes.fromhex(
        "c8a07098aee62b80d791e6ca4ca9784e"
        ), 0x43),
    (0x4C9497F0, bytes.fromhex(
        "bff834028447bd871c52032379bb5981"
        ), 0x43),
    (0x4C9492F0, bytes.fromhex(
        "d283cc63bb1015e77bc06dee349e4afa"
        ), 0x43),
    (0x4C9496F0, bytes.fromhex(
        "ebd91e053caeab62e3b71f37e5cd68c3"
        ), 0x43),
    (0x4C949AF0, bytes.fromhex(
        "4858aa38789a6c0d42eac81923344df0"
        ), 0x43),
    (0x4C949BF0, bytes.fromhex(
        "20005b6748770260cf0cab7eae0c55a1"
        ), 0x43),
    (0x4C949CF0, bytes.fromhex(
        "3f6709a14771d69e277c7b32670e658a"
        ), 0x43),
    (0x4C949DF0, bytes.fromhex(
        "9b929991a2e8aa4a8710a09abf88c0ac"
        ), 0x43),
    (0x4C949EF0, bytes.fromhex(
        "902266e959119b9967394981ab9808a6"
        ), 0x43),
    (0x4C949FF0, bytes.fromhex(
        "a0a5550afab2166205dc4b8edad5a5ca"
        ), 0x43),
    (0x4C94A0F0, bytes.fromhex(
        "7896ae9ce7892df5349c2936d1f9e83c"
        ), 0x43),
    (0x4C94A1F0, bytes.fromhex(
        "714453b6e6753ff08d5eb4b2ea06236a"
        ), 0x43),
    (0x457B90F0, bytes.fromhex(
        "ba7661478b55a8728915796dd72f780e"
        ), 0x5B),
    (0x457B91F0, bytes.fromhex(
        "c59c779c4101e48579c87163a57d4ffb"
        ), 0x5B),
    (0x457B92F0, bytes.fromhex(
        "928ca412d65c55315b94239b62b3db47"
        ), 0x5B),
    (0x457B93F0, bytes.fromhex(
        "88af18e9c3aa6b56f7c5a8bf1a84e9f3"
        ), 0x5B),
    (0x457B9AF0, bytes.fromhex(
        "0857c24915d62cdb62be866c7519dc4d"
        ), 0x5B),
    (0x380290F0, bytes.fromhex(
        "f94a6b96793fee0a04c88d7e5f383acf"
        ), 0x5A),
    (0x380291F0, bytes.fromhex(
        "86a07d4db36ba2fdf41585702d6a0d3a"
        ), 0x5A),
    (0x380292F0, bytes.fromhex(
        "d1b0aec324361349d649d788eaa49986"
        ), 0x5A),
    (0x380293F0, bytes.fromhex(
        "cb93123831c02d2e7a185cac9293ab32"
        ), 0x5A),
    (0x4C948CF0, bytes.fromhex(
        "017bf0e9be9add5437ea0ec4d64d8e9e"
        ), 0x43),
    (0x4C948DF0, bytes.fromhex(
        "9843ff8568b2db3bd422d04fab5f0a31"
        ), 0x43),
    (0x4C948BF0, bytes.fromhex(
        "91f2029e633230a91dda0ba8b741a3cc"
        ), 0x43),
    (0x4C948AF0, bytes.fromhex(
        "07e308647f60a3366a762144c9d70683"
        ), 0x43),
    (0x4C9487F0, bytes.fromhex(
        "81d1128935c8ea8be0022d2d6a1867b8"
        ), 0x43),
    (0x457B83F0, bytes.fromhex(
        "771c065f53ec3ffc22ce5a27ff78a848"
        ), 0x5B),
    (0x4C9486F0, bytes.fromhex(
        "8ddbdc5cf2702b40b23d0009617c1060"
        ), 0x43),
    (0x457B82F0, bytes.fromhex(
        "873721cc65aeaa5f40f66f2a86c7a1c8"
        ), 0x5B),
    (0x457B81F0, bytes.fromhex(
        "aaa1b57c935a95bdef6916fc2b9231dd"
        ), 0x5B),
    (0x4C9485F0, bytes.fromhex(
        "238d3dae4150a0faf32f32cec727cd50"
        ), 0x43),
    (0x457B80F0, bytes.fromhex(
        "d43518022968fba06aa9a5ed78fd2e9d"
        ), 0x5B),
    (0x4C9484F0, bytes.fromhex(
        "36b0dcfc592a951d802d803fcd30a01b"
        ), 0x43),
    (0x4C9480F0, bytes.fromhex(
        "943a70734424bb764afdeb982ed0bf20"
        ), 0x43),
    (0x457B28F0, bytes.fromhex(
        "b1b37f76c3fb88e6f860d3353ca34ef3"
        ), 0x5B),
    (0x457B0CF0, bytes.fromhex(
        "ac34bab1978dae6fbae8b1d6dfdff1a2"
        ), 0x5B),
    (0x380228F0, bytes.fromhex(
        "f28f75a73191ce9e75bd2726b4b40c32"
        ), 0x5A),
    (0x4C942AF0, bytes.fromhex(
        "418a354f693adf04fd3946a25c2df221"
        ), 0x43),
    (0x4C9428F0, bytes.fromhex(
        "f1bc1707aeb7c830d8349d406a8edf4e"
        ), 0x43),
    (0x4C941DF0, bytes.fromhex(
        "1d13e95004733dd2e1dab9c1e67b25a7"
        ), 0x43),
    (0x4C941CF0, bytes.fromhex(
        "d6bdce1e12af9ae66930deda88b8fffb"
        ), 0x43),
    (0x4C9422F0, bytes.fromhex(
        "e145932c53e2ab066fb68f0b6691e71e"
        ), 0x43),
    (0x4C941EF0, bytes.fromhex(
        "e35239973b84411cc323f1b8a9094bf0"
        ), 0x43),
    (0x4C9429F0, bytes.fromhex(
        "6d72a4ba7fbfd1f1a9f3bb071bc0b366"
        ), 0x43),
    (0xA6E328F0, bytes.fromhex(
        "e2038a8c33814b56524e1de5a42404ff"
        ), 0x5F),
    (0x4C9421F0, bytes.fromhex(
        "6989c5c753448373f5c194db6185a406"
        ), 0x43),
    (0x4C941BF0, bytes.fromhex(
        "ab1a7443f74fe5ff04a5fc3becd4f8f0"
        ), 0x43),
    (0x4C941AF0, bytes.fromhex(
        "9ffd4c2820b13e76364aab1c54bc3bdc"
        ), 0x43),
    (0x457B0BF0, bytes.fromhex(
        "7b9472274ccc543baedf4637ac014d87"
        ), 0x5B),
    (0x4C9420F0, bytes.fromhex(
        "ea045f3e326b30ccafd0d08241fbeb68"
        ), 0x43),
    (0x4C9419F0, bytes.fromhex(
        "582a4c69197b833dd26161fe14eeaa11"
        ), 0x43),
    (0x4C9418F0, bytes.fromhex(
        "2e8e97a28542707318daa08af862a2b0"
        ), 0x43),
    (0x457B1EF0, bytes.fromhex(
        "a35d51e656c801cae377bfcdff24da4d"
        ), 0x5B),
    (0x4C941FF0, bytes.fromhex(
        "2c8eaf1dff79731aad96ab09ea35598b"
        ), 0x43),
    (0x4C9417F0, bytes.fromhex(
        "bae2a31207ff041b64a51185f72f995b"
        ), 0x43),
    (0x4C9416F0, bytes.fromhex(
        "eb1b530b624932581f830af4993d75d0"
        ), 0x43),
    (0x4C9414F0, bytes.fromhex(
        "45ef5c5ded81998412948fabe8056d7d"
        ), 0x43),
    (0x4C9415F0, bytes.fromhex(
        "701b082522a14d3b6921f9710aa841a9"
        ), 0x43),
    (0x4C9412F0, bytes.fromhex(
        "26380aaca5d874d132b72abf799e6ddb"
        ), 0x43),
    (0x4C9413F0, bytes.fromhex(
        "53e7abb9c64a4b779217b5740adaa9ea"
        ), 0x43),
    (0x457B10F0, bytes.fromhex(
        "7110f0a41614d59312ff7496df1fda89"
        ), 0x5B),
    (0x4C940DF0, bytes.fromhex(
        "3c2b51d42d8547da2dca18dffe5409ed"
        ), 0x43),
    (0x4C9410F0, bytes.fromhex(
        "311f98d57b58954532ab3ae389324b34"
        ), 0x43),
    (0x4C940BF0, bytes.fromhex(
        "3b9b1a56218014ed8e8b0842fa2cdc3a"
        ), 0x43),
    (0x457B0AF0, bytes.fromhex(
        "e8be2f06b1052ab9181803e3eb647d26"
        ), 0x5B),
    (0x38020AF0, bytes.fromhex(
        "ab8225d7436f6cc195c5f7f063733fe7"
        ), 0x5A),
    (0x4C940AF0, bytes.fromhex(
        "a8b14777dc496a6f384c4d96bd49ec9b"
        ), 0x43),
    (0x4C940CF0, bytes.fromhex(
        "ec3bd2c0fac1eeb99abcffa389f2601f"
        ), 0x43),
    (0xCFEF09F0, bytes.fromhex(
        "a241e839665bfabb1b2d6e0e33e5d73f"
        ), 0x62),
    (0x457B08F0, bytes.fromhex(
        "a4608fababdea5655d433ad15ec3ffea"
        ), 0x5B),
    (0x380208F0, bytes.fromhex(
        "e75c857a59b4e31dd09ecec2d6d4bd2b"
        ), 0x5A),
    (0xCFEF08F0, bytes.fromhex(
        "2e00f6f752cf955aa126b4849b58762f"
        ), 0x62),
    (0xCFEF07F0, bytes.fromhex(
        "7ba1e25a91b9d31377654ab7c28a10af"
        ), 0x62),
    (0xCFEF06F0, bytes.fromhex(
        "9f671a7a22f3590baa6da4c68bd00377"
        ), 0x62),
    (0x457B06F0, bytes.fromhex(
        "15076326dbe2693456082a934e4b8ab2"
        ), 0x5B),
    (0x380206F0, bytes.fromhex(
        "563b69f729882f4cdbd5de80c65cc873"
        ), 0x5A),
    (0xCFEF05F0, bytes.fromhex(
        "cafbbfc750eab4408e445c6353ce80b1"
        ), 0x62),
    (0x457B05F0, bytes.fromhex(
        "409bc69ba9fb847f7221d23696550974"
        ), 0x5B),
    (0x380205F0, bytes.fromhex(
        "03a7cc4a5b91c207fffc26251e424bb5"
        ), 0x5A),
    (0x16D59E03, bytes.fromhex(
        "c32489d38087b24e4cd749e49d1d34d1"
        ), 0x62),
    (0x76202403, bytes.fromhex(
        "f3ac6e7c040a23e70d33d82473392b4a"
        ), 0x5B),
    (0x0F037303, bytes.fromhex(
        "72b439ff349bae8230344a1da2d8b43c"
        ), 0x5A),
    (0x4C940FF0, bytes.fromhex(
        "8002c0bf000ac0bf4003c0bf40000000"
        ), 0x43),
    (0x4467415D, bytes.fromhex(
        "660fcb3b3075e3100a9565c73c938722"
        ), 0x59),
    (0x00000000, bytes.fromhex(
        "6a1971f318ded3a26d3bdec7be98e24c"
        ), 0x42),
    (0x01000000, bytes.fromhex(
        "50cc03ac3f531afa0aa4342386617f97"
        ), 0x43),
    (0x2E5E10F0, bytes.fromhex(
        "9d5c5baf8cd8697e519f7096e6d5c4e8"
        ), 0x48),
    (0x2E5E12F0, bytes.fromhex(
        "8a7bc9d6525888ea518360ca1679e207"
        ), 0x48),
    (0x2E5E13F0, bytes.fromhex(
        "ffa468c331cab74cf123ff01653d2636"
        ), 0x48),
    (0x2FD30BF0, bytes.fromhex(
        "d85879f9a422af8690acda45ce60403f"
        ), 0x47),
    (0xD91605F0, bytes.fromhex(
        "b88c458bb6e76eb85159a6537c5e8631"
        ), 0x5D),
    (0xD91606F0, bytes.fromhex(
        "ed10e036c4fe83f375705ef6a44005f7"
        ), 0x5D),
    (0xD91608F0, bytes.fromhex(
        "5c770cbbb4c24fa27e3b4eb4b4c870af"
        ), 0x5D),
    (0xD91609F0, bytes.fromhex(
        "d036127580562043c430943e1c75d1bf"
        ), 0x5D),
    (0xD9160AF0, bytes.fromhex(
        "10a9ac16ae19c07e3b607786016ff263"
        ), 0x5D),
    (0xD9160BF0, bytes.fromhex(
        "8383f13753d0befc8da73252460ac2c2"
        ), 0x5D),
    (0xD91611F0, bytes.fromhex(
        "61b0c0587157d9fa74670e5c7e6e95b9"
        ), 0x5D),
    (0xD91612F0, bytes.fromhex(
        "9e20e1cdd788dec0319b10afc5b87323"
        ), 0x5D),
    (0xD91613F0, bytes.fromhex(
        "ebff40d8b41ae166913b8f64b6fcb712"
        ), 0x5D),
    (0xD91614F0, bytes.fromhex(
        "fdf7b73c9fd1339511b8b5bb54237385"
        ), 0x5D),
    (0xD91615F0, bytes.fromhex(
        "c803e34450f1e72a6a0dc361b68e5f51"
        ), 0x5D),
    (0xD91616F0, bytes.fromhex(
        "5303b86a101998491caf30e4251b6b28"
        ), 0x5D),
    (0xD91617F0, bytes.fromhex(
        "02fa487375afae0a67892b954b0987a3"
        ), 0x5D),
    (0xD91618F0, bytes.fromhex(
        "96967cc3f712da621bf69a9a4444bc48"
        ), 0x5D),
    (0xD91619F0, bytes.fromhex(
        "e032a7086b2b292cd14d5beea8c8b4e9"
        ), 0x5D),
    (0xD9161AF0, bytes.fromhex(
        "27e5a74952e194673566910ce89a2524"
        ), 0x5D),
    (0xD91620F0, bytes.fromhex(
        "521cb45f403b9addacfcea92fdddf590"
        ), 0x5D),
    (0xD91621F0, bytes.fromhex(
        "d1912ea621142962f6edaecbdda3bafe"
        ), 0x5D),
    (0xD91622F0, bytes.fromhex(
        "595d784d21b201176c9ab51bdab7f9e6"
        ), 0x5D),
    (0xD91623F0, bytes.fromhex(
        "aa45eb4f62fbd10d71d562d2f5bfa52f"
        ), 0x5D),
    (0xD91624F0, bytes.fromhex(
        "61b726af8bf14158836ac49212cbb1e9"
        ), 0x5D),
    (0xD91628F0, bytes.fromhex(
        "49a4fc66dce76221db18a750d6a8c1b6"
        ), 0x5D),
    (0xD82310F0, bytes.fromhex(
        "9d09fd20f38f10690db26f00ccc5512e"
        ), 0x51),
    (0xD8231EF0, bytes.fromhex(
        "4f445c62b353c430fc3aa45becfe51ea"
        ), 0x51),
    (0xD82328F0, bytes.fromhex(
        "5daa72f226604d1ce72dc8a32f79c554"
        ), 0x51),
    (0x279D08F0, bytes.fromhex(
        "c7277285aba7f7f04cc186cce37f17ca"
        ), 0x61),
    (0x279D06F0, bytes.fromhex(
        "76409e08db9b3ba1478a968ef3f76292"
        ), 0x61),
    (0x279D05F0, bytes.fromhex(
        "23dc3bb5a982d6ea63a36e2b2be9e154"
        ), 0x61),
    (0xD66DF703, bytes.fromhex(
        "224357682f41ce654ca37cc6c4acf360"
        ), 0x61),
    (0x279D10F0, bytes.fromhex(
        "12570d8a166d8706037dc88b62a332a9"
        ), 0x61),
    (0x3C2A08F0, bytes.fromhex(
        "1e2e3849dad41608272ef3bc37758093"
        ), 0x67),
    (0xADF305F0, bytes.fromhex(
        "1299705e24076cd02d06fe7eb30c1126"
        ), 0x60),
    (0xADF306F0, bytes.fromhex(
        "4705d5e3561e819b092f06db6b1292e0"
        ), 0x60),
    (0xADF308F0, bytes.fromhex(
        "f662396e26224dca026416997b9ae7b8"
        ), 0x60),
    (0x8004FD03, bytes.fromhex(
        "f4aef4e186ddd29c7cc542a695a08388"
        ), 0x5D),
    (0x0A35EA03, bytes.fromhex(
        "f948380c9688a7744f65a054c276d9b8"
        ), 0x5E),
    (0x7B0505F0, bytes.fromhex(
        "2d86773a56a44fdd3c167193aa8e1143"
        ), 0x5E),
    (0x7B0506F0, bytes.fromhex(
        "781ad28724bda296183f893672909285"
        ), 0x5E),
    (0x7B0508F0, bytes.fromhex(
        "c97d3e0a54816ec7137499746218e7dd"
        ), 0x5E),
    (0x380210F0, bytes.fromhex(
        "322cfa75e47e93eb9f22808557089848"
        ), 0x5A),
    (0x380280F0, bytes.fromhex(
        "970912d3db02bdd8e77451fef0ea6c5c"
        ), 0x5A),
    (0x380283F0, bytes.fromhex(
        "34200c8ea1867984af13ae34776fea89"
        ), 0x5A),
    (0x407810F0, bytes.fromhex(
        "afadcaf1955991ec1b27d04e8af33de7"
        ), 0x6A),
    (0xE92410F0, bytes.fromhex(
        "36ef824e74fb175b141405f3b38a7618"
        ), 0x40),
    (0x692810F0, bytes.fromhex(
        "21525d76f6810f152f4a408963a01055"
        ), 0x40),

    (0x0B2B90F0, bytes.fromhex(
        "39f7df19d710ea9f02db3fb1109f266b"
), 0x5C),
    (0x0B2B91F0, bytes.fromhex(
        "461dc9c21d44a668f20637bf62cd119e"
), 0x5C),
    (0x0B2B92F0, bytes.fromhex(
        "110d1a4c8a1917dcd05a6547a5038522"
), 0x5C),
    (0x495BE403, bytes.fromhex(
        "e4988e935b94af19ea306cea6f1f1159"
), 0x5C),
    (0x0B2B05F0, bytes.fromhex(
        "c31a78c5f5bec692f9ef94ea51e55711"
), 0x5C),
    (0x0B2B06F0, bytes.fromhex(
        "9686dd7887a72bd9ddc66c4f89fbd4d7"
), 0x5C),
    (0x0B2B08F0, bytes.fromhex(
        "27e131f5f79be788d68d7c0d9973a18f"
), 0x5C),
    (0x0B2B0AF0, bytes.fromhex(
        "6b3f9158ed40685493d6453f2cd42343"
), 0x5C),
    (0x0B2B10F0, bytes.fromhex(
        "f2914efa4a51977e9931324a18af84ec"
), 0x5C),
    (0x0B2B0BF0, bytes.fromhex(
        "f815cc79108916d6251100eb6bb113e2"
), 0x5C),
    (0x0B2B11F0, bytes.fromhex(
        "1a26fd16320e71d0dcd13ce553d54499"
), 0x5C),
    (0x0B2B1EF0, bytes.fromhex(
        "20dcefb80a8d432768b9f91138948428"
), 0x5C),
    (0x0B2B0CF0, bytes.fromhex(
        "2fb504efcbc8ec823126f70a186fafc7"
), 0x5C),
    (0x0B2B12F0, bytes.fromhex(
        "e5b6dc8394d176ea992d2216e803a203"
), 0x5C),
    (0x0B2B1FF0, bytes.fromhex(
        "ef007932ce707121060ca3a07ba89653"
), 0x5C),
    (0x0B2B80F0, bytes.fromhex(
        "57b4a65c752db94de167e331bf4d70f8"
), 0x5C),
    (0x0B2B81F0, bytes.fromhex(
        "29200b22cf1fd75064a75020ec226fb8"
), 0x5C),
    (0x0B2B82F0, bytes.fromhex(
        "04b69f9239ebe8b2cb3829f64177ffad"
), 0x5C),
    (0x457B8AF0, bytes.fromhex(
        "47ec6015122ce3e04a226f319ffa973e"
), 0x5B),
    (0x2FD311F0, bytes.fromhex(
        "3a6b489686a5c880696ce64bf6041744"
), 0x47),
    (0x2FD312F0, bytes.fromhex(
        "c5fb6903207acfba2c90f8b84dd2f1de"
), 0x47),
    (0x2FD313F0, bytes.fromhex(
        "b024c81643e8f01c8c3067733e9635ef"
), 0x47),
    (0xD91680F0, bytes.fromhex(
        "2c229b123674116749d1d18892f6a1d8"
), 0x5D),
    (0xD91681F0, bytes.fromhex(
        "52b6366c8c467f7acc116299c199be98"
), 0x5D),
    (0x63BAB403, bytes.fromhex(
        "022b6721e786ad9173bcc9dec57a13a4"
), 0x51),
    # JPCSP-only tags (PRXDecrypter.java + KeyVault.java), byte-verified:
    # 0x89742B04 also in PPSSPP's g_tagInfo2 (DRM BB install patch, type 5
    # flow with its seed xor); 0x0DAA06F0 / 0xE92408F0 are JPCSP extras.
    (0x89742B04, bytes.fromhex(
        "d7ebc9247e233d8946e72e47addb0d09"
), 0x65),
    (0x0DAA06F0, bytes.fromhex(
        "ca267da2b9ce246efd32a897f47c1919"
), 0x65),
    (0xE92408F0, bytes.fromhex(
        "2484be35f0c591a33da594128fd04c01"
), 0x65),
    # PPSSPP-master DRM BB entries (type 5 flow, shared xor seed). The
    # 0x2E5E10F0/12F0/13F0 keys came in with the original pspdecrypt port;
    # 0x2E5E0AF0/11F0/80F0/90F0 are PPSSPP-only.
    (0x2E5E0AF0, bytes.fromhex(
        "acd76d90333738923141d636af9f1715"
), 0x48),
    (0x2E5E11F0, bytes.fromhex(
        "75ebe843f4878fd0147f7e39adaf049d"
), 0x48),
    (0x2E5E80F0, bytes.fromhex(
        "0f74af4375cdda398156d9613e16c892"
), 0x48),
    (0x2E5E90F0, bytes.fromhex(
        "67e48f4c08a07db15f51a77298a82d7e"
), 0x48),
    # Added from John-K/pspdecrypt (== PPSSPP Core/ELF/PrxDecrypter) + JPCSP KeyVault, byte-verified - see scripts/port_kirk_tags.py
]

# ~PSP tag -> (decrypt flow type, seed xor) for entries whose payload is
# NOT plain type 2. type 5: PRXType5 (pauth / DRM BB patch) - the seed XORs
# both kirk7 windows; type 6: PRXType6 ECDSA-signed modules. Byte sources:
# PPSSPP Core/ELF/PrxDecrypter.cpp g_tagInfo2 + JPCSP crypto/KeyVault.java.
_TAG_INFO_2_META = {
    0x2FD313F0: (5, bytes.fromhex("a91edd7b09bb22b59da33069136e0ed8")),
    0x2FD312F0: (5, bytes.fromhex("a91edd7b09bb22b59da33069136e0ed8")),
    0x2FD311F0: (5, bytes.fromhex("a91edd7b09bb22b59da33069136e0ed8")),
    0xD91680F0: (6, None),
    0xD91681F0: (6, None),
    0x89742B04: (5, bytes.fromhex("ff5ef1e9b1c93ec5dbe06782953a8ea5")),
    0x0DAA06F0: (5, bytes.fromhex("77322031df7f4b1c8dd7d2c323a9f8a9")),
    0xE92408F0: (5, bytes.fromhex("2a1bf2d511f893049bf7b17fc78f6a11")),
    # DRM BB install-package keys (PPSSPP master) share one xor seed
    0x2E5E0AF0: (5, bytes.fromhex("69ba5534f0c0d671e31fdb97e07cd22a")),
    0x2E5E10F0: (5, bytes.fromhex("69ba5534f0c0d671e31fdb97e07cd22a")),
    0x2E5E11F0: (5, bytes.fromhex("69ba5534f0c0d671e31fdb97e07cd22a")),
    0x2E5E12F0: (5, bytes.fromhex("69ba5534f0c0d671e31fdb97e07cd22a")),
    0x2E5E13F0: (5, bytes.fromhex("69ba5534f0c0d671e31fdb97e07cd22a")),
    0x2E5E80F0: (5, bytes.fromhex("69ba5534f0c0d671e31fdb97e07cd22a")),
    0x2E5E90F0: (5, bytes.fromhex("69ba5534f0c0d671e31fdb97e07cd22a")),
}

_KIRK = None  # lazily built singleton (table build is cheap but per-import)


def _kirk():
    global _KIRK
    if _KIRK is None:
        _KIRK = Kirk()
    return _KIRK


class KirkError(Exception):
    """A kirk command refused its input (bad mode / hash / alignment)."""


class Kirk:
    """Decrypt-side kirk commands, ported from kirk_engine.c (Draan /
    PPSSPP ext/libkirk). Only what module decryption needs: CMD1 (the
    signed+encrypted 'super' payload) and CMD7 (plain AES-CBC)."""

    def __init__(self):
        self._k1 = Aes128(_KIRK1_KEY)
        self._vault = {}
        for i in range(0x80):
            self._vault[i] = Aes128(_KIRK_KEYVAULT[i * 16:(i + 1) * 16])

    def _vault_key(self, seed):
        aes = self._vault.get(seed)
        if aes is None or not 0 <= seed < 0x80:
            raise KirkError("kirk keyseed 0x%X out of range" % seed)
        return aes

    def kirk7(self, data, keyseed):
        """CMD7: AES-CBC decrypt (IV 0) with the vault key for `keyseed`."""
        return self._vault_key(keyseed).cbc_decrypt(data)

    def cmd1(self, buf):
        """CMD1: decrypt a signed payload.

        buf layout (KIRK_CMD1_HEADER): 0x00 AES key + 0x10 CMAC key (both
        encrypted with the kirk1 key), 0x20 header CMAC, 0x30 data CMAC,
        0x60 mode(=1), 0x64 ecdsa flag, 0x70 data_size, 0x74 data_offset,
        payload at 0x90 + data_offset. Returns the decrypted bytes."""
        if len(buf) < 0x90:
            raise KirkError("kirk CMD1 buffer too small")
        mode = int.from_bytes(buf[0x60:0x64], "little")
        ecdsa = buf[0x64]
        data_size = int.from_bytes(buf[0x70:0x74], "little")
        data_offset = int.from_bytes(buf[0x74:0x78], "little")
        if mode != 1:
            raise KirkError("kirk CMD1 mode %d != 1" % mode)
        if data_size == 0:
            raise KirkError("kirk CMD1 empty payload")
        keys = self._k1.cbc_decrypt(buf[:0x20])
        aes = Aes128(keys[:16])
        chk = (data_size + 15) & ~15
        start = 0x90 + data_offset
        if start + chk > len(buf):
            raise KirkError("kirk CMD1 payload runs past buffer")
        if not ecdsa & 1:
            # CMAC-signed payload: verify both hashes (firmware / type 2
            # EBOOT.BIN modules). This is a real integrity check.
            cmac_key = Aes128(keys[16:32])
            end = 0x60 + 0x30 + data_offset + chk
            if end > len(buf):
                raise KirkError("kirk CMD1 payload runs past buffer")
            if cmac_key.cmac(buf[0x60:0x90]) != buf[0x20:0x30]:
                raise KirkError("kirk CMD1 header CMAC mismatch")
            if cmac_key.cmac(buf[0x60:end]) != buf[0x30:0x40]:
                raise KirkError("kirk CMD1 data CMAC mismatch")
        # else: ECDSA-signed payload (game EBOOTs on 1.5x-3.xx firmware).
        # Verifying those needs the Kirk1 ECDSA public key + curve math;
        # this decrypt-only port skips the authenticity check and goes
        # straight to the payload, like the original prxdecrypter did.
        # The hardware decrypts chk-aligned blocks and callers take the
        # first data_size bytes (gzip payloads are not 16-aligned).
        dec = aes.cbc_decrypt(buf[start:start + chk])
        return dec[:data_size]


def parse_psp_header(data):
    """Parse a ~PSP module header (see PrxDecrypter.h PSP_Header; field
    offsets double-checked against uofw include/loadelf.h PspHeader)."""
    if data[:4] != PSP_MAGIC or len(data) < PSP_HEADER_SIZE:
        raise IsoError("not a ~PSP module (bad magic or truncated header)")
    modname = data[0x0A:0x26].split(b"\0")[0].decode("latin-1")
    return {
        "attribute": int.from_bytes(data[0x04:0x06], "little"),
        "comp_attribute": int.from_bytes(data[0x06:0x08], "little"),
        "module_ver": (data[0x09] << 8) | data[0x08],
        "modname": modname,
        "elf_size": int.from_bytes(data[0x28:0x2C], "little"),
        "psp_size": int.from_bytes(data[0x2C:0x30], "little"),
        "entry": int.from_bytes(data[0x30:0x34], "little"),
        "mod_info_offset": int.from_bytes(data[0x34:0x38], "little"),
        "bss_size": int.from_bytes(data[0x38:0x3C], "little", signed=True),
        "devkitversion": int.from_bytes(data[0x78:0x7C], "little"),
        "decrypt_mode": data[0x7C],          # SceExecFileDecryptMode
        "overlap_size": int.from_bytes(data[0x7E:0x80], "little"),
        "comp_size": int.from_bytes(data[0xB0:0xB4], "little", signed=True),
        "tag": int.from_bytes(data[0xD0:0xD4], "little"),
    }


# uofw SceExecFileDecryptMode - diagnostics for retail boot failures
_DECRYPT_MODE_NAMES = {
    0: "no exec", 1: "bogus module", 2: "kernel module", 3: "vsh module",
    4: "user module", 9: "umd game exec", 10: "gamesharing exec",
    12: "ms updater", 13: "demo exec", 14: "app module", 18: "install exec",
    20: "pops exec", 23: "sprx",
}


def _decrypt_type0(d):
    """pspDecryptType0: game EBOOTs / modules with a table-1 tag."""
    if len(d) < 0x150:
        return None
    for tag, key, code, _extra in _TAG_INFO_1:
        if tag != int.from_bytes(d[0xD0:0xD4], "little"):
            continue
        if hashlib.sha1(key[:0x14] + d[0xE8:0x110] + d[0x110:0x150]
                        + d[0x80:0xD0] + d[:0x80]).digest() != d[0xD4:0xE8]:
            return None
        header = bytearray(d[0x110:0x150] + d[0x80:0xD0])  # 0x90 kirk block
        tmp = _kirk().kirk7(bytes(h ^ key[i + 0x14]
                                  for i, h in enumerate(header[:0x70])), code)
        for i in range(0x70):
            header[i] = tmp[i] ^ key[i + 0x20]
        out = bytearray(d)
        out[0x20:0xB0] = header
        out[0xB0:0x130] = d[:0x80]  # prxHeader behind the kirk header
        try:
            return _kirk().cmd1(bytes(out[0x20:])), None
        except KirkError:
            return None
    return None


def _decrypt_type1(d):
    """pspDecryptType1: table-1 tags whose header arrives kirk7-scrambled.

    PRXType1 re-layouts the file header (tag/sha1/unused | kirk block |
    prx header), kirk7-decrypts struct[0x10:0xB0], SHA1-checks, then runs
    the same CMD1 assembly as type 0."""
    if len(d) < 0x150:
        return None
    tag = int.from_bytes(d[0xD0:0xD4], "little")
    pti = next(((key, code) for t, key, code, _e in _TAG_INFO_1 if t == tag),
               None)
    if pti is None:
        return None
    key, code = pti
    st = bytearray(0x150)
    st[0x00:0x04] = d[0xD0:0xD4]                     # tag
    st[0x04:0x18] = d[0xD4:0xE8]                     # sha1
    st[0x18:0x40] = d[0xE8:0x110]                    # unused
    st[0x40:0xD0] = d[0x110:0x150] + d[0x80:0xD0]    # kirk block
    st[0xD0:0x150] = d[:0x80]                        # prx header
    st[0x10:0xB0] = _kirk().kirk7(bytes(st[0x10:0xB0]), code)
    if hashlib.sha1(key[:0x14] + bytes(st[0x18:0x150])).digest() \
            != bytes(st[0x04:0x18]):
        return None
    header = bytearray(st[0x40:0xD0])
    tmp = _kirk().kirk7(bytes(h ^ key[i + 0x14]
                              for i, h in enumerate(header[:0x70])), code)
    for i in range(0x70):
        header[i] = tmp[i] ^ key[i + 0x20]
    out = bytearray(d)
    out[0x20:0xB0] = header
    out[0xB0:0x130] = st[0xD0:0x150]
    try:
        return _kirk().cmd1(bytes(out[0x20:])), None
    except KirkError:
        return None


def _decrypt_type2(d):
    """pspDecryptType2: 2.71+ / 5.xx / 6.xx EBOOT.BIN and kernel modules."""
    if len(d) < 0x150:
        return None
    tag = int.from_bytes(d[0xD0:0xD4], "little")
    pti = None
    for t, key, code in _TAG_INFO_2:
        if t == tag:
            pti = (key, code)
            break
    if pti is None:
        return None
    key, code = pti
    # expandSeed: the 16-byte seed copied into nine 0x10-byte blocks with
    # each block's first byte replaced by its block number, then kirk7 -
    # result is the xor buffer used to unwrap the encrypted kirk header
    xb = bytearray()
    for blk in range(9):
        xb += bytes([blk]) + key[1:]
    xb = _kirk().kirk7(bytes(xb), code)
    # PRXType2 struct (re-layout of the header)
    st = bytearray(0x150)
    st[0:4] = d[0xD0:0xD4]                       # tag
    st[0x5C:0x6C] = d[0x140:0x150]               # id
    st[0x6C:0x80] = d[0x12C:0x140]               # sha1
    st[0x80:0xC0] = d[0x80:0xB0] + d[0xC0:0xD0]  # kirk header (split)
    st[0xC0:0xD0] = d[0xB0:0xC0]                 # kirk metadata (comp_size...)
    st[0xD0:0x150] = d[:0x80]                    # prx header
    st[0x5C:0xBC] = _kirk().kirk7(bytes(st[0x5C:0xBC]), code)
    if hashlib.sha1(bytes(st[0:4]) + xb[:0x10] + bytes(st[4:0x5C])
                    + bytes(st[0x5C:0x6C]) + bytes(st[0x80:0xC0])
                    + bytes(st[0xC0:0xD0]) + bytes(st[0xD0:0x150])).digest() \
            != bytes(st[0x6C:0x80]):
        return None
    # assemble the CMD1 buffer at header offset 0x20
    hdr = bytearray(0x90)
    hdr[0x70:0x80] = st[0xC0:0xD0]               # data_size / data_offset
    hb = bytes(st[0x80:0xC0])
    hdr[0:0x40] = bytes(h ^ xb[0x10 + i] for i, h in enumerate(hb))
    hdr[0:0x40] = _kirk().kirk7(bytes(hdr[0:0x40]), code)
    hdr[0:0x40] = bytes(h ^ xb[0x50 + i] for i, h in enumerate(hdr[:0x40]))
    hdr[0x60:0x64] = b"\x01\x00\x00\x00"         # mode 1
    out = bytearray(d)
    out[0x20:0xB0] = hdr
    out[0xB0:0x130] = st[0xD0:0x150]
    try:
        return _kirk().cmd1(bytes(out[0x20:])), None
    except KirkError:
        return None


def _expand_seed(key, code, bonus=None):
    """PrxDecrypter.c expandSeed: the 16-byte seed copied into nine
    0x10-byte blocks with each block's first byte replaced by its block
    number, kirk7'd, then optionally XORed with a 16-byte bonus seed
    (type 5 modules)."""
    xb = bytearray()
    for blk in range(9):
        xb += bytes([blk]) + key[1:]
    xb = bytearray(_kirk().kirk7(bytes(xb), code))
    if bonus:
        for i in range(len(xb)):
            xb[i] ^= bonus[i % 0x10]
    return bytes(xb)


def _decrypt_type5(d):
    """pspDecryptType5 (PrxDecrypter.c PRXType5): pauth / DRM BB patch
    modules. The file's kirk header + sha1[0:0x10] and the id window are
    seed-XORed kirk7 blobs; the kirk header is therefore unwrapped twice
    (once inside the 0x50/0x60 windows, once for the CMD1 header)."""
    if len(d) < 0x150:
        return None
    tag = int.from_bytes(d[0xD0:0xD4], "little")
    pti = next(((t, key, code) for t, key, code in _TAG_INFO_2 if t == tag),
               None)
    if pti is None:
        return None
    _t, key, code = pti
    typ, seed = _TAG_INFO_2_META.get(tag, (2, None))
    if typ != 5 or seed is None:
        return None
    xb = _expand_seed(key, code, seed)
    # PRXType5 struct (re-layout of the header)
    st = bytearray(0x150)
    st[0x00:0x04] = d[0xD0:0xD4]                   # tag
    st[0x5C:0x6C] = d[0x140:0x150]                 # id
    st[0x6C:0x80] = d[0x12C:0x140]                 # sha1
    st[0x80:0xC0] = d[0x80:0xB0] + d[0xC0:0xD0]    # kirk header (split)
    st[0xC0:0xD0] = d[0xB0:0xC0]                   # kirk metadata
    st[0xD0:0x150] = d[:0x80]                      # prx header
    # PRXType5::decrypt step 1: (kirk header + sha1[0:0x10]) xor seed -> kirk7
    data = bytearray(st[0x80:0xC0]) + bytearray(st[0x6C:0x7C])   # 0x50 bytes
    for i in range(0x50):
        data[i] ^= seed[i % 0x10]
    data = bytearray(_kirk().kirk7(bytes(data), code))
    st[0x80:0xC0] = data[:0x40]
    st[0x6C:0x7C] = data[0x40:0x50]
    # step 2: id..kirkHeader[0:0x3C] xor seed -> kirk7 (0x60-byte window)
    p = bytearray(st[0x5C:0xBC])
    for i in range(0x60):
        p[i] ^= seed[i % 0x10]
    st[0x5C:0xBC] = _kirk().kirk7(bytes(p), code)
    if hashlib.sha1(bytes(st[0x00:0x04]) + xb[:0x10] + bytes(st[0x04:0x5C])
                    + bytes(st[0x5C:0x6C]) + bytes(st[0x80:0xC0])
                    + bytes(st[0xC0:0xD0]) + bytes(st[0xD0:0x150])).digest() \
            != bytes(st[0x6C:0x80]):
        return None
    hdr = bytearray(0x90)
    hdr[0x70:0x80] = st[0xC0:0xD0]               # data_size / data_offset
    hb = bytes(st[0x80:0xC0])
    hdr[0:0x40] = bytes(h ^ xb[0x10 + i] for i, h in enumerate(hb))
    hdr[0:0x40] = _kirk().kirk7(bytes(hdr[0:0x40]), code)
    hdr[0:0x40] = bytes(h ^ xb[0x50 + i] for i, h in enumerate(hdr[:0x40]))
    hdr[0x60:0x64] = b"\x01\x00\x00\x00"         # mode 1
    out = bytearray(d)
    out[0x20:0xB0] = hdr
    out[0xB0:0x130] = st[0xD0:0x150]
    try:
        return _kirk().cmd1(bytes(out[0x20:])), None
    except KirkError:
        return None


def _decrypt_type6(d):
    """pspDecryptType6 (PrxDecrypter.c PRXType6): ECDSA-signed modules
    (0xD91680F0/0xD91681F0 era). Type-2 core plus the 0x20-byte ECDSA
    signature tail from file 0x10C, which rides in the CMD1 header."""
    if len(d) < 0x150:
        return None
    tag = int.from_bytes(d[0xD0:0xD4], "little")
    pti = next(((t, key, code) for t, key, code in _TAG_INFO_2 if t == tag),
               None)
    if pti is None:
        return None
    _t, key, code = pti
    typ, _seed = _TAG_INFO_2_META.get(tag, (2, None))
    if typ != 6:
        return None
    xb = _expand_seed(key, code)
    st = bytearray(0x150)
    st[0x00:0x04] = d[0xD0:0xD4]                   # tag
    st[0x3C:0x5C] = d[0x10C:0x12C]                 # ecdsa signature tail
    st[0x5C:0x6C] = d[0x140:0x150]                 # id
    st[0x6C:0x80] = d[0x12C:0x140]                 # sha1
    st[0x80:0xC0] = d[0x80:0xB0] + d[0xC0:0xD0]    # kirk header (split)
    st[0xC0:0xD0] = d[0xB0:0xC0]                   # kirk metadata
    st[0xD0:0x150] = d[:0x80]                      # prx header
    st[0x5C:0xBC] = _kirk().kirk7(bytes(st[0x5C:0xBC]), code)
    if hashlib.sha1(bytes(st[0x00:0x04]) + xb[:0x10] + bytes(st[0x04:0x3C])
                    + bytes(st[0x3C:0x5C]) + bytes(st[0x5C:0x6C])
                    + bytes(st[0x80:0xC0]) + bytes(st[0xC0:0xD0])
                    + bytes(st[0xD0:0x150])).digest() \
            != bytes(st[0x6C:0x80]):
        return None
    hdr = bytearray(0x90)
    hdr[0x40:0x60] = st[0x3C:0x5C]               # ECDSA signature tail
    hdr[0x70:0x80] = st[0xC0:0xD0]               # data_size / data_offset
    hb = bytes(st[0x80:0xC0])
    hdr[0:0x40] = bytes(h ^ xb[0x10 + i] for i, h in enumerate(hb))
    hdr[0:0x40] = _kirk().kirk7(bytes(hdr[0:0x40]), code)
    hdr[0:0x40] = bytes(h ^ xb[0x50 + i] for i, h in enumerate(hdr[:0x40]))
    hdr[0x60:0x64] = b"\x01\x00\x00\x00"         # mode 1
    hdr[0x64] = 1                                # ecdsa_hash -> skip CMAC check
    out = bytearray(d)
    out[0x20:0xB0] = hdr
    out[0xB0:0x130] = st[0xD0:0x150]
    try:
        return _kirk().cmd1(bytes(out[0x20:])), None
    except KirkError:
        return None


_DECRYPT_TYPES = (_decrypt_type0, _decrypt_type1, _decrypt_type2,
                  _decrypt_type5, _decrypt_type6)


def _tag_error_text(hdr):
    """Honest, actionable diagnostic for a ~PSP module whose tag has no
    open-source key. The tag/key tables above were cross-checked byte for
    byte against every public decrypter (pspdecrypt + PPSSPP g_tagInfo/
    g_tagInfo2, JPCSP PRXDecrypter.java, and the uofw 6.60 memlmd memcmp
    table - the real firmware matches tags exactly, no masking); a missing
    tag means Sony never published that key anywhere we can verify, so we
    say so instead of guessing bytes."""
    dm = hdr.get("decrypt_mode")
    dm_txt = "" if dm is None else " (decrypt mode %d = %s)" % (
        dm, _DECRYPT_MODE_NAMES.get(dm, "unknown"))
    # nearest known tag in the same family (same top 3 bytes), so the
    # message can point at the published key the file's tag almost matches
    fam = hdr["tag"] >> 8
    near = ""
    for t, _k, _c in _TAG_INFO_2:
        if t >> 8 == fam and t != hdr["tag"]:
            near = (" - the published 0x%06Xxx family key covers tag "
                    "0x%08X, but memlmd compares all 4 tag bytes, so the "
                    "key does not apply" % (fam, t))
            break
    return (
        "cannot decrypt ~PSP module '%s' (tag 0x%08X%s not in the "
        "open-source key tables%s) - this retail key has not been published "
        "by any open-source decrypter (pspdecrypt, PPSSPP, JPCSP and the "
        "uofw 6.60 memlmd tables were checked, %d tags ported and "
        "byte-verified); retail UMD images ship the same module "
        "unencrypted as PSP_GAME/SYSDIR/BOOT.BIN, which psp-zero tries "
        "automatically"
        % (hdr["modname"] or "?", hdr["tag"], dm_txt, near,
           len(_TAG_INFO_2)))


def _gzip_inflate(data):
    try:
        return zlib.decompressobj(31).decompress(data)
    except zlib.error as e:
        raise IsoError("gzip decompression failed: %s" % e)


def decrypt_psp_module(data):
    """Decrypt an encrypted PSP module (~PSP, i.e. EBOOT.BIN) to its ELF.

    Tries the open-source decrypt types 0 / 1 / 2 first (retail payloads),
    then falls back to the unencrypted shapes PPSSPP accepts (plain ELF or
    gzip behind the 0x150 header). Returns (elf_bytes, header dict).
    Raises IsoError with the tag if nothing worked."""
    hdr = parse_psp_header(data)
    module = data[:hdr["psp_size"]] if 0 < hdr["psp_size"] <= len(data) else data
    payload = None
    kind = None
    for fn in _DECRYPT_TYPES:
        res = fn(module)
        if res:
            payload, kind = res[0], fn.__name__
            break
    if payload is None:
        # not encrypted (or unknown tag): plain ELF / gzip behind the header
        if len(module) >= 0x154 and module[0x150:0x154] == b"\x7fELF":
            payload, kind = module[0x150:hdr["psp_size"]], "plain elf"
        elif (len(module) >= 0x152 and (hdr["comp_attribute"] & 1)
              and module[0x150:0x152] == b"\x1f\x8b"):
            payload, kind = _gzip_inflate(
                module[0x150:hdr["psp_size"]]), "gzip"
        else:
            raise IsoError(_tag_error_text(hdr))
    if payload[:2] == b"\x1f\x8b":
        payload, kind = _gzip_inflate(payload), kind + "+gzip"
    elif payload[:4] in (b"KL4E", b"KL3E", b"2RLZ"):
        raise IsoError(
            "module '%s' uses %s compression - not supported"
            % (hdr["modname"] or "?", payload[:4].decode("latin-1")))
    if payload[:4] != b"\x7fELF":
        raise IsoError(
            "decrypted module '%s' is not an ELF (starts %s)"
            % (hdr["modname"] or "?", payload[:4].hex()))
    hdr["decrypted"] = kind
    return payload, hdr


def parse_pbp(data):
    """PBP container -> {sfo, icon0, elf, eboot_info}. The ELF/PRX payload
    sits in one of the tail sections (slot 7 on standard builds, occasionally
    others), so every section is probed: plain ELF magic first, then ~PSP
    modules, which are kirk-decrypted (retail / PSN payloads)."""
    if len(data) < 40 or data[:4] != b"\x00PBP":
        raise IsoError("not a PBP file (bad magic)")
    offs = struct.unpack("<8I", data[8:40])
    out = {"sfo": None, "icon0": None, "elf": None, "eboot_info": None}
    for i in range(8):
        end = offs[i + 1] if i + 1 < 8 else len(data)
        if not (0 <= offs[i] <= end <= len(data)):
            continue
        sec = data[offs[i]:end]
        if i == 0 and sec[:4] == b"\x00PSF":
            out["sfo"] = sec
        elif i == 1 and sec[:8] == b"\x89PNG\r\n\x1a\n":
            out["icon0"] = sec
        elif sec[:4] == b"\x7fELF":
            out["elf"] = sec
        elif sec[:4] == PSP_MAGIC and out["elf"] is None:
            elf, hdr = decrypt_psp_module(sec)
            out["elf"] = elf
            out["eboot_info"] = hdr
    if out["elf"] is None:
        raise IsoError("no ELF/PRX payload found inside the PBP")
    return out


def load_psp_elf(mem, elf, base=PSP_USER_BASE, root_dir=None, iso=None):
    """Load a pspsdk-built user module into RAM the way the PSP kernel does:
    copy PT_LOAD segments to base, apply PSP relocations (SHT_PSPREL), then
    walk .lib.stub to bind every import stub to its NID. `iso` (an
    IsoReader) is mounted as disc0:/ for the module's file I/O. Returns
    {entry, module, hle, heap_end}."""
    if elf[:4] != b"\x7fELF":
        raise IsoError("payload is not an ELF")
    e_type, e_machine = struct.unpack("<HH", elf[16:20])
    if e_machine != 8:
        raise IsoError("ELF is not MIPS (e_machine=%d)" % e_machine)
    e_entry, e_phoff = struct.unpack("<II", elf[24:32])
    e_phnum = struct.unpack("<H", elf[44:46])[0]
    e_shoff = struct.unpack("<I", elf[32:36])[0]
    e_shnum = struct.unpack("<H", elf[48:50])[0]
    e_shstrndx = struct.unpack("<H", elf[50:52])[0]

    # 1. program headers: PT_LOAD at base
    phdrs = []
    for i in range(e_phnum):
        o = e_phoff + i * 32
        t, off, va, pa, fsz, msz, fl, al = struct.unpack("<8I", elf[o:o + 32])
        phdrs.append((t, off, va, fsz, msz))
    # PRX (e_type 0xFFA0) and EXEC files linked near 0 are load-relative and
    # need relocations; an EXEC already linked into the user window is placed
    # at its own addresses untouched.
    needs_reloc = e_type == ET_PSP_PRX or any(
        t == 1 and va < 0x08000000 for t, _, va, _, _ in phdrs)
    load_base = base if needs_reloc else 0
    for t, off, va, fsz, msz in phdrs:
        if t != 1:  # PT_LOAD
            continue
        if load_base + va + msz > len(mem.ram):
            raise IsoError("module too big for memory")
        seg = load_base + va
        mem.ram[seg:seg + fsz] = elf[off:off + fsz]
        if msz > fsz:
            mem.ram[seg + fsz:seg + msz] = bytes(msz - fsz)

    # 2. sections: relocation tables + .lib.stub
    secs = []
    for i in range(e_shnum):
        o = e_shoff + i * 40
        secs.append(struct.unpack("<10I", elf[o:o + 40]))
    shstr = secs[e_shstrndx] if e_shstrndx < len(secs) else None

    def sname(n):
        if shstr is None:
            return ""
        s = elf[shstr[4] + n:shstr[4] + shstr[5]]
        return s[:s.index(b"\0")].decode("latin-1")

    # 3. relocations (only for PSP PRX e_type 0xFFA0)
    _pend = []       # R_MIPS_HI16 sites waiting for their R_MIPS_LO16 pair
    _hi16_val = 0    # most recent HI16 immediate (JPCSP-style AHL handling)
    if e_type == ET_PSP_PRX:
        for w in secs:
            if w[1] != SHT_PSPREL:
                continue
            _, _, _, _, off, size, _, info, _, _ = w
            for j in range(size // 8):
                r_off, r_info = struct.unpack("<II", elf[off + j * 8:off + j * 8 + 8])
                typ = r_info & 0xFF
                # PSP PRX (pspsdk links at 0, one segment at vaddr 0):
                # r_offset is the module address of the patch site and the
                # addends are module addresses, so both shift by the load
                # base exactly once.
                a32 = load_base + r_off
                if a32 + 4 > len(mem.ram):
                    raise IsoError("relocation out of range")
                data = int.from_bytes(mem.ram[a32:a32 + 4], "little")
                S = load_base
                if typ == 2:      # R_MIPS_32
                    data = (data + S) & 0xFFFFFFFF
                elif typ == 4:    # R_MIPS_26
                    idx = ((data & 0x03FFFFFF) << 2) + S
                    data = (data & 0xFC000000) | ((idx >> 2) & 0x03FFFFFF)
                elif typ == 5:    # R_MIPS_HI16 - patched via pending list below
                    _hi16_val = data & 0xFFFF
                    _pend.append((a32, data))
                    continue
                elif typ == 6:    # R_MIPS_LO16 - also resolves pending HI16s
                    lo = data & 0xFFFF
                    ahl = ((_hi16_val << 16) | lo) & 0xFFFFFFFF
                    res = (ahl + S) & 0xFFFFFFFF
                    data = (data & 0xFFFF0000) | (res & 0xFFFF)
                    while _pend:
                        h32, hdata = _pend.pop()
                        hres = ((hdata & 0xFFFF) << 16) + lo + S
                        if lo & 0x8000:
                            hres -= 0x10000
                        if hres & 0x8000:
                            hres += 0x10000
                        hdata = (hdata & 0xFFFF0000) | ((hres >> 16) & 0xFFFF)
                        mem.ram[h32:h32 + 4] = hdata.to_bytes(4, "little")
                elif typ == 1:    # R_MIPS_16
                    data = (data & 0xFFFF0000) | ((data + S) & 0xFFFF)
                elif typ == 7:    # R_MIPS_GPREL16 - ignored by the PSP
                    pass
                else:
                    raise IsoError("unsupported relocation type %d" % typ)
                mem.ram[a32:a32 + 4] = data.to_bytes(4, "little")

    # 4. imports: walk .lib.stub (20-byte entries), bind stubs to NIDs
    hle = PspHLE(mem, root_dir=root_dir, iso=iso)
    module_name = "?"
    for w in secs:
        if shstr is None:
            break
        if sname(w[0]) == ".rodata.sceModuleInfo":
            mi = elf[w[4]:w[4] + w[5]]
            module_name = mi[4:32].split(b"\0")[0].decode("latin-1") or "?"
        # retail ELBs carry one .lib.stub section per import library
        # (pspsdk numbers them .lib.stub2, .lib.stub3, ...)
        if not sname(w[0]).startswith(".lib.stub"):
            continue
        _, _, _, vaddr, off, size, _, _, _, _ = w
        for i in range(size // 20):
            o = off + i * 20
            name_ptr, _verattr, w2, nidtable, stubtable = struct.unpack(
                "<IIIII", elf[o:o + 20])
            count = w2 >> 16
            if count == 0 or stubtable == 0 or nidtable == 0:
                continue
            libname = "?"
            # name strings live where name_ptr points (module-relative VMA)
            for w2s in secs:
                if w2s[1] != 1:  # SHT_PROGBITS
                    continue
                if w2s[3] <= name_ptr < w2s[3] + w2s[5]:
                    fo = w2s[4] + (name_ptr - w2s[3])
                    libname = elf[fo:fo + 48].split(b"\0")[0].decode("latin-1")
                    break
            for k in range(count):
                # NID tables live in the loaded module: read them from RAM
                # (nidtable is a module vaddr, not a file offset)
                nid = int.from_bytes(mem.ram[load_base + nidtable + 4 * k:
                                             load_base + nidtable + 4 * k + 4], "little")
                stub_va = load_base + stubtable + 8 * k
                hle.stubs[stub_va] = nid
                if nid not in hle.names:
                    hle.names[nid] = "%s/0x%08X" % (libname, nid)
                if libname in ("sceGe_user", "sceGe_driver"):
                    hle.uses_ge = True

    # 5. heap goes above the loaded image
    heap_end = load_base
    for t, off, va, fsz, msz in phdrs:
        if t == 1:
            heap_end = max(heap_end, load_base + va + msz)
    hle._heap = 0
    return {
        "entry": load_base + e_entry,
        "module": module_name,
        "hle": hle,
        "heap_end": heap_end,
    }


def fb_to_ppm(mem, fb, w=PSP_FW_WIDTH, h=PSP_FW_HEIGHT, zoom=1):
    """Framebuffer -> PPM at the PSP's 480x272 - the EBOOT-mode blit.
    Supports the two pixel formats homebrew actually uses (565 and 8888)
    plus a stride that is wider than the visible width."""
    ptr, stride, fmt, _ = fb
    stride = stride or w
    bpp = 4 if fmt == 3 else 2
    span = stride * bpp * h
    a = ptr & 0xFFFFFFFF
    if a & 0x80000000:
        a &= 0x1FFFFFFF
    if a & 0x04000000:
        voff = a & 0x01FFFFFF
        if voff + span > len(mem.vram):
            raise MemError("framebuffer 0x%08X outside VRAM" % (ptr & 0xFFFFFFFF))
        raw = bytes(mem.vram[voff:voff + span])
    elif a + span <= len(mem.ram):
        raw = bytes(mem.ram[a:a + span])
    else:
        raise MemError("framebuffer 0x%08X not mapped" % (ptr & 0xFFFFFFFF))
    if stride != w:
        rowb = w * bpp
        raw = b"".join(raw[y * stride * bpp:y * stride * bpp + rowb] for y in range(h))
    if fmt == 3:
        # 0xAARRGGBB little-endian: bytes are B G R A per pixel
        return _ppm_planes(raw[2::4], raw[1::4], raw[0::4], w, h, zoom)
    # 565 (and, approximated, 5551/4444): the standard demo pipeline
    return _ppm_565(raw, w, h, zoom)


def ppm_to_rows(ppm):
    """P6 PPM bytes -> rows of (r, g, b) tuples (the decode_png shape), so a
    frame can be re-encoded with encode_png for screenshots."""
    parts = ppm.split(b"\n", 3)
    w, h = (int(x) for x in parts[1].split())
    pix = parts[3]
    rows = []
    for y in range(h):
        base = y * w * 3
        rows.append(tuple(zip(pix[base:base + w * 3:3],
                              pix[base + 1:base + w * 3:3],
                              pix[base + 2:base + w * 3:3])))
    return rows


def iso_load_eboot(iso):
    """Read an ISO/CSO's boot module and turn it into a loadable ELF.

    Tries PSP_GAME/SYSDIR/EBOOT.BIN first (kirk-decrypted for retail
    modules, plain ELF for homebrew ones). If that module cannot be
    decrypted, falls back to PSP_GAME/SYSDIR/BOOT.BIN - retail UMD images
    carry the same executable unencrypted under that name (this is the
    copy the firmware's own disc tools read), so discs with a private
    per-firmware EBOOT tag still boot. Returns (elf_bytes, header dict)."""
    eboot_err = None
    try:
        rec = iso.find("PSP_GAME/SYSDIR/EBOOT.BIN")
        data = iso.read_extent(rec["lba"], rec["size"])
        if data[:4] == b"\x7fELF":
            return data, {"modname": "?", "decrypted": "plain elf"}
        return decrypt_psp_module(data)
    except IsoError as e:
        eboot_err = e
    try:
        rec = iso.find("PSP_GAME/SYSDIR/BOOT.BIN")
        data = iso.read_extent(rec["lba"], rec["size"])
    except IsoError:
        raise eboot_err
    if data[:4] == b"\x7fELF":
        return data, {"modname": "?", "decrypted": "plain elf (BOOT.BIN)"}
    return decrypt_psp_module(data)


def boot_elf(mem, elf, root_dir=None, iso=None):
    """Common EBOOT boot sequence: load the ELF, wire CPU + HLE, set the
    stack. Returns (cpu, hle, info)."""
    info = load_psp_elf(mem, elf, root_dir=root_dir, iso=iso)
    cpu = MIPS(mem)
    cpu.start(info["entry"])
    hle = info["hle"]
    hle.cpu = cpu
    cpu.hle = hle
    cpu.r[29] = PSP_STACK_TOP - 64
    hle.spawn_main()   # module_start runs as the root thread of the scheduler
    return cpu, hle, info


def run_module(elf, frames=10, input_bits=0, trace=False, verbose=False,
               iso=None):
    """Load and run a decrypted module ELF headless. Returns (cpu, hle, ppms)."""
    mem = Memory()
    cpu, hle, _info = boot_elf(mem, elf, iso=iso)
    cpu.trace = trace
    ppms = []
    for i in range(frames):
        hle.buttons = input_bits
        cpu.run_frame()
        hle.frames += 1
        try:
            ppms.append(fb_to_ppm(mem, hle.fb))
        except MemError as e:
            if verbose:
                print("frame %d: %s" % (i, e))
            ppms.append(b"")
    return cpu, hle, ppms


def run_eboot(path, frames=10, input_bits=0, trace=False, verbose=False):
    """Load and run an EBOOT.PBP headless - the CLI/test entry point.
    Encrypted payloads (~PSP, retail / PSN) are kirk-decrypted first.
    Returns (cpu, hle, ppms)."""
    with open(path, "rb") as f:
        pbp = parse_pbp(f.read())
    return run_module(pbp["elf"], frames=frames, input_bits=input_bits,
                      trace=trace, verbose=verbose)


# ----------------------------------------------------------------- cli ------
def cmd_inspect(args):
    iso = IsoReader(args.image)
    kind = "CSO (compressed ISO)" if iso.cso else "ISO9660"
    print(paint("image      ", C.BOLD) + "{}  ({} bytes)".format(kind, iso.total))
    print(paint("volume id  ", C.BOLD) + iso.volume_id)
    print(
        paint("filesystem ", C.BOLD)
        + ("Joliet (unicode names)" if iso.use_joliet else "plain ISO9660")
    )
    print()
    print(paint("contents", C.BOLD))
    shown = 0
    for rel, is_dir, size in iso.walk():
        tag = hint("<dir>") if is_dir else "{} bytes".format(size)
        print("  {:40s} {}".format(rel, tag))
        shown += 1
        if shown >= 100:
            print(hint("  ... (truncated at 100 entries)"))
            break
    print()
    try:
        rec = iso.find("PSP_GAME/PARAM.SFO")
        sfo = parse_sfo(iso.read_extent(rec["lba"], rec["size"]))
        print(paint("title      ", C.BOLD) + str(sfo.get("TITLE", "?")))
        tid = sfo.get("DISC_ID") or sfo.get("TITLE_ID") or "?"
        print(paint("game id    ", C.BOLD) + str(tid))
        for k in ("PARENTAL_LEVEL", "REGION_CODE", "FW_VERSION"):
            if k in sfo:
                print(paint("{:20s}".format(k.lower()), C.BOLD) + str(sfo[k]))
    except IsoError as e:
        print(hint("no PARAM.SFO: {}".format(e)))
    try:
        elf, hdr = iso_load_eboot(iso)
        note = ""
        kind = hdr.get("decrypted") or ""
        if kind.startswith("_decrypt"):
            note = " - kirk-decrypted (tag 0x%08X)" % hdr["tag"]
        elif kind:
            note = " - " + kind
        modname = hdr.get("modname") or "?"
        print(
            paint("eboot      ", C.BOLD)
            + "module '{}'{}, {} bytes - bootable (shell: press O; CLI: boot)".format(
                modname, note, len(elf))
        )
    except IsoError as e:
        print(hint("EBOOT.BIN: {}".format(e)))


def cmd_icon(args):
    iso = IsoReader(args.image)
    wanted = [("icon (ICON0)", "PSP_GAME/ICON0.PNG")]
    if args.pic:
        wanted.append(("background (PIC1)", "PSP_GAME/PIC1.PNG"))
    any_shown = False
    for label, path in wanted:
        try:
            rec = iso.find(path)
        except IsoError:
            continue
        data = iso.read_extent(rec["lba"], rec["size"])
        try:
            rows = decode_png(data)
        except IsoError as e:
            print(err("{}: {}".format(path, e)))
            continue
        print(paint("{}  {}x{}".format(label, len(rows[0]), len(rows)), C.BOLD))
        print(icon_to_ascii(rows, cols=args.cols, color=not args.ascii_only))
        if args.save:
            os.makedirs(args.save, exist_ok=True)
            out = os.path.join(args.save, path.replace("/", "_"))
            with open(out, "wb") as f:
                f.write(data)
            print(hint("saved: " + out))
        print()
        any_shown = True
    if not any_shown:
        print(err("no ICON0.PNG in image"))


def cmd_sfo(args):
    iso = IsoReader(args.image)
    rec = iso.find("PSP_GAME/PARAM.SFO")
    sfo = parse_sfo(iso.read_extent(rec["lba"], rec["size"]))
    for k in sorted(sfo):
        print("{:20s} {}".format(k, sfo[k]))


def cmd_dis(args):
    with open(args.file, "rb") as f:
        data = f.read()
    base = int(args.base, 0)
    start = int(args.offset, 0) if args.offset else 0
    for i in range(start, min(len(data), start + 4 * args.count), 4):
        (word,) = struct.unpack_from("<I", data, i)
        print("%08X  %08X  %s" % (base + i, word, disasm_line(word, base + i)))


def cmd_run(args):
    mem = Memory()
    cpu = MIPS(mem)
    cpu.trace = args.trace
    info = None
    if args.target == "demo":
        info, code = build_demo(args.name)
        mem.ram[LOAD_BASE : LOAD_BASE + len(code)] = code
        cpu.start(LOAD_BASE + info["entry"])
    else:
        with open(args.name, "rb") as f:
            code = f.read()
        base = int(args.base, 0)
        mem.ram[base : base + len(code)] = code
        cpu.start(base)
    bits = 0
    for name in (args.input or "").split(","):
        name = name.strip().lower()
        if name in ("up", "w"):
            bits |= 4
        elif name in ("down", "s"):
            bits |= 8
        elif name in ("left", "a"):
            bits |= 1
        elif name in ("right", "d"):
            bits |= 2
        elif name in ("cross", "z"):
            bits |= 16
    if info:
        run_frames(cpu, args.frames, bits)
    else:
        limit = args.steps if args.steps is not None else 1_000_000
        for _ in range(limit):
            if not cpu.running:
                break
            cpu.step()
    if cpu.output:
        print(paint("output", C.BOLD) + ": " + " ".join(cpu.output[-60:]))
    print(
        paint("exit", C.BOLD)
        + ": code {} after {} steps".format(cpu.exit_code, cpu.steps)
    )
    regs = "  ".join(
        "{}={:#x}".format(REG_NAMES[i], cpu.r[i]) for i in range(1, 32) if cpu.r[i]
    )
    if regs:
        print(paint("regs", C.BOLD) + "   " + regs)
    if info and args.shot:
        with open(args.shot, "wb") as f:
            f.write(encode_png(vram_to_rows(mem, info["width"], info["height"])))
        print(hint("screenshot: " + args.shot))


def cmd_boot(args):
    """Boot a real EBOOT: .pbp (homebrew or kirk-encrypted), or an
    .iso/.cso whose EBOOT.BIN gets decrypted, and run some frames."""
    path = args.file
    elf, hdr, title = None, None, None
    if path.lower().endswith(".pbp"):
        with open(path, "rb") as f:
            pbp = parse_pbp(f.read())
        elf, hdr = pbp["elf"], pbp.get("eboot_info")
        if pbp.get("sfo"):
            try:
                title = str(parse_sfo(pbp["sfo"]).get("TITLE"))
            except IsoError:
                pass
    else:
        iso = IsoReader(path)
        elf, hdr = iso_load_eboot(iso)
        try:
            rec = iso.find("PSP_GAME/PARAM.SFO")
            title = str(parse_sfo(iso.read_extent(rec["lba"], rec["size"])).get("TITLE"))
        except IsoError:
            pass
    name = (hdr or {}).get("modname") or title or os.path.basename(path)
    kind = (hdr or {}).get("decrypted") or "plain elf"
    print(paint("module", C.BOLD) + ": {}  ({})".format(name, kind))
    iso_obj = None
    if not path.lower().endswith(".pbp"):
        try:
            iso_obj = IsoReader(path)
        except IsoError:
            iso_obj = None
    cpu, hle, ppms = run_module(elf, frames=args.frames,
                                input_bits=_input_bits(args.input),
                                trace=args.trace, verbose=args.verbose,
                                iso=iso_obj)
    if hle.stdout:
        print(paint("output", C.BOLD) + ": " + " ".join(hle.stdout[-60:]))
    if hle.missing:
        print(hint("unimplemented imports called: " + ", ".join(hle.missing)))
    if cpu.bad_ops:
        print(hint("unimplemented instructions hit as NOPs: " + ", ".join(
            "{} x{}".format("/".join(str(p) for p in k), v)
            for k, v in list(cpu.bad_ops.items())[:8])))
    if args.shot and ppms and ppms[-1]:
        with open(args.shot, "wb") as f:
            f.write(encode_png(ppm_to_rows(ppms[-1])))
        print(hint("screenshot: " + args.shot))
    print(paint("frames", C.BOLD) + ": {}  steps: {}".format(args.frames, cpu.steps))


def _input_bits(names):
    bits = 0
    for name in (names or "").split(","):
        name = name.strip().lower()
        if name in ("up", "w"):
            bits |= 4
        elif name in ("down", "s"):
            bits |= 8
        elif name in ("left", "a"):
            bits |= 1
        elif name in ("right", "d"):
            bits |= 2
        elif name in ("cross", "z"):
            bits |= 16
        elif name in ("circle", "x"):
            bits |= 32
        elif name in ("square", "q"):
            bits |= 64
        elif name in ("triangle", "e"):
            bits |= 128
        elif name == "start":
            bits |= PSP_BTN_START
        elif name == "select":
            bits |= PSP_BTN_SELECT
    return bits


def main():
    _enable_windows_vt()
    p = argparse.ArgumentParser(
        prog="pspzero", description="from-scratch PSP emulator lab (see README)"
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("boot", help="boot a real EBOOT (.pbp / .iso / .cso)")
    s.add_argument("file")
    s.add_argument("--frames", type=int, default=60)
    s.add_argument("--input", default="", help="held inputs: up,down,left,right,cross,...")
    s.add_argument("--shot", default=None, help="save the last frame as a PNG")
    s.add_argument("--trace", action="store_true", help="print every instruction")
    s.add_argument("--verbose", action="store_true")

    s = sub.add_parser("inspect", help="parse a PSP game image (.iso / .cso)")
    s.add_argument("image")

    s = sub.add_parser("icon", help="render the game icon in the terminal")
    s.add_argument("image")
    s.add_argument("--save", default=None, help="also save the raw PNGs to a folder")
    s.add_argument("--pic", action="store_true", help="also render the background")
    s.add_argument("--cols", type=int, default=60)
    s.add_argument("--ascii-only", action="store_true")

    s = sub.add_parser("sfo", help="dump all PARAM.SFO metadata")
    s.add_argument("image")

    s = sub.add_parser("dis", help="disassemble MIPS machine code from a file")
    s.add_argument("file")
    s.add_argument("--base", default="0x0")
    s.add_argument("--offset", default=None)
    s.add_argument("--count", type=int, default=40)

    s = sub.add_parser("run", help="execute a demo or raw machine code on the CPU")
    s.add_argument("target", choices=("demo", "file"))
    s.add_argument("name", help="demo name (starfield, pong, plasma) or file path")
    s.add_argument("--base", default="0x0")
    s.add_argument("--frames", type=int, default=60)
    s.add_argument("--steps", type=int, default=None)
    s.add_argument("--input", default="", help="held inputs: up,down,left,right,cross")
    s.add_argument("--trace", action="store_true", help="print every instruction")
    s.add_argument("--shot", default=None, help="save a PNG screenshot (demos)")

    args = p.parse_args()
    try:
        {
            "boot": cmd_boot,
            "inspect": cmd_inspect,
            "icon": cmd_icon,
            "sfo": cmd_sfo,
            "dis": cmd_dis,
            "run": cmd_run,
        }[args.cmd](args)
    except IsoError as e:
        print(err("error: {}".format(e)))
        sys.exit(1)
    except MemError as e:
        print(err("memory: {}".format(e)))
        sys.exit(1)
    except CpuError as e:
        print(err("cpu: {}".format(e)))
        sys.exit(1)


if __name__ == "__main__":
    main()


