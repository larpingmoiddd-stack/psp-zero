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

This will not run retail games yet (their EBOOT.BIN is encrypted) - it is the
real foundation: filesystem, image formats, a true MIPS CPU interpreter with
delay slots, and VRAM video output. See README for the roadmap.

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
    """PSP-style address space (simplified): RAM at 0x00000000, VRAM at
    0x04000000 (the PSP's real VRAM base). Little-endian, like the PSP."""

    def __init__(self):
        self.ram = bytearray(16 * 1024 * 1024)
        self.vram = bytearray(2 * 1024 * 1024)

    def _sel(self, addr, n):
        if 0 <= addr <= len(self.ram) - n:
            return self.ram, addr
        base = 0x04000000
        if base <= addr <= base + len(self.vram) - n:
            return self.vram, addr - base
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
        self.pc = 0
        self.npc = 0
        self.running = True
        self.frame_done = False
        self.exit_code = 0
        self.output = []
        self.trace = False
        self.steps = 0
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
        word = self.m.r32(pc)
        if self.trace:
            sys.stdout.write("%08X  %08X  %s\n" % (pc, word, disasm_line(word, pc)))
        target = self._exec(word, pc)
        self.r[0] = 0
        self.steps += 1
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
                R[rd] = R[rt] >> sh
            elif fn == 3:
                R[rd] = (_s32(R[rt]) >> sh) & 0xFFFFFFFF
            elif fn == 4:
                R[rd] = (R[rt] << (R[rs] & 31)) & 0xFFFFFFFF
            elif fn == 6:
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
        if op == 1:  # REGIMM branches
            v = _s32(R[rs])
            take = (v < 0) if rt in (0, 16) else (v >= 0)
            if rt in (16, 17):
                R[31] = (pc + 8) & 0xFFFFFFFF
            if take:
                return (pc + 4 + (simm << 2)) & 0xFFFFFFFF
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
            if fn == 32:  # clz: count leading zeros
                R[rd] = 32 - R[rs].bit_length()
                return None
            if fn == 33:  # clo: count leading ones
                R[rd] = 32 - ((~R[rs]) & 0xFFFFFFFF).bit_length()
                return None
            raise CpuError("unknown SPECIAL2 fn=%d at 0x%08X" % (fn, pc))
        if op == 31:  # SPECIAL3 BSHFL (Allegrex MIPS32r2): seb/seh/wsbh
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
            raise CpuError("unknown SPECIAL3 fn=%d sa=%d at 0x%08X" % (fn, sh, pc))
        addr = (R[rs] + simm) & 0xFFFFFFFF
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
            if fn in (0, 2, 3, 4, 6, 7, 10, 11, 16, 17, 18, 19, 24, 25, 26, 27,
                      32, 33, 34, 35, 36, 37, 38, 39, 42, 43):
                return "line"
            return "bad"
        if op == 1 or op in (2, 3, 4, 5, 6, 7):
            return "branch"
        if op in (8, 9, 10, 11, 12, 13, 14, 15):
            return "line"
        if op == 28:
            return "line" if (word & 63) in (0, 1, 2, 4, 5, 32, 33) else "bad"
        if op == 31:  # SPECIAL3 BSHFL: seb/seh/wsbh
            fn = word & 63
            sa = (word >> 6) & 31
            return "line" if fn == 32 and sa in (2, 16, 24) else "bad"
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
        VRE = VRB + self._vr_len
        if op == 0:  # SPECIAL
            if fn == 0:
                if rd:
                    out.append("R[%d] = (R[%d] << %d) & 0xFFFFFFFF" % (rd, rt, sh))
            elif fn == 2:
                if rd:
                    out.append("R[%d] = R[%d] >> %d" % (rd, rt, sh))
            elif fn == 3:
                if rd:
                    out.append("R[%d] = (s32(R[%d]) >> %d) & 0xFFFFFFFF" % (rd, rt, sh))
            elif fn == 4:
                if rd:
                    out.append("R[%d] = (R[%d] << (R[%d] & 31)) & 0xFFFFFFFF" % (rd, rt, rs))
            elif fn == 6:
                if rd:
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
            if fn == 32:  # clz
                if rd:
                    out.append("R[%d] = 32 - R[%d].bit_length()" % (rd, rs))
                return
            if fn == 33:  # clo
                if rd:
                    out.append("R[%d] = 32 - ((~R[%d]) & 0xFFFFFFFF).bit_length()" % (rd, rs))
                return
            return
        if op == 31:  # SPECIAL3 BSHFL: seb / seh / wsbh (Allegrex)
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
            return
        # --- memory ops: inline RAM/VRAM fast path, helper fallback otherwise
        addr = "R[%d]" % rs if simm == 0 else "(R[%d] + %d) & 0xFFFFFFFF" % (rs, simm)
        if op == 35:  # lw
            if rt:
                out.append("_a = " + addr)
                out.append("if _a < %d and not _a & 3:" % (RL - 3))
                out.append("    R[%d] = int.from_bytes(ram[_a:_a + 4], 'little')" % rt)
                out.append("elif %d <= _a < %d and not _a & 3:" % (VRB, VRE - 3))
                out.append("    _o = _a - %d" % VRB)
                out.append("    R[%d] = int.from_bytes(vram[_o:_o + 4], 'little')" % rt)
                out.append("else:")
                out.append("    R[%d] = fbl(35, _a, %d)" % (rt, pc))
            return
        if op in (33, 37):  # lh / lhu
            if rt:
                out.append("_a = " + addr)
                out.append("if _a < %d and not _a & 1:" % (RL - 1))
                out.append("    _v = int.from_bytes(ram[_a:_a + 2], 'little')")
                out.append("elif %d <= _a < %d and not _a & 1:" % (VRB, VRE - 1))
                out.append("    _o = _a - %d" % VRB)
                out.append("    _v = int.from_bytes(vram[_o:_o + 2], 'little')")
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
                out.append("if _a < %d:" % RL)
                out.append("    _v = ram[_a]")
                out.append("elif %d <= _a < %d:" % (VRB, VRE))
                out.append("    _v = vram[_a - %d]" % VRB)
                out.append("else:")
                out.append("    _v = fbl(%d, _a, %d)" % (op, pc))
                if op == 32:
                    out.append("R[%d] = _v | 0xFFFFFF00 if _v & 0x80 else _v" % rt)
                else:
                    out.append("R[%d] = _v" % rt)
            return
        if op == 43:  # sw - value hoisted once; VRAM checked first (the
            # display surface is where demo code stores most)
            out.append("_a = " + addr)
            out.append("_v = %s" % ("_Z4" if rt == 0 else "R[%d].to_bytes(4, 'little')" % rt))
            out.append("if %d <= _a < %d and not _a & 3:" % (VRB, VRE - 3))
            out.append("    _o = _a - %d" % VRB)
            out.append("    vram[_o:_o + 4] = _v")
            out.append("elif _a < %d and not _a & 3:" % (RL - 3))
            out.append("    ram[_a:_a + 4] = _v")
            out.append("    if cell[0] <= _a < cell[1]: blocks.clear()")
            out.append("else:")
            out.append("    fbs(43, _a, R[%d], %d)" % (rt, pc))
            return
        if op == 41:  # sh
            out.append("_a = " + addr)
            out.append("_v = %s" % ("_Z2" if rt == 0 else "R[%d].to_bytes(2, 'little')" % rt))
            out.append("if %d <= _a < %d and not _a & 1:" % (VRB, VRE - 1))
            out.append("    _o = _a - %d" % VRB)
            out.append("    vram[_o:_o + 2] = _v")
            out.append("elif _a < %d and not _a & 1:" % (RL - 1))
            out.append("    ram[_a:_a + 2] = _v")
            out.append("    if cell[0] <= _a < cell[1]: blocks.clear()")
            out.append("else:")
            out.append("    fbs(41, _a, R[%d], %d)" % (rt, pc))
            return
        if op == 40:  # sb
            out.append("_a = " + addr)
            out.append("_v = %s" % ("0" if rt == 0 else "R[%d] & 0xFF" % rt))
            out.append("if %d <= _a < %d:" % (VRB, VRE))
            out.append("    vram[_a - %d] = _v" % VRB)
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

    # fallbacks used by compiled blocks for the cold paths -------------------
    def _fb_load(self, op, addr, pc):
        m = self.m
        if op == 35:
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
            elif op == 1:  # REGIMM: bltz/bgez/bltzal/bgezal
                if rt in (16, 17):
                    link = "R[31] = %d" % ((bpc + 8) & M)
                cond = ("s32(R[%d]) < 0" if rt in (0, 16) else "s32(R[%d]) >= 0") % rs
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
            if dcls == "sys":
                lines.append("cpu._sys(%d)" % dpc)
            elif dcls == "branch":
                # branch in a delay slot: architecturally unpredictable; run
                # it through the scalar core and honor whatever it returns
                lines.append("_r = fbx2(%d, %d)" % (dword, dpc))
            else:
                self._emit_line(dword, dpc, lines)
            fused = (
                cond is not None
                and dcls == "line"
                and start_pc <= tgt < bpc
                and (tgt - start_pc) % 4 == 0
            )
            if not fused:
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
                src += "    if _a + _nn * 4 <= %d:\n" % self._ram_len
                src += "        ram[_a:_a + _nn * 4] = _f\n"
                src += "        if cell[0] < _a + _nn * 4 and cell[1] > _a: blocks.clear()\n"
                src += "    elif 0x04000000 <= _a and _a + _nn * 4 <= %d:\n" % (0x04000000 + self._vr_len)
                src += "        vram[_a - 0x04000000:_a + _nn * 4 - 0x04000000] = _f\n"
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
        """Execute machine code until the next vsync syscall (frame boundary).
        Runs on the block cache; with trace=True it uses the exact scalar
        step() per instruction instead. Returns instructions executed."""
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
        pc = self.pc
        steps = 0
        try:
            while not self.frame_done and self.running:
                if steps >= max_steps:
                    raise CpuError(
                        "frame did not finish within {} steps - runaway code?".format(max_steps)
                    )
                if pc & 3:
                    raise CpuError("PC not aligned: 0x%08X" % pc)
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


def vram_to_ppm(mem, w=DEMO_WIDTH, h=DEMO_HEIGHT, zoom=1):
    """VRAM -> PPM bytes: what the tkinter window blits to screen each frame.
    Pure bytes-object operations (translate / big-int OR / slice assignment),
    so the whole conversion - including integer zoom - runs at C speed with
    zero dependencies. Tk's photo handler decodes P6 natively."""
    n = w * h
    v = bytes(mem.vram[: n * 2])
    evens = v[0::2]
    odds = v[1::2]
    rp = odds.translate(_RTAB)
    bp = evens.translate(_BTAB)
    ga = evens.translate(_GA)
    gb = odds.translate(_GB)
    gp = (int.from_bytes(ga, "big") | int.from_bytes(gb, "big")).to_bytes(n, "big")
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


def run_frames(cpu, frames, input_bits=0, max_steps=50_000_000):
    """Step the CPU through N display frames. Demo ROMs end a frame with
    syscall 60 (vsync), exactly like real PSP homebrew waits for the display."""
    for _ in range(frames):
        if not cpu.running:
            return
        if input_bits:
            cpu.m.w32(INPUT_ADDR, input_bits)
        cpu.run_frame(max_steps)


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


