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
| kirk decryption | works - the PSP's crypto engine ported from the open-source implementations (libkirk / pspdecrypt / JPCSP): **192 retail tags** byte-verified by an automated cross-check, encrypted retail & PSN `EBOOT.BIN` payloads unpack to their ELF, from a PBP or straight out of an ISO/CSO |
| retail disc boot path | works - `disc0:/` maps into the mounted ISO/CSO (`sceIoOpen/Read/Lseek/Close/Getstat/Dopen/Dread`), unimplemented retail imports and opcodes log once and return 0 instead of aborting, and discs whose `EBOOT.BIN` needs a private per-firmware key fall back to the plain `BOOT.BIN` retail images carry |
| shell extras | pause, PNG screenshots, 1x-6x zoom, fullscreen, live FPS in the title bar |
| terminal tools | `boot`, `inspect`, `icon`, `sfo`, `dis`, `run` with `--trace` |

## Running EBOOTs (homebrew *and* encrypted)

Press `O` in the shell and open an **`EBOOT.PBP`** - homebrew (pspsdk-built) or an encrypted retail/PSN one. psp-zero loads it like the PSP kernel does: PBP container, PRX ELF segments at the real user base `0x08804000`, PSP relocations (`R_MIPS_32/26/HI16/LO16`), then `.lib.stub` import binding - every stub call becomes a Python-side implementation of the real SDK function (display, controls, threads, memory, files, power, time, stdio). Everything else - crt0, newlib printf internals, font rendering, game logic - runs as genuine machine code on the CPU core. Apps that draw straight to the framebuffer (RGB565/8888 via `sceDisplaySetFrameBuf`) render on the screen at up to 60 fps; the display, controls (arrows/WASD, `z`/`x`/`q`/`e` = cross/circle/square/triangle, Enter = start, Shift = select, `l`/`r` = shoulder) and `R` to restart all work in EBOOT mode. File I/O maps `ms0:/...` to a `memstick/` folder next to the EBOOT.

**Encrypted EBOOT.BIN** (`~PSP` modules - what retail discs and PSN downloads carry) are decrypted by the built-in **kirk engine**: a pure-Python port of the open-source kirk implementations - AES-128/CMAC + the kirk key vault from the Draan kirk-engine (as vendored in PPSSPP's `ext/libkirk`), the per-tag decrypt flows from pspdecrypt's `PrxDecrypter` (types 0/1/2/5/6 - game EBOOTs 1.xx through 6.xx, pauth, DRM-BB install patches and ECDSA-signed modules), and the loader flow from PPSSPP's module loader (gzip payloads, plain-ELF-behind-header fallbacks). Every tag/key row in the tables was cross-checked byte-for-byte against three independent open-source decrypters (pspdecrypt master incl. its PRXdecrypter per-model port, PPSSPP's vendored copy, JPCSP's KeyVault) plus uofw's decompiled firmware keys - the full retail families are covered: game EBOOT keys (`0xD916xxF0`, 2.71-6.xx), kernel/VSH keys (`0x4C94xxF0`, `0x457BxxF0`, `0x3802xxF0`, `0xCFEFxxF0`), per-model updater keys (`0x0B2BxxF0`, `0xD823xxF0`, demo/gameshare/one-seg families), and the DRM-BB install family (`0x2E5ExxF0`, `0x89742B04`, `0xE42C2303`) plus the JPCSP-only extras (`0x0DAA06F0`, `0xE92408F0`). `O` on an `.iso`/`.cso` now decrypts and boots the disc's `EBOOT.BIN` directly, and the CLI does the same headless:

```
pspzero-cli boot GAME.iso            decrypt the disc's EBOOT.BIN and run it
pspzero-cli boot EBOOT.PBP --frames 120   run an EBOOT headless, --shot for a PNG
```

**Retail boot hardening.** Booting a retail image no longer dies on the first gap: the file-I/O HLE mounts the disc, so `disc0:/PSP_GAME/...` reads stream straight out of the ISO/CSO (sector-cached, case-insensitive, directories listable via `sceIoDopen/Dread` with real `SceIoStat` layouts); core startup imports (threads, semaphores, partition memory, display mode) are implemented; any import whose NID is not implemented yet is logged **once** (deduplicated), returns 0 (`SCE_OK`) and execution continues; unimplemented CPU opcodes do the same in EBOOT mode (demo mode stays strict so tests catch bugs). And if a disc's `EBOOT.BIN` carries a tag whose key Sony never published - e.g. `0x4C94867C` (module `dax`, God of War: Chains of Olympus, decrypt mode 9 "umd game exec") - psp-zero says so honestly instead of guessing bytes - the error names the closest published key family (the uofw 6.60 memlmd firmware reversal proves the real firmware compares all 4 tag bytes, so near-miss keys provably do not apply) - and automatically falls back to `PSP_GAME/SYSDIR/BOOT.BIN`, the unencrypted copy of the same module that retail UMD images carry (the file the firmware's own disc tools read).

**Real engine cores (this session).** Three big pieces landed on top of that:

