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
MIPS code. Retail games stay out of reach (their EBOOT.BIN is encrypted, and the
GE/GPU is still on the roadmap). See README for details and the roadmap.

Usage (terminal tools):
  pspzero.py inspect GAME.iso            image type, file tree, metadata
  pspzero.py icon GAME.iso --save DIR    render the game icon in the terminal
  pspzero.py sfo GAME.iso                full PARAM.SFO dump
  pspzero.py dis FILE --base 0x10000     disassemble MIPS32 machine code
  pspzero.py run demo pong --frames 300  execute a demo on the CPU core
  pspzero.py run FILE --base 0x0         execute a raw machine code file
"""

import argparse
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
        self.pc = 0
        self.npc = 0
        self.running = True
        self.frame_done = False
        self._nullify = False
        self.exit_code = 0
        self.output = []
        self.trace = False
        self.steps = 0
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
                raise CpuError(
                    "unknown instruction 0x%08X (SPECIAL fn=%d) at 0x%08X" % (word, fn, pc)
                )
            return None
        if op == 16:  # COP0: homebrew only touches it lightly - fake reads
            if rs == 0:   # mfc0: report a benign zero (Status=0 etc.)
                R[rt] = 0
                return None
            if rs == 4:   # mtc0: ignore
                return None
            raise CpuError("unsupported COP0 op rs=%d at 0x%08X" % (rs, pc))
        if op == 17:
            return self._fpu(word, pc)
        if op in (53, 61):  # ldc1 / sdc1: 64-bit FPU loads, rare
            return self._fpu(word, pc)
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
            raise CpuError("unknown SPECIAL2 fn=%d at 0x%08X" % (fn, pc))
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
            raise CpuError("unknown SPECIAL3 fn=%d sa=%d at 0x%08X" % (fn, sh, pc))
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
            raise CpuError(
                "unknown instruction 0x%08X (op=%d) at 0x%08X" % (word, op, pc)
            )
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
        if op in (17, 53, 61, 47, 51):  # COP1 FPU / ldc1 / sdc1 / cache / pref
            return "line"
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
        if op in (17, 53, 61):  # COP1 (FPU) + ldc1/sdc1 via one helper
            out.append("cpu._fpu(%d, %d)" % (word, pc))
            return
        if op in (47, 51):  # cache / pref: nothing to do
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
                raise CpuError("unknown FPU op 0x%08X (rs=%d fn=%d) at 0x%08X"
                               % (word, rs, fn, pc))
            return None
        raise CpuError("unknown COP1 op 0x%08X (rs=%d) at 0x%08X" % (word, rs, pc))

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
        raise CpuError("bad load op %d at 0x%08X" % (op, pc))

    def _fb_store(self, op, addr, val, pc):
        if op == 43:
            self.m.w32(addr, val)
        elif op == 41:
            self.m.w16(addr, val)
        elif op == 40:
            self.m.w8(addr, val)
        else:
            raise CpuError("bad store op %d at 0x%08X" % (op, pc))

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
        raise CpuError("bad exotic op at 0x%08X" % pc)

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
                raise CpuError(
                    "unknown instruction 0x%08X (op=%d) at 0x%08X" % (word, word >> 26, pc)
                )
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
    }


class PspHLE:
    """Services PSP SDK imports for a running EBOOT. stubs maps each import
    stub address to its NID; the CPU dispatches to call() whenever execution
    lands on one. Handler semantics are minimal-but-honest: enough for
    pspsdk text/framebuffer homebrew to behave like it does on hardware."""

    def __init__(self, mem, root_dir=None):
        self.m = mem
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

    def h_sceDisplayWaitVblankStart(self):
        self.cpu.frame_done = True
        return None

    def h_sceDisplayWaitVblank(self):
        self.cpu.frame_done = True
        return None

    def h_sceDisplayWaitVblankCB(self):
        self.cpu.frame_done = True
        return None

    def h_sceDisplayWaitVblankStartCB(self):
        self.cpu.frame_done = True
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
    def h_sceKernelCreateThread(self):
        a = self._args(6)
        self._thread_entry = a[1]
        self._thread_stack = a[3]
        self.cpu.r[2] = self._tid  # thread id
        self._tid += 1
        return None

    def h_sceKernelStartThread(self):
        a = self._args(3)
        # copy the arg block onto the fresh thread stack, PSP-style
        arglen = a[1]
        argp = a[2]
        stack = PSP_STACK_TOP
        if arglen:
            arglen = min(arglen, 4096)
            sp = (stack - arglen) & 0xFFFFFFF0
            off = self._buf_off(sp, arglen)
            src = self._buf_off(argp, arglen)
            if off is not None and src is not None:
                off[0][off[1]:off[1] + arglen] = bytes(src[0][src[1]:src[1] + arglen])
        else:
            sp = stack
        R = self.cpu.r
        R[29] = sp - 64  # room for a small caller frame
        R[4] = arglen
        R[5] = sp
        R[6] = 0
        R[7] = 0
        return self._thread_entry or self.cpu.r[31]

    def h_sceKernelDeleteThread(self):
        return None

    def h_sceKernelExitThread(self):
        self.parked = True
        self.exit_status = _s32(self.cpu.r[4])
        self.cpu.frame_done = True
        return None

    def h_sceKernelExitDeleteThread(self):
        self.parked = True
        self.exit_status = _s32(self.cpu.r[4])
        self.cpu.frame_done = True
        return None

    def h_sceKernelSleepThread(self):
        self.cpu.frame_done = True
        return None

    def h_sceKernelSleepThreadCB(self):
        self.cpu.frame_done = True
        return None

    def h_sceKernelDelayThread(self):
        self.cpu.frame_done = True  # 1 simulated frame per delay call
        return None

    def h_sceKernelDelayThreadCB(self):
        self.cpu.frame_done = True
        return None

    def h_sceKernelGetThreadId(self):
        self.cpu.r[2] = self._tid - 1
        return None

    def h_sceKernelGetThreadCurrentPriority(self):
        self.cpu.r[2] = 0x20
        return None

    def h_sceKernelChangeThreadPriority(self):
        return None

    def h_sceKernelWaitThreadEnd(self):
        return None

    def h_sceKernelCreateCallback(self):
        self.cpu.r[2] = 0x51
        return None

    def h_sceKernelGetSystemTimeWide(self):
        self.cpu.r[2] = int((time.monotonic() - self._t0) * 1000000) & 0xFFFFFFFF
        return None

    # semaphores / event flags / mutexes: immediate-success fakes
    def h_sceKernelCreateSema(self):
        self.cpu.r[2] = 0x60
        return None

    def h_sceKernelDeleteSema(self):
        return None

    def h_sceKernelWaitSema(self):
        return None

    def h_sceKernelWaitSemaCB(self):
        return None

    def h_sceKernelSignalSema(self):
        return None

    def h_sceKernelReferSemaStatus(self):
        return None

    def h_sceKernelCreateEventFlag(self):
        self.cpu.r[2] = 0x70
        return None

    def h_sceKernelDeleteEventFlag(self):
        return None

    def h_sceKernelSetEventFlag(self):
        return None

    def h_sceKernelClearEventFlag(self):
        return None

    def h_sceKernelWaitEventFlag(self):
        return None

    def h_sceKernelWaitEventFlagCB(self):
        return None

    def h_sceKernelReferEventFlagStatus(self):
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
        for pre in ("ms0:/", "ms0:", "disc0:/", "ef0:/"):
            if low.startswith(pre):
                rel = p[len(pre):].lstrip("/")
                base = self.root_dir or "."
                return os.path.join(base, "memstick", rel)
        return None  # unsupported device - caller reports not-found

    def h_sceIoOpen(self):
        a = self._args(3)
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
        fd = max(4, len(self._fds) + 4)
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
        hp = self._host_path(a[0])
        if hp is None or not os.path.exists(hp):
            self.cpu.r[2] = 0x80020321
            return None
        st = os.stat(hp)
        mode = 0x21FF if os.path.isfile(hp) else 0x11FF  # SCE_S_IFREG/IFDIR | 0777
        rec = struct.pack("<II", mode, 0, st.st_size, 0, 0, 0, 0, 0, 0, 0)
        off = self._buf_off(a[1], len(rec))
        if off is not None:
            off[0][off[1]:off[1] + len(rec)] = rec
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
        hp = self._host_path(a[0])
        if hp is None or not os.path.isdir(hp):
            self.cpu.r[2] = 0x80020321
            return None
        did = len(self._dirs) + 1
        self._dirs[did] = sorted(os.listdir(hp))
        self._dir_paths[did] = hp
        self.cpu.r[2] = did
        return None

    def h_sceIoDread(self):
        a = self._args(2)
        entries = self._dirs.get(a[0])
        if not entries:
            self.cpu.r[2] = 0  # end of directory
            return None
        name = entries.pop(0)
        mode = 0x21FF
        rec = struct.pack("<II", mode, 0, 0, 0, 0, 0, 0, 0, 0, 0)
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
        self.cpu.r[2] = 1
        return None

    def h_sceGeListEnQueueHead(self):
        self.uses_ge = True
        self.cpu.r[2] = 1
        return None

    def h_sceGeListUpdateStallAddr(self):
        return None

    def h_sceGeListSync(self):
        return None

    def h_sceGeDrawSync(self):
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


def parse_pbp(data):
    """PBP container -> {sfo, icon0, elf}. The ELF/PRX payload sits in one of
    the tail sections (slot 7 on standard builds, occasionally others), so
    every section is probed for ELF magic."""
    if len(data) < 40 or data[:4] != b"\x00PBP":
        raise IsoError("not a PBP file (bad magic)")
    offs = struct.unpack("<8I", data[8:40])
    out = {"sfo": None, "icon0": None, "elf": None}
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
    if out["elf"] is None:
        raise IsoError("no ELF/PRX payload found inside the PBP")
    return out


def load_psp_elf(mem, elf, base=PSP_USER_BASE, root_dir=None):
    """Load a pspsdk-built user module into RAM the way the PSP kernel does:
    copy PT_LOAD segments to base, apply PSP relocations (SHT_PSPREL), then
    walk .lib.stub to bind every import stub to its NID. Returns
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
    hle = PspHLE(mem, root_dir=root_dir)
    module_name = "?"
    for w in secs:
        if shstr is None:
            break
        if sname(w[0]) == ".rodata.sceModuleInfo":
            mi = elf[w[4]:w[4] + w[5]]
            module_name = mi[4:32].split(b"\0")[0].decode("latin-1") or "?"
        if sname(w[0]) != ".lib.stub":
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


