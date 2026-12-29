# CubeEvil4 Desktop PBR

![Platform](https://img.shields.io/badge/Platform-Linux%20x86__64%20%7C%20Windows%20x64-2EA44F)
![Renderer](https://img.shields.io/badge/API-Vulkan%20%2B%20SDL3-5586A4)
![Fork](https://img.shields.io/badge/Based%20on-CubeEvil4%20by%20Andiweli-0091BD)

> **Unofficial Fork** — Based on [**CubeEvil4 by Andiweli**](https://github.com/Andiweli/CubeEvil4-Android), built on the Resident Evil 4 GameCube decompilation by [adonis-singh](https://github.com/adonis-singh/re4). This is an independent desktop-focused graphics and asset-compression fork, **not** the official CubeEvil4 release.

**CubeEvil4 Desktop PBR** runs your own legally obtained GameCube copy of *Resident Evil 4* (`G4BP08` PAL, `G4BE08` US, or `G4BJ08` JP) natively on **Linux** and **Windows**, upgraded with real-time Vulkan PBR/HDRI lighting, Basis Universal KTX2 hardware BC7 texture packs, and deduplicated Zstd disc archives.

**No game data, disc images, or replacement texture packs are included.**

---

## What Changed in This Fork

- **Real-Time Vulkan PBR & HDRI Reflections**
  - Companion tangent-space normal (`*_nrm.c4tex`) and Occlusion/Roughness/Metallic (`*_orm.c4tex`) pipeline with live ImGui sliders and debug views (`Final Lit`, `Perturbed Normals`, `PBR Active`, `Raw _nrm`, `Raw _orm`).
  - `1024×512` 9-mip linear `RGBA16F` environment map prefiltered on the 3D sphere via multi-threaded GGX Filtered Importance Sampling, paired with Karis Split-Sum IBL and Valve/Filament Specular Anti-Aliasing. Supports custom Radiance `.hdr` skyboxes (`data/textures/env.hdr` or `RE4_ENV_HDR`).
  - Screen-space **GTAO** (Ground-Truth Ambient Occlusion) with live controls and split-screen comparison mode.
- **Basis Universal KTX2 & Hardware BC7 Textures (`.c4tex` v2/v3)**
  - Native `.c4tex` v2 (Zstd) and v3 (Basis Universal KTX2 ETC1S / UASTC) support with `-O3` on-the-fly transcoding directly to **hardware BC7** on desktop Vulkan GPUs (4× less VRAM than RGBA8 fallback).
  - Automatic lost-alpha protection in `GxCore::UploadHd()` so opaque HD replacements never turn transparent GameCube overlays or particle effects into solid black quads.
- **Deduplicated Zstd Disc Archive (`.c4pak`)**
  - Cross-platform (Linux & Windows) random-access `.c4pak` reader in `port/whole/runtime/dvd.cpp` with 128 KB chunk deduplication and a 2 MB LRU RAM cache—shrinking Disc 1 + Disc 2 from ~2.7 GB into a single ~1.3 GB file (`data/re4_discs.c4pak`).
- **Desktop Standalone Packaging & CI**
  - Automated GitHub Actions builds (`.github/workflows/release.yml`) producing self-contained **Linux x86_64** (`.tar.gz`) and **Windows x64** (`.zip`, cross-compiled via `llvm-mingw`) standalone releases.
- **Companion Asset Tools (`tools/`)**
  - `tools/pack_discs_c4pak.py` — Packs and byte-verifies your imported Disc 1 + Disc 2 folders into `data/re4_discs.c4pak`.
  - `tools/pack_basis_c4tex.py` — Converts Dolphin HD texture packs into Basis Universal KTX2 `.c4tex` v3 archives.
  - `tools/pbr_texgen.py` & `tools/fix_pbr_coverage.py` — Generates 100% key-matched `_nrm` and `_orm` PBR packs directly from a diffuse `.c4tex` pack.

---

## Quick Start

### Requirements

- **OS:** 64-bit Linux or Windows 10/11 (x64)
- **GPU:** Vulkan-capable GPU with BC7 texture compression support
- **Game Data:** Your own Disc 1 & Disc 2 images (`ISO`, `GCM`, or `RVZ`) of the same retail release (`G4BE08`, `G4BP08`, or `G4BJ08`)

### Running a Standalone Release

1. Download **`CubeEvil4-linux-x86_64.tar.gz`** or **`CubeEvil4-windows-x64.zip`** from [**Releases**](https://github.com/Jayhost/CubeEvil4/releases) and extract it.
2. Launch **`./CubeEvil4`** (Linux) or **`CubeEvil4.exe`** (Windows).
3. Import your Disc 1 & Disc 2 images in the setup screen *(or place a pre-packed `re4_discs.c4pak` into `data/re4_discs.c4pak`)*.
4. Press **`F1`** or **`SELECT`** in-game to open the options menu.

### Optional HD + PBR Packs

Place your own converted texture packs in `data/textures/`:

```text
data/
├── re4_discs.c4pak              # Optional single-file Zstd archive (replaces disc1/ + disc2/)
└── textures/
    ├── re4_hd.c4tex             # HD diffuse pack (v1/v2/v3 KTX2)
    ├── re4_hd_nrm.c4tex         # Companion tangent-space normal pack
    ├── re4_hd_orm.c4tex         # Companion Occlusion/Roughness/Metallic pack
    └── env.hdr                  # Optional Radiance .hdr reflection map
```

### Useful Environment Toggles

| Variable | Effect |
| :--- | :--- |
| `RE4_BSDF=0` | Disable the PBR/BSDF shader pass |
| `RE4_GTAO=0` | Disable screen-space GTAO |
| `RE4_PBR_NRM=none` / `RE4_PBR_ORM=none` | Disable companion normal or ORM maps |
| `RE4_ENV_HDR=/path/to/sky.hdr` | Override the reflection HDRI |
| `RE4_NO_DISC_PAK=1` | Ignore `re4_discs.c4pak` and read loose `disc1/` + `disc2/` folders |

---

## Building from Source

See [`.github/workflows/release.yml`](.github/workflows/release.yml) for the exact dependency versions (SDL3 `3.4.20`, Dear ImGui `v1.93.0`, glslang `13.1.1`) and Windows `llvm-mingw` cross-compilation commands.

### Linux (Clang + Ninja)

```bash
# 1. Build the game core (port/whole)
cmake -S port/whole -B port/build/whole-x86_64-O2 -G Ninja \
  -DCMAKE_BUILD_TYPE=Release -DCMAKE_C_COMPILER=clang -DCMAKE_CXX_COMPILER=clang++
ninja -C port/build/whole-x86_64-O2

# 2. Build the desktop Vulkan shell (port/desktop)
cmake -S port/desktop -B port/build/desktop-linux -G Ninja \
  -DCMAKE_BUILD_TYPE=Release -DCMAKE_C_COMPILER=clang -DCMAKE_CXX_COMPILER=clang++ \
  -DRE4_CORE_BUILD="$PWD/port/build/whole-x86_64-O2" \
  -DRE4_IMGUI="$HOME/linux-tools/imgui" \
  -DRE4_GLSLANG_DIR="$HOME/linux-tools/glslang"
ninja -C port/build/desktop-linux CubeEvil4
```

---

## Attribution, License & Legal

- **Upstream Port:** Based on **CubeEvil4 by Andiweli** ([github.com/Andiweli/CubeEvil4-Android](https://github.com/Andiweli/CubeEvil4-Android)).
- **Decompilation:** Built on the Resident Evil 4 GameCube decompilation by [adonis-singh](https://github.com/adonis-singh/re4).
- **Licenses:**
  - Port code in `port/` is licensed under **GPL-3.0-or-later** with the additional permission in [`port/LICENSE`](port/LICENSE) (see also [`LICENSE-GPL`](LICENSE-GPL)).
  - Decompilation tools, scripts, and configuration are CC0 1.0 ([`LICENSE`](LICENSE)).
  - Third-party libraries (Dear ImGui, SDL3, Basis Universal transcoder, Zstd, glslang) remain under their respective licenses.
- **No Game Data / Trademarks:** *Resident Evil 4* is © CAPCOM CO., LTD. GameCube and Nintendo SDK are property of Nintendo Co., Ltd.; CRI middleware is property of CRI Middleware Co., Ltd. This is a non-commercial, unofficial fan project not affiliated with or endorsed by Capcom, Nintendo, or CRI Middleware. No copyrighted game assets, disc images, or texture packs are distributed here—please support the original creators and consider playing Capcom's official *Resident Evil 4* (2023) remake.