- **Thread scheduler.** `sceKernelCreateThread/StartThread` now create real threads with their own register contexts (including the full VFPU + FPU state); they run priority-scheduled with round-robin quanta and actually *block* on `sceKernelWaitSema`, `sceKernelWaitEventFlag` (AND/OR modes), `sceKernelDelayThread` (microsecond-accurate across frames), `sceDisplayWaitVblank*`, `sceKernelSleepThread` and `sceKernelWaitThreadEnd` - and wake when a sibling signals. Retail games spawn worker threads that hand off through sync objects; previously the first wait froze the whole emulator at "0.0k inst/frame".
- **VFPU.** The Allegrex vector coprocessor (COP2) is ported from PPSSPP's interpreter: the full opcode map (vadd/vsub/vmul/vdot/vscl/vhdp/vcrs/vdet/vdiv/vsbn, vcmp + bc2 branches, vmin/vmax/vsge/vslt/vscmp, vmov/vabs/vneg/vidt/vsat/vzero/vone, vrcp/vrsq/vsin/vcos/vasin/vsqrt/vexp2/vlog2 family, vrot, vtfm2/3/4, vmmul/vmscl/vmmov/vmidt/vmzero/vmone, vcrsp/vqmul, lv.s/lv.q/lvl.q/lvr.q/sv.s/sv.q/svl.q/svr.q, vpfxs/vpfxt/vpfxd prefixes with swizzle/abs/negate/constants + write masks/saturation, viim/vfim/vcst, conversions vf2in/iz/iu/id/vi2f/vuc2i/vc2i/vus2i/vs2i/vi2uc..vi2s, vf2h/vh2f, vrnds/vrndi/vrndf, vmfvc/vmtvc, mfv/mtv) with bit-exact raw-u32 register storage so integer lanes survive. Vector ops run both in the scalar core and inside compiled blocks.
- **GE (GPU) software rasterizer.** Display lists submitted via `sceGeListEnQueue` are processed with the PPSSPP command map: vertex decode in the exact hardware layout (weights -> uv -> color -> normal -> position with per-component alignment), world/view/projection matrix transform, through-mode 2D, viewport + 4.4 screen coords, scissor region, clearmode clears, sprites / triangles / strips / fans, gouraud, and textures in 5650/5551/4444/8888 plus T4/T8/T16/T32 with CLUT and the GE swizzle - writing into whatever framebuffer the list targets.

Plus the rest of the retail import surface measured from real game symbol tables (async IO, FPL pools, callbacks, dispatch-thread suspend/resume, power clocks, UMD waits, `sceKernelPrintf`...). Everything above is proven by new regression fixtures: `test_threads.py` (two workers hand off work through a semaphore chain across frames), `test_vfpu.py` (23 bit-exact COP2 programs), `test_ge.py` (a display list that clears and sprites pixels into VRAM), on top of the 41 core + 57 kirk checks.

Honest limits: retail games like GTA or Chains of Olympus now boot much further - threads run, the GPU processes lists, dozens more imports answer - but they still need the media engine (AT3+/MPEG), deeper HLE, and a much faster interpreter before gameplay; expect black screens or stalls mid-boot for now. ECDSA signature checks on type 0/1 modules are skipped (decrypt-only port); CMAC-verified modules (type 2) verify for real. KL4E/2RLZ payload compression is not implemented (gzip is).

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
pspzero-cli boot GAME.iso     decrypt + boot the game's EBOOT.BIN (headless)
pspzero-cli boot EBOOT.PBP    run a homebrew or PSN EBOOT headless
pspzero-cli inspect GAME.iso  what's inside your image: tree, title, game ID
pspzero-cli icon GAME.iso     renders the game's icon in your terminal
pspzero-cli sfo GAME.iso      full metadata dump
pspzero-cli run demo plasma --frames 120   execute the plasma demo on the core
pspzero-cli run demo pong --frames 300 --trace   CPU trace, instruction by instruction
```

### In the window

- `1` starfield, `2` pong, `3` plasma
- `O` open one of your game images (`.iso` / `.cso`) or an `EBOOT.PBP` - boots it (kirk-decrypting encrypted payloads) and renders on the emulator display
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
2. ~~File I/O HLE (`sceIo*`)~~ - **done**: `ms0:/` maps to a host `memstick/` folder, `disc0:/` maps into the mounted ISO/CSO
3. ~~kirk decryption of encrypted EBOOT.BIN~~ - **done**: ported from libkirk + pspdecrypt (see above)
4. GE display-list interpreter - homebrew 3D (the big remaining piece)
5. C core for speed (same instruction set, 100x the throughput)
6. the deep end: the rest of the retail SDK surface (modules, GE, Atrac3+) - not promised, ever, casually

## Legal note

parsing metadata and decrypting images **you already have** is what this tool does; it ships no Sony binaries. The kirk decryption section is a port of published open-source work and carries its licenses: the kirk engine + key vault come from the Draan kirk-engine (GPLv3, via PPSSPP's `ext/libkirk`), the per-tag decrypt tables/flows from pspdecrypt (GPLv2+, John-K fork). That section of the code is therefore GPLv3-or-later; the rest of psp-zero stays MIT. Homebrew PSP development (pspsdk) is the intended execution target. Retail games: dump your own UMDs, or support the people still selling remasters.

MIT license - do whatever, ship it, sell it, blame yourself.