def run_eboot(path, frames=10, input_bits=0, trace=False, verbose=False):
    """Load and run an EBOOT.PBP headless - the CLI/test entry point.
    Returns (cpu, hle, ppms)."""
    with open(path, "rb") as f:
        pbp = parse_pbp(f.read())
    mem = Memory()
    info = load_psp_elf(mem, pbp["elf"], root_dir=os.path.dirname(os.path.abspath(path)))
    cpu = MIPS(mem)
    cpu.trace = trace
    cpu.start(info["entry"])
    hle = info["hle"]
    hle.cpu = cpu
    cpu.hle = hle
    cpu.r[29] = PSP_STACK_TOP - 64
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
        rec = iso.find("PSP_GAME/SYSDIR/EBOOT.BIN")
        head = iso.read_extent(rec["lba"], min(16, rec["size"]))
        if head[:4] == b"\x7EPSP":
            print(
                paint("eboot      ", C.BOLD)
                + "retail (encrypted) - CPU execution out of scope for now"
            )
        elif head[:4] == b"\x7fELF":
            print(
                paint("eboot      ", C.BOLD)
                + "homebrew ELF - unencrypted, loadable by a future version"
            )
        else:
            print(paint("eboot      ", C.BOLD) + "unknown header " + head[:4].hex())
    except IsoError:
        print(hint("no EBOOT.BIN found"))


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


def main():
    _enable_windows_vt()
    p = argparse.ArgumentParser(
        prog="pspzero", description="from-scratch PSP emulator lab (see README)"
    )
    sub = p.add_subparsers(dest="cmd", required=True)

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


