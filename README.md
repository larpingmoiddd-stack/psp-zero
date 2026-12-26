# psp-zero

A **from-scratch PlayStation Portable emulator lab**. $0 to use, zero pip installs, built byte-by-byte against the raw formats - no emulator libraries anywhere.

This is not PPSSPP and does not pretend to be. It is the real foundation of an emulator, the way emulators are actually built, plus a windowed shell that runs real MIPS machine code on a real display.

## What it actually does today

| piece | status |
|---|---|
| windowed emulator shell | works - CPU executes machine code, writes RGB565 to VRAM at `0x04000000` (the PSP's real VRAM base), display blits at 60 fps |
| MIPS32 CPU interpreter | works - real delay-slot semantics, ~60 instructions, `mul`, `madd`/`msub`/`maddu`/`msubu`, `clz`/`clo`, `seb`/`seh`/`wsbh` (Allegrex SPECIAL2/SPECIAL3), HI/LO, syscalls, traps on unknown opcodes |
| demo ROMs (hand-assembled) | `starfield` + a **playable pong** + a **per-pixel plasma** - every instruction is genuine MIPS machine code emitted by a built-in two-pass assembler |
| ISO9660 reader | works - walks the filesystem inside your `.iso` game images |
| CSO (compressed ISO) reader | works - zlib block decompression, same as the real thing |
| PARAM.SFO parser | works - pulls title, game ID, region out of retail images (this part of a PSP image is not encrypted) |
| PNG codec | works - pure-Python decode (icons) + encode (screenshots), including Paeth filtering |
| game icon on the emulator screen | works - press `O`, open one of your images, the game's ICON0 renders on the display |
| EBOOT runner | works - homebrew `EBOOT.PBP`: PRX loader + relocations + ~100 SDK imports (HLE), runs real pspsdk machine code |
| shell extras | pause, PNG screenshots, 1x-6x zoom, fullscreen, live FPS in the title bar |
| terminal tools | `inspect`, `icon`, `sfo`, `dis`, `run` with `--trace` |

## Running homebrew EBOOTs

Press `O` in the shell and open a **homebrew `EBOOT.PBP`** (the kind pspsdk builds - `ms0:/PSP/GAME/<app>/EBOOT.PBP`). psp-zero loads it like the PSP kernel does: PBP container, PRX ELF segments at the real user base `0x08804000`, PSP relocations (`R_MIPS_32/26/HI16/LO16`), then `.lib.stub` import binding - every stub call becomes a Python-side implementation of the real SDK function (display, controls, threads, memory, files, power, time, stdio). Everything else - crt0, newlib printf internals, font rendering, game logic - runs as genuine machine code on the CPU core. Apps that draw straight to the framebuffer (RGB565/8888 via `sceDisplaySetFrameBuf`) render on the screen at up to 60 fps; the display, controls (arrows/WASD, `z`/`x`/`q`/`e` = cross/circle/square/triangle, Enter = start, Shift = select, `l`/`r` = shoulder) and `R` to restart all work in EBOOT mode. File I/O maps `ms0:/...` to a `memstick/` folder next to the EBOOT.

Honest limits: apps that render through the GE/GPU (`sceGe*`, `sceGu*`) load and execute but the screen stays blank - the GE display-list processor is still on the roadmap. Retail games remain out of reach: their `EBOOT.BIN` is encrypted and the GE + Atrac3+ pieces are the hard ones. The `inspect` command tells you which images are encrypted.

## Install (Windows, no git needed)

**1. Python** (skip if you have it - check with `py --version`):
```
winget install -e --id Python.Python.3.12
```
Keep "tcl/tk and IDLE" ticked in the installer - the window needs tkinter, which ships with Python.

**2. Install - one command in PowerShell:**
```powershell
irm https://raw.githubusercontent.com/larpingmoiddd-stack/psp-zero/main/install.ps1 | iex
```
Downloads to `%LOCALAPPDATA%\psp-zero`, adds itself to PATH. Then open a **NEW** terminal.

## Use

```
pspzero                       the emulator window (boots into starfield)
pspzero-cli inspect GAME.iso  what's inside your image: tree, title, game ID
pspzero-cli icon GAME.iso     renders the game's icon in your terminal
pspzero-cli sfo GAME.iso      full metadata dump
pspzero-cli run demo plasma --frames 120   execute the plasma demo on the core
pspzero-cli run demo pong --frames 300 --trace   CPU trace, instruction by instruction
```

### In the window

- `1` starfield, `2` pong, `3` plasma
- `O` open one of your game images (`.iso` / `.cso`) - parses it and renders the game icon + title
- `Space` pause / resume
- `P` save a PNG screenshot of the current frame (to your Pictures folder)
- `+` / `-` zoom the display 1x-6x (up to the screen-fit zoom while fullscreen)
- `F` fullscreen: largest integer zoom that fits your screen, display centered, status and help hidden - `F` or `Esc` leaves. Fullscreen blits feed Tk a tiny 1x image and let it scale in C, so fullscreen holds 60 fps just like windowed
- `R` restart the current demo
- `Esc` quit (first leaves fullscreen, then quits)
- live fps and instruction count in the status line, fps in the window title
- in pong: arrows or WASD move your paddle (left side), the AI plays the right side

### Controls map (for demo ROMs)

| key | PSP input |
|---|---|
| arrows / WASD | D-pad |
| `z` / `x` / `q` / `e` | cross / circle / square / triangle |

## Performance honesty

The CPU core is pure Python and runs on a **block cache**: straight-line runs of machine code compile to Python closures on first execution, backward branches become internal loops, and the classic display-clear loop (`sw` / `addiu` / `addiu` / `bne`) compiles to **one C-speed slice fill** instead of thousands of Python iterations. A demo frame is ~20k instructions and costs ~0.1-0.3 ms of CPU - roughly 10-20 million instructions per second on the block cache (machine-dependent). The plasma demo pushes it harder: ~134k instructions of real per-pixel math every frame and it still holds 60 fps in the window. The display path is all C-speed bytes work: RGB565 VRAM converts to a P6 PPM through byte translate tables + one big-int OR, re-fed into a single persistent `tk.PhotoImage` per frame (no re-alloc, no zlib inflate). The window paces frames against an absolute clock with catch-up (a slow stretch degrades to work-bound speed, never work-plus-a-stacked-wait), and on Windows the shell raises the OS timer resolution to 1 ms because Tcl's `after()` otherwise overshoots by up to a full ~15.6 ms clock quantum. A real retail game is still 100-1000x this workload - a C core is on the roadmap, Python is for readable learning.

## Roadmap (in order)

1. ~~ELF loader + basic syscall HLE~~ - **done**: real homebrew EBOOT.PBP files run (see above)
2. ~~File I/O HLE (`sceIo*`)~~ - **done**: `ms0:/` maps to a host `memstick/` folder
3. GE display-list interpreter - homebrew 3D (the big remaining piece)
4. C core for speed (same instruction set, 100x the throughput)
5. the deep end: retail EBOOT crypto - not promised, ever, casually

## Legal note

parsing metadata of game images **you already have** is what this tool does; it decrypts nothing and ships no keys. Homebrew PSP development (pspsdk) is the intended execution target as the roadmap lands. Retail games: dump your own UMDs, or support the people still selling remasters.

MIT license - do whatever, ship it, sell it, blame yourself.
