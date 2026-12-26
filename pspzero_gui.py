#!/usr/bin/env python3
"""
psp-zero GUI shell - the emulator window.

A real window with a real display: the MIPS CPU core executes machine code,
the code writes RGB565 pixels into VRAM at 0x04000000 (the PSP's real VRAM
base), and this window blits that VRAM to your screen, vsync-paced at the
demo's refresh rate. Keyboard maps to PSP-style inputs. Press O to open one
of your own PSP game images (.iso / .cso) - the shell parses it and renders
the game's icon and metadata on the emulator display.

Speed story (no dependencies, still pure tkinter):
  - the CPU runs on a block cache (see pspzero.MIPS.run_frame): straight-line
    runs compile to Python closures on first execution, backward branches
    become internal loops - a dynarec in miniature. Display-clear loops
    (sw/addiu/addiu/bne) compile to ONE C-speed slice fill instead of N
    Python iterations
  - the blit converts RGB565 VRAM -> a P6 PPM entirely with C-speed bytes ops
    (pspzero.vram_to_ppm) and re-feeds one persistent tk.PhotoImage via
    configure(data=...), so Tk never re-allocates and never zlib-inflates
  - frames are paced against an absolute clock: when a frame lands late the
    next one runs immediately and the clock catches up over the following
    frames, so a slow stretch degrades to work-bound speed instead of
    stacking a full frame wait on top of the overrun
  - on Windows the process raises the OS timer resolution to 1 ms
    (timeBeginPeriod) - without it Tcl's after() rides the ~15.6 ms clock
    quantum and every paced sleep overshoots (the classic tkinter emulator
    frame-rate killer)

tkinter ships with Python itself - zero pip installs.
"""

import base64
import os
import sys
import time

import tkinter as tk
from tkinter import filedialog

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pspzero as pz  # noqa: E402

# demo display is 120x68; the window scales it up like a chunky retro screen
ZOOM = 4

KEYBITS = {
    "Left": 1,
    "Right": 2,
    "Up": 4,
    "Down": 8,
    "a": 1,
    "d": 2,
    "w": 4,
    "s": 8,
    "z": 16,   # cross
    "x": 32,   # circle
    "q": 64,   # square
    "e": 128,  # triangle
}


def _raise_timer_resolution():
    """Windows only: ask the OS for a 1 ms scheduling quantum. Tcl timers
    (root.after) are serviced from the Windows message clock, which ticks at
    ~15.6 ms unless somebody calls timeBeginPeriod - without this every
    paced frame overshoots by up to a full clock tick and a 60 fps loop
    limps along at 20-30 fps. Restored on exit via atexit."""
    if os.name != "nt":
        return
    try:
        import atexit
        import ctypes

        ctypes.windll.winmm.timeBeginPeriod(1)
        atexit.register(ctypes.windll.winmm.timeEndPeriod, 1)
    except Exception:
        pass  # no winmm (or stripped down environment) - pacing still works


