# psp-zero

A **from-scratch PlayStation Portable emulator lab**. $0 to use, zero pip installs, built byte-by-byte against the raw formats - no emulator libraries anywhere.

This is not PPSSPP and does not pretend to be. It is the real foundation of an emulator, the way emulators are actually built, plus a windowed shell that runs real MIPS machine code on a real display.

## What it actually does today

| piece | status |
|---|---|
| windowed emulator shell | works - CPU executes machine code, writes RGB565 to VRAM at `0x04000000` (the PSP's real VRAM base), display blits at 60 fps |
| MIPS32 CPU interpreter | works - real delay-slot semantics, ~50 instructions, `mul`, HI/LO, syscalls, traps on unknown opcodes |
| demo ROMs (hand-assembled) | `starfield` + a **playable pong** - every instruction is genuine MIPS machine code emitted by a built-in two-pass assembler |
| ISO9660 reader | works - walks the filesystem inside your `.iso` game images |
| CSO (compressed ISO) reader | works - zlib block decompression, same as the real thing |
| PARAM.SFO parser | works - pulls title, game ID, region out of retail images (this part of a PSP image is not encrypted) |
| PNG codec | works - pure-Python decode (icons) + encode (screenshots), including Paeth filtering |
| game icon on the emulator screen | works - press `O`, open one of your images, the game's ICON0 renders on the display |
| terminal tools | `inspect`, `icon`, `sfo`, `dis`, `run` with `--trace` |

## What it will NOT do (yet)

It will not run retail games. Their `EBOOT.BIN` executable is encrypted and the missing pieces are the hard ones: ELF loader + PSP OS syscall emulation (HLE), the GE (GPU) command processor, Atrac3+ audio. That is months of work, honestly stated. The `inspect` command tells you which images are encrypted.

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
pspzero-cli run demo pong --frames 300 --trace   CPU trace, instruction by instruction
```

### In the window

- `1` starfield, `2` pong
- `O` open one of your game images (`.iso` / `.cso`) - parses it and renders the game icon + title
- `Esc` quit
- in pong: arrows or WASD move your paddle (left side), the AI plays the right side

### Controls map (for demo ROMs)

| key | PSP input |
|---|---|
| arrows / WASD | D-pad |
| `z` / `x` / `q` / `e` | cross / circle / square / triangle |

## Performance honesty

The CPU core is pure Python and runs on a **block cache**: straight-line runs of machine code compile to Python closures on first execution, backward branches become internal loops, and the classic display-clear loop (`sw` / `addiu` / `addiu` / `bne`) compiles to **one C-speed slice fill** instead of thousands of Python iterations. A demo frame is ~20k instructions and costs ~0.1-0.3 ms of CPU - roughly 10-20 million instructions per second on the block cache (machine-dependent). The window paces frames against an absolute clock with catch-up (a slow stretch degrades to work-bound speed, never work-plus-a-stacked-wait), and on Windows the shell raises the OS timer resolution to 1 ms because Tcl's `after()` otherwise overshoots by up to a full ~15.6 ms clock quantum. A real retail game is still 100-1000x this workload - a C core is on the roadmap, Python is for readable learning.

## Roadmap (in order)

1. ELF loader + basic syscall HLE - run real *unencrypted homebrew* ELF files
2. File I/O HLE (`sceIo*`) so homebrew can read its own data files
3. GE display-list interpreter - homebrew 3D
4. C core for speed (same instruction set, 100x the throughput)
5. the deep end: retail EBOOT crypto - not promised, ever, casually

## Legal note

parsing metadata of game images **you already have** is what this tool does; it decrypts nothing and ships no keys. Homebrew PSP development (pspsdk) is the intended execution target as the roadmap lands. Retail games: dump your own UMDs, or support the people still selling remasters.

MIT license - do whatever, ship it, sell it, blame yourself.
