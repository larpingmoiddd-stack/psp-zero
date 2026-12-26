#!/usr/bin/env python3
"""
psp-zero GUI shell - the emulator window.

A real window with a real display: the MIPS CPU core executes machine code,
the code writes RGB565 pixels into VRAM at 0x04000000 (the PSP's real VRAM
base), and this window blits that VRAM to your screen, vsync-paced at the
demo's refresh rate. Keyboard maps to PSP-style inputs. Press O to open one
of your own PSP game images (.iso / .cso) or an EBOOT.PBP - images parse and
boot: the disc's EBOOT.BIN is kirk-decrypted (ported from the open-source
libkirk / pspdecrypt implementations) and its ELF runs with HLE SDK services,
while homebrew PBPs load the same way they always did.

Speed story (no dependencies, still pure tkinter):
  - the CPU runs on a block cache (see pspzero.MIPS.run_frame): straight-line
    runs compile to Python closures on first execution, backward branches
    become internal loops - a dynarec in miniature. Display-clear loops
    (sw/addiu/addiu/bne) compile to ONE C-speed slice fill instead of N
    Python iterations
  - the blit converts RGB565 VRAM -> a P6 PPM entirely with C-speed bytes ops
    (pspzero.vram_to_ppm) and re-feeds one persistent tk.PhotoImage via
    configure(data=...), so Tk never re-allocates and never zlib-inflates
  - fullscreen blits stay cheap: the shell feeds a 1x photo (a ~24 KB PPM)
    and lets Tk scale it in C - via photo copy -zoom on Tk >= 8.7 (one call,
    persistent display photo) or photo.zoom() on Tk 8.6 - so the multi-
    megabyte fullscreen PPM is never built or re-parsed per frame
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
DEFAULT_ZOOM = 4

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
        root.title("psp-zero")
        root.configure(bg="#08080e")
        self.zoom = DEFAULT_ZOOM
        self.paused = False
        self.current = "starfield"
        self._full = False
        self.canvas = tk.Canvas(
            root,
            width=pz.DEMO_WIDTH * self.zoom,
            height=pz.DEMO_HEIGHT * self.zoom,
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
            text="1 starfield   2 pong   3 plasma   O open ISO   Space pause   P screenshot   +/- zoom   F fullscreen   R restart   Esc quit",
            fg="#4a4a62",
            bg="#08080e",
            font=("Consolas", 9),
        )
        self.help.pack(pady=(0, 8))

        self.keys = set()
        self.photo = None      # display-sized photo (persistent)
        self.small = None      # 1x photo for the copy-zoom blit path
        self._small_size = None
        self._photo_size = None
        self.info = None
        self.cpu = None
        self.mem = None
        self.hle = None          # EBOOT import layer (None in demo mode)
        self._eboot_path = None
        self.frames = 0
        self.iso_info = None  # set when an ISO is opened
        self._ppm_mode = self._probe_photo_format()
        self._copy_zoom = self._probe_copy_zoom()
        self._zoom_saved = self.zoom
        self._fit_k = self.zoom  # largest zoom that fits the screen
        self._next_tick = None
        self._fps_t0 = time.monotonic()
        self._fps_frames = 0
        self._steps0 = 0

        for key in KEYBITS:
            root.bind("<KeyPress-{}>".format(key), self._key_down)
            root.bind("<KeyRelease-{}>".format(key), self._key_up)
        root.bind("<KeyPress-1>", lambda e: self.load_demo("starfield"))
        root.bind("<KeyPress-2>", lambda e: self.load_demo("pong"))
        root.bind("<KeyPress-3>", lambda e: self.load_demo("plasma"))
        root.bind("<KeyPress-o>", lambda e: self.open_iso())
        root.bind("<KeyPress-O>", lambda e: self.open_iso())
        root.bind("<KeyPress-space>", lambda e: self._toggle_pause())
        root.bind("<KeyPress-p>", lambda e: self._screenshot())
        root.bind("<KeyPress-P>", lambda e: self._screenshot())
        root.bind("<KeyPress-plus>", lambda e: self._set_zoom(self.zoom + 1))
        root.bind("<KeyPress-equal>", lambda e: self._set_zoom(self.zoom + 1))
        root.bind("<KeyPress-minus>", lambda e: self._set_zoom(self.zoom - 1))
        root.bind("<KeyPress-f>", lambda e: self._toggle_fullscreen())
        root.bind("<KeyPress-F>", lambda e: self._toggle_fullscreen())
        root.bind("<KeyPress-r>", lambda e: self._restart())
        root.bind("<KeyPress-R>", lambda e: self._restart())
        root.bind("<Escape>", lambda e: self._esc())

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

    def _psp_buttons(self):
        """Shell keys -> sceCtrlButtons mask for EBOOT mode."""
        b = 0
        for k in self.keys:
            b |= pz.PSP_BTN.get(KEYBITS.get(k, 0), 0)
        if "Return" in self.keys or "KP_Enter" in self.keys:
            b |= pz.PSP_BTN_START
        if "Shift_L" in self.keys or "Shift_R" in self.keys:
            b |= pz.PSP_BTN_SELECT
        if "l" in self.keys:
            b |= pz.PSP_BTN_L
        if "r" in self.keys:
            b |= pz.PSP_BTN_R
        return b

    # ------------------------------------------------------------- load ----
    def _cancel_pumps(self):
        """Cancel every scheduled frame pump. Switching programs while old
        pumps are pending makes two pumps drive one CPU - the second pump's
        run_frame restarts mid-frame and can spin inside a compiled block."""
        for aid in self.root.tk.call('after', 'info'):
            self.root.after_cancel(aid)
        self._next_tick = None

    def load_demo(self, name):
        try:
            info, code = pz.build_demo(name)
        except Exception as e:  # pragma: no cover
            self._status("error: {}".format(e), error=True)
            return
        self._cancel_pumps()
        self.mem = pz.Memory()
        self.mem.ram[pz.LOAD_BASE : pz.LOAD_BASE + len(code)] = code
        self.cpu = pz.MIPS(self.mem)
        self.cpu.start(pz.LOAD_BASE + info["entry"])
        self.info = info
        self.current = name
        self.paused = False
        self.iso_info = None
        self.hle = None
        self._eboot_path = None
        if self.zoom != 1:
            self.zoom = 4
            self.canvas.config(width=pz.DEMO_WIDTH * 4, height=pz.DEMO_HEIGHT * 4)
            self.photo = None
        self._fps_t0 = time.monotonic()
        self._fps_frames = 0
        self._steps0 = 0
        self.frames = 0
        self._next_tick = None
        self.root.title("psp-zero - {}".format(name))
        self._status("running: {}  (hand-assembled MIPS, {}x{} @ {} fps)".format(
            name, info["width"], info["height"], info["fps"]
        ))
        self._pump()

    # -------------------------------------------------------------- iso ----
    def open_iso(self):
        path = filedialog.askopenfilename(
            title="Open a PSP game image or EBOOT",
            filetypes=[("PSP game images / EBOOTs", "*.iso *.cso *.pbp *.ISO *.CSO *.PBP"),
                       ("All files", "*.*")],
        )
        if not path:
            return
        if path.lower().endswith(".pbp"):
            self._load_eboot(path)
        else:
            self._load_iso(path)

    def _load_eboot(self, path):
        """Open an EBOOT.PBP: PBP container -> ELF (kirk-decrypted when the
        payload is a ~PSP module) -> load + relocations + import binding,
        then run it with HLE SDK services."""
        try:
            with open(path, "rb") as f:
                pbp = pz.parse_pbp(f.read())
        except Exception as e:
            self._status("could not load EBOOT: {}".format(e), error=True)
            return
        title = None
        if pbp.get("sfo"):
            try:
                title = str(pz.parse_sfo(pbp["sfo"]).get("TITLE"))
            except Exception:
                pass
        if not self._start_eboot(pbp["elf"], title, path,
                                 pbp.get("eboot_info"),
                                 root_dir=os.path.dirname(os.path.abspath(path))):
            return

    def _start_eboot(self, elf, title, path, dinfo=None, root_dir=None):
        """Shared boot path for PBP and ISO modules: load the ELF, wire the
        CPU + HLE and start the frame pump. Returns True on success."""
        self._cancel_pumps()
        try:
            self.mem = pz.Memory()
            einfo = pz.load_psp_elf(self.mem, elf, root_dir=root_dir)
            self.cpu = pz.MIPS(self.mem)
            self.hle = einfo["hle"]
            self.hle.cpu = self.cpu
            self.cpu.hle = self.hle
            self.cpu.start(einfo["entry"])
            self.cpu.r[29] = pz.PSP_STACK_TOP - 64
        except Exception as e:
            self._status("could not load module: {}".format(e), error=True)
            # pumps were cancelled - fall back to a known-good demo loop
            self.load_demo(self.current if self.current in pz.DEMO_NAMES
                           else "starfield")
            return False
        module = einfo["module"]
        if not title:
            title = module
        self._eboot_path = path
        self.info = {"width": pz.PSP_FW_WIDTH, "height": pz.PSP_FW_HEIGHT,
                     "fps": 60, "name": title, "input_addr": 0}
        self.current = title
        self.paused = False
        self.iso_info = (title, module, os.path.basename(path))
        self._fps_t0 = time.monotonic()
        self._fps_frames = 0
        self._steps0 = 0
        self.frames = 0
        self._next_tick = None
        if self.zoom != 1:
            self.zoom = 1
            self.canvas.config(width=pz.PSP_FW_WIDTH, height=pz.PSP_FW_HEIGHT)
            self.photo = None
        note = ""
        if self.hle.uses_ge:
            note = "  (uses 3D GE - screen may stay blank)"
        kind = (dinfo or {}).get("decrypted") or ""
        if kind.startswith("_decrypt"):
            note = "  kirk-decrypted (tag 0x%08X)," % (dinfo["tag"]) + note
        elif kind and kind != "plain elf":
            note = "  {},".format(kind) + note
        self.root.title("psp-zero - {}".format(title))
        self._status(
            "EBOOT: {}  -  {} imports bound, PRX loaded + relocated{}".format(
                title, len(self.hle.stubs), note
            )
        )
        self._pump()
        return True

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
        # try to boot the disc's EBOOT.BIN (kirk-decrypted for retail images)
        boot_err = ""
        try:
            elf, dinfo = pz.iso_load_eboot(iso)
        except pz.IsoError as e:
            elf, dinfo, boot_err = None, None, str(e)
        if elf is not None and self._start_eboot(elf, title, path, dinfo):
            return
        # draw the icon onto the emulator's own display, centered
        self._cancel_pumps()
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
        self.root.title("psp-zero - {}".format(title))
        extra = ""
        if boot_err:
            extra = "  EBOOT: {}".format(boot_err)
        self._status(
            "{}  [{}]  -  image parsed: ISO9660/CSO + PARAM.SFO + PNG icon, all from scratch{}".format(
                title, tid, extra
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

    def _probe_copy_zoom(self):
        """Tk 8.7+ / 9 can scale while copying photos (-zoom): one C call
        blits the 1x photo into the display photo, so a fullscreen frame
        costs a tiny 1x PPM re-feed instead of a multi-megabyte zoomed one.
        Tk 8.6 rejects the option -> caller uses the photo.zoom() path,
        which is nearly as fast."""
        try:
            src = tk.PhotoImage(width=2, height=2)
            dst = tk.PhotoImage(width=4, height=4)
            self.root.tk.call(
                dst, "copy", src, "-zoom", 2, 2, "-compositingrule", "set"
            )
            return True
        except tk.TclError:
            return False

    def _blit(self):
        if self.mem is None:
            return
        info = self.info or {"width": pz.DEMO_WIDTH, "height": pz.DEMO_HEIGHT}
        w, h = info["width"], info["height"]
        zoom = self.zoom
        mode = self._ppm_mode
        if self.hle is not None:
            # EBOOT mode: the guest chooses its own framebuffer via
            # sceDisplaySetFrameBuf - blit THAT, not the demo VRAM window
            try:
                ppm = pz.fb_to_ppm(self.mem, self.hle.fb, w, h, 1)
            except pz.MemError as e:
                self._status("framebuffer unavailable: {}".format(e), error=True)
                return
            data = ppm if mode == "raw" else base64.b64encode(ppm)
            if self._small_size != (w, h):
                self._small_size = (w, h)
                self.small = None
            if self.small is None:
                self.small = tk.PhotoImage(data=data)
            else:
                self.small.configure(data=data)
            disp = (w * zoom, h * zoom)
            if self.photo is None or self._photo_size != disp:
                self._photo_size = disp
                self.photo = tk.PhotoImage(width=disp[0], height=disp[1])
            if self._copy_zoom:
                self.root.tk.call(
                    self.photo, "copy", self.small,
                    "-zoom", zoom, zoom, "-compositingrule", "set",
                )
            elif zoom == 1:
                self.photo = self.small
            else:
                self.photo = self.small.zoom(zoom, zoom)
            self.canvas.itemconfig(self.img_id, image=self.photo)
            return
        if mode == "png":
            # last-resort path for Tk builds that reject PPM data entirely:
            # VRAM -> PPM (C-speed) -> flat-RGB PNG -> zoom like the old shell
            ppm = pz.vram_to_ppm(self.mem, w, h, 1)
            body = ppm[ppm.index(b"255\n") + 4 :]
            png = pz.encode_png_flat(w, h, body, level=1)
            img = tk.PhotoImage(data=base64.b64encode(png))
            if zoom != 1:
                img = img.zoom(zoom, zoom)
            self.photo = img
            self.canvas.itemconfig(self.img_id, image=img)
            return
        if self._copy_zoom:
            # fast path: 1x PPM (~24 KB) into a small photo, then ONE C call
            # scales it into the persistent display photo. The zoomed PPM
            # (megabytes per frame in fullscreen) is never built or parsed.
            if self._small_size != (w, h):
                self._small_size = (w, h)
                self.small = None
            ppm = pz.vram_to_ppm(self.mem, w, h, 1)
            data = ppm if mode == "raw" else base64.b64encode(ppm)
            if self.small is None:
                self.small = tk.PhotoImage(data=data)
            else:
                self.small.configure(data=data)  # reuse, no re-alloc
            disp = (w * zoom, h * zoom)
            if self.photo is None or self._photo_size != disp:
                self._photo_size = disp
                self.photo = tk.PhotoImage(width=disp[0], height=disp[1])
            self.root.tk.call(
                self.photo, "copy", self.small,
                "-zoom", zoom, zoom, "-compositingrule", "set",
            )
            self.canvas.itemconfig(self.img_id, image=self.photo)
            return
        # Tk 8.6 path: feed the 1x photo (tiny PPM), let Tk scale it with
        # photo.zoom() - C-speed scale, one fresh image per frame. Fullscreen
        # stays ~60 fps this way; re-feeding a zoomed PPM instead would cap
        # the frame rate at ~30 (a 5 MB PPM per frame is parse-bound).
        if self._small_size != (w, h):
            self._small_size = (w, h)
            self.small = None
        ppm = pz.vram_to_ppm(self.mem, w, h, 1)
        data = ppm if mode == "raw" else base64.b64encode(ppm)
        if self.small is None:
            self.small = tk.PhotoImage(data=data)
        else:
            self.small.configure(data=data)  # reuse, no re-alloc
        if zoom == 1:
            self.photo = self.small
        else:
            self.photo = self.small.zoom(zoom, zoom)
        self.canvas.itemconfig(self.img_id, image=self.photo)

    # ------------------------------------------------------------ extra ----
    def _toggle_pause(self):
        if self.cpu is None:
            return
        self.paused = not self.paused
        if self.paused:
            self.root.title("psp-zero - {} (paused)".format(self.current))
            self._status("paused - press Space to resume")
        else:
            self._next_tick = None
            self._fps_t0 = time.monotonic()
            self._fps_frames = 0
            self._steps0 = self.cpu.steps
            self.root.title("psp-zero - {}".format(self.current))
            self._status("running: {}  ({}x{} @ {} fps)".format(
                self.current, self.info["width"], self.info["height"], self.info["fps"]
            ))

    def _screenshot(self):
        """Save the current VRAM frame as a PNG (pure-python encoder)."""
        if self.mem is None:
            return
        info = self.info or {"width": pz.DEMO_WIDTH, "height": pz.DEMO_HEIGHT}
        png = pz.encode_png(pz.vram_to_rows(self.mem, info["width"], info["height"]))
        pictures = os.path.join(os.path.expanduser("~"), "Pictures")
        target = pictures if os.path.isdir(pictures) else os.path.expanduser("~")
        path = os.path.join(target, "pspzero-{}.png".format(time.strftime("%Y%m%d-%H%M%S")))
        try:
            with open(path, "wb") as f:
                f.write(png)
        except OSError as e:
            self._status("screenshot failed: {}".format(e), error=True)
            return
        self._status("screenshot saved: " + path)

    def _set_zoom(self, z):
        # fullscreen zoom caps at the screen-fit zoom: anything bigger just
        # pushes part of the display offscreen
        hi = self._fit_k if self._full else 6
        z = max(1, min(hi, int(z)))
        if z == self.zoom:
            return
        self.zoom = z
        self.canvas.config(width=pz.DEMO_WIDTH * z, height=pz.DEMO_HEIGHT * z)
        self.photo = None  # force re-create at the new pixel size
        self._blit()

    def _fit_zoom(self):
        """Largest integer zoom that fills the screen (crisp nearest-neighbour
        pixels, no blur), then resize the canvas for it."""
        info = self.info or {"width": pz.DEMO_WIDTH, "height": pz.DEMO_HEIGHT}
        w, h = info["width"], info["height"]
        sw = max(1, self.root.winfo_screenwidth())
        sh = max(1, self.root.winfo_screenheight())
        k = max(1, min(sw // w, sh // h, 32))
        self._fit_k = k
        if k != self.zoom:
            self.zoom = k
            self.photo = None  # re-create the display photo at the new size
        self.canvas.config(width=w * k, height=h * k)
        self._blit()

    def _toggle_fullscreen(self):
        self._set_full(not self._full)

    def _set_full(self, on):
        if on == self._full:
            return
        try:
            self.root.attributes("-fullscreen", on)
            self._full = on
        except tk.TclError:
            self._full = False  # wm without fullscreen support: stay windowed
            return
        if self._full:
            self._zoom_saved = self.zoom
            # drop the chrome so the display owns the whole screen
            self.status.pack_forget()
            self.help.pack_forget()
            self.canvas.pack_forget()
            self.canvas.pack(expand=True)  # centers the display
            self._fit_zoom()
        else:
            self.canvas.pack_forget()
            self.canvas.pack(padx=8, pady=(8, 2))
            self.status.pack(pady=(0, 2))
            self.help.pack(pady=(0, 8))
            z = self._zoom_saved
            self.zoom = z
            self.canvas.config(width=pz.DEMO_WIDTH * z, height=pz.DEMO_HEIGHT * z)
            self.photo = None
            self._blit()

    def _restart(self):
        if self._eboot_path:
            self._load_eboot(self._eboot_path)
        else:
            self.load_demo(self.current)

    def _esc(self):
        if self._full:
            self._set_full(False)
        else:
            self.root.destroy()

    def _pump(self):
        """Run exactly one display frame's worth of machine code, then draw."""
        if self.paused:
            self.root.after(33, self._pump)
            return
        now = time.monotonic()
        if self.hle is not None:
            if self.hle.parked:
                self._blit()
                self.root.after(33, self._pump)
                return
            self.hle.buttons = self._psp_buttons()
            try:
                self.cpu.run_frame(60_000_000)
                self.hle.frames += 1
            except (pz.CpuError, pz.MemError) as e:
                self._status(
                    "cpu halted: {}   (imports missing: {})".format(
                        e, ", ".join(self.hle.missing[:4]) or "none"
                    ),
                    error=True,
                )
                self.cpu = None
                self._blit()
                return
            self.frames += 1
            self._fps_frames += 1
            if now - self._fps_t0 >= 0.5:
                fps = self._fps_frames / (now - self._fps_t0)
                inst = (self.cpu.steps - self._steps0) / max(1, self._fps_frames)
                self.root.title("psp-zero - {} - {:.1f} fps".format(self.info["name"], fps))
                self._status(
                    "EBOOT: {}   {:5.1f} fps   {:.1f}k inst/frame   {} blocks".format(
                        self.info["name"], fps, inst / 1000.0, self.cpu.block_count
                    )
                )
                self._fps_t0 = now
                self._fps_frames = 0
                self._steps0 = self.cpu.steps
            self._blit()
            self._schedule()
            return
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
                self.root.title("psp-zero - {} - {:.1f} fps".format(self.info["name"], fps))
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
