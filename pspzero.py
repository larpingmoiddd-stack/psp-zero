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
            raise CpuError("unknown SPECIAL2 fn=%d at 0x%08X" % (fn, pc))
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
    if op == 28 and fn == 2:
        return "mul {}, {}, {}".format(N[rd], N[rs], N[rt])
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


DEMO_NAMES = ("starfield", "pong")


def build_demo(name):
    if name == "starfield":
        return _demo_starfield()
    if name == "pong":
        return _demo_pong()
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


def vram_to_ppm(mem, w=DEMO_WIDTH, h=DEMO_HEIGHT):
    """VRAM -> PPM bytes: what the tkinter window blits to screen each frame."""
    rows = vram_to_rows(mem, w, h)
    out = bytearray("P6\n{} {}\n255\n".format(w, h).encode("ascii"))
    for row in rows:
        for r, g, b in row:
            out.append(r)
            out.append(g)
            out.append(b)
    return bytes(out)


def run_frames(cpu, frames, input_bits=0, max_steps=50_000_000):
    """Step the CPU through N display frames. Demo ROMs end a frame with
    syscall 60 (vsync), exactly like real PSP homebrew waits for the display."""
    for _ in range(frames):
        if not cpu.running:
            return
        cpu.frame_done = False
        if input_bits:
            cpu.m.w32(INPUT_ADDR, input_bits)
        guard = 0
        while not cpu.frame_done and cpu.running:
            cpu.step()
            guard += 1
            if guard > max_steps:
                raise CpuError(
                    "frame did not finish within {} steps - runaway code?".format(max_steps)
                )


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
    s.add_argument("name", help="demo name (starfield, pong) or file path")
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