class Shell:
    def __init__(self, root):
        self.root = root
        root.title("psp-zero - from-scratch PSP lab")
        root.configure(bg="#08080e")
        self.canvas = tk.Canvas(
            root,
            width=pz.DEMO_WIDTH * ZOOM,
            height=pz.DEMO_HEIGHT * ZOOM,
            bg="#000000",
            highlightthickness=0,
        )
        self.canvas.pack(padx=8, pady=(8, 2))
        self.img_id = self.canvas.create_image(0, 0, anchor="nw")
        self.status = tk.Label(
            root,
            text="",
            fg="#7a7a94",
            bg="#08080e",
            font=("Consolas", 9),
        )
        self.status.pack(pady=(0, 2))
        self.help = tk.Label(
            root,
            text="1 starfield   2 pong   O open ISO   Esc quit      (in pong: arrows / WASD move your paddle)",
            fg="#4a4a62",
            bg="#08080e",
            font=("Consolas", 9),
        )
        self.help.pack(pady=(0, 8))

        self.keys = set()
        self.photo = None
        self.info = None
        self.cpu = None
        self.mem = None
        self.frames = 0
        self.iso_info = None  # set when an ISO is opened
        self._ppm_mode = self._probe_photo_format()
        self._next_tick = None
        self._fps_t0 = time.monotonic()
        self._fps_frames = 0
        self._steps0 = 0

        for key in KEYBITS:
            root.bind("<KeyPress-{}>".format(key), self._key_down)
            root.bind("<KeyRelease-{}>".format(key), self._key_up)
        root.bind("<KeyPress-1>", lambda e: self.load_demo("starfield"))
        root.bind("<KeyPress-2>", lambda e: self.load_demo("pong"))
        root.bind("<KeyPress-o>", lambda e: self.open_iso())
        root.bind("<KeyPress-O>", lambda e: self.open_iso())
        root.bind("<Escape>", lambda e: root.destroy())

        self.load_demo("starfield")

    # ------------------------------------------------------------ input ----
    def _key_down(self, event):
        self.keys.add(event.keysym)

    def _key_up(self, event):
        self.keys.discard(event.keysym)

    def _input_bits(self):
        bits = 0
        for k in self.keys:
            bits |= KEYBITS.get(k, 0)
        return bits

    # ------------------------------------------------------------- load ----
    def load_demo(self, name):
        try:
            info, code = pz.build_demo(name)
        except Exception as e:  # pragma: no cover
            self._status("error: {}".format(e), error=True)
            return
        self.mem = pz.Memory()
        self.mem.ram[pz.LOAD_BASE : pz.LOAD_BASE + len(code)] = code
        self.cpu = pz.MIPS(self.mem)
        self.cpu.start(pz.LOAD_BASE + info["entry"])
        self.info = info
        self.iso_info = None
        self._fps_t0 = time.monotonic()
        self._fps_frames = 0
        self._steps0 = 0
        self.frames = 0
        self._next_tick = None
        self._status("running: {}  (hand-assembled MIPS, {}x{} @ {} fps)".format(
            name, info["width"], info["height"], info["fps"]
        ))
        self._pump()

    # -------------------------------------------------------------- iso ----
    def open_iso(self):
        path = filedialog.askopenfilename(
            title="Open a PSP game image",
            filetypes=[("PSP game images", "*.iso *.cso *.ISO *.CSO"), ("All files", "*.*")],
        )
        if not path:
            return
        self._load_iso(path)

    def _load_iso(self, path):
        try:
            iso = pz.IsoReader(path)
            rec = iso.find("PSP_GAME/PARAM.SFO")
            sfo = pz.parse_sfo(iso.read_extent(rec["lba"], rec["size"]))
            title = str(sfo.get("TITLE", "?"))
            tid = str(sfo.get("DISC_ID") or sfo.get("TITLE_ID") or "?")
            icon_rows = None
            try:
                rec2 = iso.find("PSP_GAME/ICON0.PNG")
                icon_rows = pz.decode_png(iso.read_extent(rec2["lba"], rec2["size"]))
            except pz.IsoError:
                pass
        except Exception as e:
            self._status("could not read image: {}".format(e), error=True)
            return
        # draw the icon onto the emulator's own display, centered
        w, h = pz.DEMO_WIDTH, pz.DEMO_HEIGHT
        self.mem = pz.Memory()
        self.cpu = None
        self.info = None
        va = 0
        v = self.mem.vram
        for y in range(h):
            for x in range(w):
                v[va] = 8
                v[va + 1] = 0  # near-black background, RGB565
                va += 2
        if icon_rows:
            ih = len(icon_rows)
            iw = len(icon_rows[0])
            scale = min((w - 4) / float(iw), (h - 4) / float(ih))
            dw = max(1, int(iw * scale))
            dh = max(1, int(ih * scale))
            ox = (w - dw) // 2
            oy = (h - dh) // 2
            for dy in range(dh):
                sy = min(ih - 1, int(dy / scale))
                row = icon_rows[sy]
                va = ((oy + dy) * w + ox) * 2
                for dx in range(dw):
                    sx = min(iw - 1, int(dx / scale))
                    r, g, b = row[sx]
                    px = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
                    v[va] = px & 0xFF
                    v[va + 1] = px >> 8
                    va += 2
        self.iso_info = (title, tid, os.path.basename(path))
        self._status(
            "{}  [{}]  -  image parsed: ISO9660/CSO + PARAM.SFO + PNG icon, all from scratch".format(
                title, tid
            )
        )
        self._next_tick = None
        self._blit()
        self._schedule()

    # ------------------------------------------------------------- loop ----
    def _probe_photo_format(self):
        """Tk versions differ on what -data accepts: Tk 9 takes raw bytes,
        Tk 8.6 takes base64 strings. Probe once with a 1x1 PPM and remember
        what works; 'png' = fall back to the old encode path."""
        probe = b"P6\n1 1\n255\n\x00\x00\x00"
        try:
            tk.PhotoImage(data=probe)
            return "raw"
        except tk.TclError:
            pass
        try:
            tk.PhotoImage(data=base64.b64encode(probe))
            return "b64"
        except tk.TclError:
            pass
        return "png"

    def _blit(self):
        if self.mem is None:
            return
        info = self.info or {"width": pz.DEMO_WIDTH, "height": pz.DEMO_HEIGHT}
        w, h = info["width"], info["height"]
        mode = self._ppm_mode
        if mode == "png":
            # last-resort path for Tk builds that reject PPM data entirely:
            # VRAM -> PPM (C-speed) -> flat-RGB PNG -> zoom like the old shell
            ppm = pz.vram_to_ppm(self.mem, w, h, 1)
            body = ppm[ppm.index(b"255\n") + 4 :]
            png = pz.encode_png_flat(w, h, body, level=1)
            img = tk.PhotoImage(data=base64.b64encode(png))
            if ZOOM != 1:
                img = img.zoom(ZOOM, ZOOM)
            self.photo = img
            self.canvas.itemconfig(self.img_id, image=img)
            return
        ppm = pz.vram_to_ppm(self.mem, w, h, ZOOM)
        data = ppm if mode == "raw" else base64.b64encode(ppm)
        if self.photo is None:
            self.photo = tk.PhotoImage(data=data)
        else:
            self.photo.configure(data=data)  # reuse the image, no re-alloc
        self.canvas.itemconfig(self.img_id, image=self.photo)

    def _pump(self):
        """Run exactly one display frame's worth of machine code, then draw."""
        now = time.monotonic()
        if self.cpu is not None and self.info is not None:
            bits = self._input_bits()
            if self.info["input_addr"]:
                self.mem.w32(self.info["input_addr"], bits)
            try:
                self.cpu.run_frame(30_000_000)
            except (pz.CpuError, pz.MemError) as e:
                self._status("cpu halted: {}".format(e), error=True)
                self.cpu = None
                self._blit()
                return
            self.frames += 1
            self._fps_frames += 1
            if now - self._fps_t0 >= 0.5:
                fps = self._fps_frames / (now - self._fps_t0)
                inst = (self.cpu.steps - self._steps0) / max(1, self._fps_frames)
                self._status(
                    "running: {}   {:5.1f} fps   {:.1f}k inst/frame   {} blocks".format(
                        self.info["name"], fps, inst / 1000.0, self.cpu.block_count
                    )
                )
                self._fps_t0 = now
                self._fps_frames = 0
                self._steps0 = self.cpu.steps
        self._blit()
        self._schedule()

    def _schedule(self):
        """Pace against an absolute clock. If a frame lands late, do NOT stack
        a full frame wait on top of the overrun: the next frame runs right
        away (delay 0) and the absolute clock catches up over the following
        frames. A slow machine therefore degrades to work-bound speed (e.g.
        50 fps) instead of work+wait speed (25 fps). A long stall (window
        drag, machine sleep) restarts the pacing instead of bursting."""
        fps = (self.info or {}).get("fps", 60) if self.info else 30
        dt = 1.0 / fps
        now = time.monotonic()
        if self._next_tick is None or now - self._next_tick > 0.25:
            self._next_tick = now + dt
            delay_ms = int(dt * 1000)
        else:
            self._next_tick += dt
            if self._next_tick <= now:
                delay_ms = 1  # behind schedule: next frame runs essentially immediately
            else:
                delay_ms = int((self._next_tick - now) * 1000)
        self.root.after(delay_ms, self._pump)

    def _status(self, text, error=False):
        self.status.config(text=text, fg="#d05060" if error else "#7a7a94")


def main():
    _raise_timer_resolution()
    root = tk.Tk()
    Shell(root)
    root.mainloop()


if __name__ == "__main__":
    main()
