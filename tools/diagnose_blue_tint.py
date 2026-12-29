#!/usr/bin/env python3
"""
CubeEvil4 KTX2 / Hardware BC7 & Blue-Tint Diagnostic Suite.

Checks every layer between your .c4tex archives and the pixels rendered on screen:
  1. Engine source, timestamps, PutHd() tail, BeginTexture()/BeginCompressed(),
     VK_FORMAT_B8G8R8A8 usages, s10 HDRI binding, BsdfLiveConfig, and binary strings.
  2. build.ninja compile flags / ABI parity between basisu_transcoder.cpp.o and gx_core.cpp.o.
  3. re4_hd.c4tex header/DFD audit (seeking cleanly to dfd_off), supercompression check,
     intro texture a0f707f0af4aa381 lookup, and optional diff against data/files/ PNGs.
  4. Direct C++ probe linked against libre4_basis_transcoder.a:
       - Byte-exact cTFRGBA32 comparison vs `basisu -unpack`
       - Byte-exact cTFBC7_RGBA comparison vs `basisu -unpack` DDS (plus all mip tails)
       - Wide channel-bias & R/B-swap audit across 80 diffuse + 8 _nrm + 8 _orm textures
       - Side-by-side contact sheet at /tmp/re4_blue_check/compare_rgb_vs_bgr.png
  5. Automated verdict plus optional --run-game / --swap-rb unbuffered launch.

Usage:
  python3 tools/diagnose_blue_tint.py
  python3 tools/diagnose_blue_tint.py --run-game
  python3 tools/diagnose_blue_tint.py --swap-rb
"""

import argparse
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time

try:
    import numpy as np
    from PIL import Image, ImageDraw
except ImportError as exc:
    sys.exit(f"Missing Python dependency ({exc}). Install with: pip install numpy pillow")

# ---------------------------------------------------------------------------
# Repository paths & binary layout constants
# ---------------------------------------------------------------------------
C4TEX_MAGIC = b"C4TEXPAK"
C4TEX_HEADER_FMT = "<8sIIIIQQQIIIII60s"  # 128 bytes
C4TEX_ENTRY_FMT = "<QQHHBBBBHHIQII"      # 48 bytes
KTX2_MAGIC = bytes([0xAB, 0x4B, 0x54, 0x58, 0x20, 0x32, 0x30, 0xBB, 0x0D, 0x0A, 0x1A, 0x0A])

BUILD_DIR = Path("port/build/desktop-linux")
TEX_DIR = BUILD_DIR / "data" / "textures"
DIFF_PACK = TEX_DIR / "re4_hd.c4tex"
DIFF_SRC = BUILD_DIR / "data" / "files"

GX_CORE_CPP = Path("port/android-decomp/app/src/main/cpp/gx_core.cpp")
GX_CORE_H = Path("port/android-decomp/app/src/main/cpp/gx_core.h")
GX_VK_CPP = Path("port/android-decomp/app/src/main/cpp/gx_vk.cpp")
BASIS_DIR = Path("port/third_party/basis_universal")
BASISU_BIN = Path("port/build/basis_universal/basisu")

TARGET_INTRO_HASH = 0xA0F707F0AF4AA381
FLAG_MIP_NAME = 1 << 0
FLAG_TLUT = 1 << 1
FLAG_TLUT_ANY = 1 << 2

# ---------------------------------------------------------------------------
# Embedded C++ transcoder probe linked against libre4_basis_transcoder.a
# ---------------------------------------------------------------------------
PROBE_CPP = r"""
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <string>
#include <vector>

#include "basisu_transcoder.h"

static bool LoadFile(const char *path, std::vector<std::uint8_t> &out) {
  std::ifstream in(path, std::ios::binary | std::ios::ate);
  if (!in) return false;
  const std::streamsize sz = in.tellg();
  if (sz <= 0) return false;
  out.resize(static_cast<std::size_t>(sz));
  in.seekg(0, std::ios::beg);
  return static_cast<bool>(in.read(reinterpret_cast<char *>(out.data()), sz));
}

static bool SaveFile(const char *path, const void *data, std::size_t sz) {
  std::ofstream out(path, std::ios::binary);
  if (!out) return false;
  return static_cast<bool>(out.write(reinterpret_cast<const char *>(data), static_cast<std::streamsize>(sz)));
}

int main(int argc, char **argv) {
  if (argc < 2) {
    std::fprintf(stderr, "Usage: probe [--stats-only] <file1.ktx2> [file2.ktx2 ...]\n");
    return 1;
  }
  bool saveFiles = true;
  int startIdx = 1;
  if (std::string(argv[1]) == "--stats-only") {
    saveFiles = false;
    startIdx = 2;
  }
  basist::basisu_transcoder_init();

  for (int i = startIdx; i < argc; ++i) {
    const std::string ktxPath = argv[i];
    std::vector<std::uint8_t> data;
    if (!LoadFile(ktxPath.c_str(), data)) {
      std::printf("PROBE|%d|FAIL_READ|0|0|0|0|0|0|0|0|0|0|0\n", i - startIdx);
      continue;
    }

    basist::ktx2_transcoder ktx;
    if (!ktx.init(data.data(), static_cast<std::uint32_t>(data.size())) || !ktx.start_transcoding()) {
      std::printf("PROBE|%d|FAIL_INIT|0|0|0|0|0|0|0|0|0|0|0\n", i - startIdx);
      continue;
    }

    const std::uint32_t levels = ktx.get_levels();
    basist::ktx2_image_level_info li{};
    if (levels == 0 || !ktx.get_image_level_info(li, 0, 0, 0)) {
      std::printf("PROBE|%d|FAIL_INFO|0|0|0|0|0|0|0|0|0|0|0\n", i - startIdx);
      continue;
    }

    const std::uint32_t w = li.m_orig_width;
    const std::uint32_t h = li.m_orig_height;
    const std::uint32_t pixels = w * h;
    std::vector<std::uint8_t> rgba(static_cast<std::size_t>(pixels) * 4u, 0);
    const bool rgbaOk = ktx.transcode_image_level(
        0, 0, 0, rgba.data(), pixels, basist::transcoder_texture_format::cTFRGBA32);

    double mr = 0.0, mg = 0.0, mb = 0.0, ma = 0.0;
    if (rgbaOk && pixels > 0) {
      for (std::uint32_t p = 0; p < pixels; ++p) {
        mr += rgba[static_cast<std::size_t>(p) * 4u + 0];
        mg += rgba[static_cast<std::size_t>(p) * 4u + 1];
        mb += rgba[static_cast<std::size_t>(p) * 4u + 2];
        ma += rgba[static_cast<std::size_t>(p) * 4u + 3];
      }
      mr /= pixels; mg /= pixels; mb /= pixels; ma /= pixels;
      if (saveFiles)
        SaveFile((ktxPath + ".probe.rgba").c_str(), rgba.data(), rgba.size());
    }

    bool bc7Lvl0Ok = false;
    bool bc7AllMipsOk = true;
    std::size_t bc7Lvl0Bytes = 0;
    std::uint32_t failedMip = 999;
    if (saveFiles) {
      for (std::uint32_t l = 0; l < levels; ++l) {
        basist::ktx2_image_level_info ml{};
        if (!ktx.get_image_level_info(ml, l, 0, 0)) {
          bc7AllMipsOk = false;
          failedMip = l;
          break;
        }
        const std::uint32_t blocks = ml.m_total_blocks;
        std::vector<std::uint8_t> bc7(static_cast<std::size_t>(blocks) * 16u, 0);
        const bool ok = ktx.transcode_image_level(
            l, 0, 0, bc7.data(), blocks, basist::transcoder_texture_format::cTFBC7_RGBA);
        if (l == 0) {
          bc7Lvl0Ok = ok;
          bc7Lvl0Bytes = bc7.size();
          if (ok) SaveFile((ktxPath + ".probe.bc7").c_str(), bc7.data(), bc7.size());
        }
        if (!ok) {
          bc7AllMipsOk = false;
          failedMip = l;
        }
      }
    }

    std::printf("PROBE|%d|%s|%u|%u|%u|%.2f|%.2f|%.2f|%.2f|%d|%d|%zu|%u\n",
                i - startIdx, rgbaOk ? "OK" : "FAIL_RGBA", w, h, levels,
                mr, mg, mb, ma,
                bc7Lvl0Ok ? 1 : 0, bc7AllMipsOk ? 1 : 0, bc7Lvl0Bytes, failedMip);
  }
  return 0;
}
"""


# ---------------------------------------------------------------------------
# Formatting & inspection helpers
# ---------------------------------------------------------------------------
def header(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def fmt_mb(n: int) -> str:
    return f"{n / (1024 * 1024):.1f} MB"


def fmt_mtime(p: Path) -> str:
    if not p.exists():
        return "MISSING"
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(p.stat().st_mtime))
    return f"{ts} ({fmt_mb(p.stat().st_size)})"


def print_lines(path: Path, start_ln: int, end_ln: int) -> None:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    lo = max(1, start_ln)
    hi = min(len(lines), end_ln)
    for ln in range(lo, hi + 1):
        print(f"  {ln:4d}: {lines[ln - 1]}")


def dolphin_stem(ow: int, oh: int, th: int, tl: int, gf: int, fl: int) -> str:
    mip = "_m" if (fl & FLAG_MIP_NAME) else ""
    if fl & FLAG_TLUT:
        tlut = f"_{tl:016x}"
    elif fl & FLAG_TLUT_ANY:
        tlut = "_$"
    else:
        tlut = ""
    return f"tex1_{ow}x{oh}_{th:016x}{tlut}_{gf}{mip}"


def parse_ktx2_header(blob: bytes, f=None, base_off: int = 0) -> dict:
    """Parse KTX2 dimensions, supercompression, and DFD transfer function (with file seek fallback)."""
    info = {"valid": False}
    if len(blob) < 80 or blob[:12] != KTX2_MAGIC:
        return info
    vk_fmt, type_sz, w, h, d, layers, faces, lvls, supercomp = struct.unpack_from("<9I", blob, 12)
    dfd_off, dfd_len = struct.unpack_from("<2I", blob, 48)
    info.update({
        "valid": True,
        "vkFormat": vk_fmt,
        "typeSize": type_sz,
        "width": w,
        "height": h,
        "levels": lvls,
        "supercomp": supercomp,  # 0=none, 1=BasisLZ(ETC1S), 2=Zstd(UASTC)
    })
    if dfd_off + 16 <= len(blob):
        # DFD descriptor block starts 4 bytes after dfd_off (after totalSize u32)
        c_model, c_prim, xfer, dfd_flags = struct.unpack_from("<4B", blob, dfd_off + 12)
        info.update({
            "colorModel": c_model,
            "colorPrimaries": c_prim,
            "transferFunc": xfer,  # 1=linear, 2=sRGB
            "dfdFlags": dfd_flags,
        })
    elif f is not None and dfd_len >= 16:
        cur_pos = f.tell()
        f.seek(base_off + dfd_off + 12)
        dfd_bytes = f.read(4)
        f.seek(cur_pos)
        if len(dfd_bytes) == 4:
            c_model, c_prim, xfer, dfd_flags = struct.unpack("<4B", dfd_bytes)
            info.update({
                "colorModel": c_model,
                "colorPrimaries": c_prim,
                "transferFunc": xfer,
                "dfdFlags": dfd_flags,
            })
    return info


# ---------------------------------------------------------------------------
# Section 1: Engine source, timestamps & binary verification
# ---------------------------------------------------------------------------
def section_1_engine_and_binaries() -> dict:
    header("1. ENGINE SOURCE, TIMESTAMPS & BINARY VERIFICATION")
    flags = {
        "source_has_rgba_toggle": False,
        "source_has_swap_toggle": False,
        "bin_has_rgba_toggle": False,
        "bin_has_swap_toggle": False,
    }

    for p in (GX_CORE_CPP, GX_VK_CPP, GX_CORE_H, BUILD_DIR / "CubeEvil4", BUILD_DIR / "libCubeEvil4_shell.so"):
        print(f"  {str(p):58s} {fmt_mtime(p)}")

    if GX_CORE_CPP.is_file():
        core_src = GX_CORE_CPP.read_text(encoding="utf-8", errors="replace")
        flags["source_has_rgba_toggle"] = "RE4_BASIS_RGBA" in core_src
        flags["source_has_swap_toggle"] = "RE4_BASIS_SWAP_RB" in core_src
        print(f"\n  gx_core.cpp contains RE4_BASIS_RGBA    : {flags['source_has_rgba_toggle']}")
        print(f"  gx_core.cpp contains RE4_BASIS_SWAP_RB : {flags['source_has_swap_toggle']}")
        print(f"  gx_core.cpp contains kBasisKtx2        : {'c4tex::kBasisKtx2' in core_src}")
        m = re.search(r"bool GxCore::PutHd\(", core_src)
        if m:
            start_ln = core_src[: m.start()].count("\n") + 1
            print(f"\n  --- gx_core.cpp PutHd() tail (lines {start_ln + 84}..{start_ln + 150}) ---")
            print_lines(GX_CORE_CPP, start_ln + 84, start_ln + 150)

    for bin_p in (BUILD_DIR / "libCubeEvil4_shell.so", BUILD_DIR / "CubeEvil4"):
        if not bin_p.is_file():
            continue
        blob = bin_p.read_bytes()
        has_rgba = b"RE4_BASIS_RGBA" in blob
        has_swap = b"RE4_BASIS_SWAP_RB" in blob
        has_bc7_msg = b"hardware BC7" in blob
        has_rgba_msg = b"Basis Universal KTX2 -> RGBA8" in blob
        if bin_p.name == "libCubeEvil4_shell.so":
            flags["bin_has_rgba_toggle"] = has_rgba
            flags["bin_has_swap_toggle"] = has_swap
        elif not flags["bin_has_rgba_toggle"]:
            flags["bin_has_rgba_toggle"] = has_rgba
            flags["bin_has_swap_toggle"] = has_swap
        print(
            f"\n  Binary {bin_p.name}: RE4_BASIS_RGBA={has_rgba}, "
            f"RE4_BASIS_SWAP_RB={has_swap}, bc7_msg={has_bc7_msg}, rgba_msg={has_rgba_msg}"
        )

    if GX_VK_CPP.is_file():
        vk_src = GX_VK_CPP.read_text(encoding="utf-8", errors="replace")
        for pat, label, span in (
            (r"unsigned BeginTexture\(", "gx_vk.cpp BeginTexture()", 16),
            (r"void TextureLevel\(", "gx_vk.cpp TextureLevel()", 18),
            (r"unsigned BeginCompressed\(", "gx_vk.cpp BeginCompressed()", 24),
            (r"views\[10\] =", "gx_vk.cpp s10 HDRI binding", 8),
        ):
            m = re.search(pat, vk_src)
            if m:
                ln = vk_src[: m.start()].count("\n") + 1
                print(f"\n  --- {label} (line {ln}) ---")
                print_lines(GX_VK_CPP, max(1, ln - 1), ln + span)

        b8_hits = [
            f"  line {i}: {line.strip()}"
            for i, line in enumerate(vk_src.splitlines(), 1)
            if "VK_FORMAT_B8G8R8A8" in line or "B8G8R8A8" in line or "components" in line
        ]
        print(f"\n  --- gx_vk.cpp B8G8R8A8 / swizzle occurrences ({len(b8_hits)}) ---")
        for h_line in b8_hits[:12]:
            print(h_line)

    if GX_CORE_H.is_file():
        hdr_src = GX_CORE_H.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"struct BsdfLiveConfig", hdr_src)
        if m:
            ln = hdr_src[: m.start()].count("\n") + 1
            print(f"\n  --- gx_core.h BsdfLiveConfig (line {ln}) ---")
            print_lines(GX_CORE_H, ln, ln + 9)

    return flags


# ---------------------------------------------------------------------------
# Section 2: Build flags & ABI check
# ---------------------------------------------------------------------------
def section_2_build_flags() -> None:
    header("2. BASIS TRANSCODER BUILD FLAGS & ABI CHECK")
    ninja_file = BUILD_DIR / "build.ninja"
    if not ninja_file.is_file():
        print(f"  [skip] Missing {ninja_file}")
        return
    txt = ninja_file.read_text(encoding="utf-8", errors="replace")
    for obj_name in ("basisu_transcoder.cpp.o", "gx_core.cpp.o"):
        pat = re.compile(rf"^build [^\n]*{re.escape(obj_name)}:[^\n]*\n(?:  [^\n]*\n)+", re.MULTILINE)
        m = pat.search(txt)
        if not m:
            print(f"\n  Target: {obj_name} (not found in build.ninja)")
            continue
        block = m.group(0)
        print(f"\n  Target: {obj_name}")
        for key in ("DEFINES", "FLAGS"):
            km = re.search(rf"^\s*{key}\s*=\s*(.+)$", block, re.MULTILINE)
            if km:
                print(f"    {key:7s} = {km.group(1).strip()}")

    libs = sorted(p.name for p in BUILD_DIR.glob("lib*.a") if "basis" in p.name or "zstd" in p.name)
    print(f"\n  Static libs found: {libs}")


# ---------------------------------------------------------------------------
# Section 3: Texture pack audit & basisu -unpack verification
# ---------------------------------------------------------------------------
def section_3_pack_audit(tmp_dir: Path) -> tuple[list[dict], bool]:
    header("3. TEXTURE PACK AUDIT & PAYLOAD ACCURACY (basisu -unpack)")
    encode_swap = False
    if TEX_DIR.is_dir():
        print("  Files in data/textures/:")
        for p in sorted(TEX_DIR.iterdir()):
            if p.is_file():
                print(f"    {p.name:36s} {fmt_mb(p.stat().st_size)}")

    if not DIFF_PACK.is_file():
        print(f"\n  [skip] Missing {DIFF_PACK}")
        return [], encode_swap

    png_map: dict[str, Path] = {}
    if DIFF_SRC.is_dir():
        for p in DIFF_SRC.rglob("*.png"):
            low = p.stem.lower()
            if not low.endswith("_nrm") and not low.endswith("_orm"):
                png_map[low] = p
        print(f"\n  Indexed {len(png_map)} original PNGs from {DIFF_SRC}")
    else:
        print(f"\n  Note: {DIFF_SRC} not present (cannot diff directly against original PNGs).")

    picked: list[dict] = []
    enc_counts: dict[int, int] = {}
    fmt_counts: dict[int, int] = {}
    sc_counts: dict[int, int] = {}
    xf_counts: dict[int, int] = {}
    non_mult4 = 0

    with DIFF_PACK.open("rb") as f:
        hdr_raw = f.read(128)
        magic, ver, _, count, entry_sz, idx_off, _, file_bytes, max_side, _, info_off, info_bytes, _, _ = struct.unpack(
            C4TEX_HEADER_FMT, hdr_raw
        )
        print(
            f"\n  {DIFF_PACK.name}: magic={magic!r}, v={ver}, entries={count}, "
            f"maxSide={max_side}, size={fmt_mb(file_bytes)}"
        )
        if info_bytes:
            f.seek(info_off)
            for line in f.read(info_bytes).decode("utf-8", errors="replace").strip().splitlines():
                print(f"    info: {line}")

        f.seek(idx_off)
        idx_raw = f.read(count * entry_sz)
        all_entries = []
        intro_entry = None
        for i in range(count):
            th, tl, ow, oh, gf, fl, enc, lvls, w, h, crc, d_off, d_bytes, _ = struct.unpack_from(
                C4TEX_ENTRY_FMT, idx_raw, i * 48
            )
            enc_counts[enc] = enc_counts.get(enc, 0) + 1
            fmt_counts[gf] = fmt_counts.get(gf, 0) + 1
            if (w % 4) != 0 or (h % 4) != 0:
                non_mult4 += 1
            rec = {
                "idx": i, "tex_hash": th, "tlut_hash": tl,
                "orig_w": ow, "orig_h": oh, "gx_fmt": gf, "flags": fl,
                "enc": enc, "levels": lvls, "w": w, "h": h,
                "d_off": d_off, "d_bytes": d_bytes,
                "stem": dolphin_stem(ow, oh, th, tl, gf, fl).lower(),
            }
            all_entries.append(rec)
            if th == TARGET_INTRO_HASH and intro_entry is None:
                intro_entry = rec

        if intro_entry:
            print(
                f"  Found intro/title entry {TARGET_INTRO_HASH:016x}: "
                f"idx={intro_entry['idx']} {intro_entry['w']}x{intro_entry['h']} "
                f"gx_fmt={intro_entry['gx_fmt']} enc={intro_entry['enc']} lvls={intro_entry['levels']}"
            )
            picked.append(intro_entry)

        step = max(1, count // 14)
        for i in range(0, count, step):
            if all_entries[i] not in picked:
                picked.append(all_entries[i])
            if len(picked) >= 12:
                break
        for i in range(1, min(count, 20)):
            if all_entries[i] not in picked:
                picked.append(all_entries[i])
            if len(picked) >= 16:
                break

        for e in all_entries[:: max(1, len(all_entries) // 100)]:
            if e["enc"] == 5 and e["d_bytes"] >= 80:
                f.seek(e["d_off"])
                kinfo = parse_ktx2_header(f.read(min(256, e["d_bytes"])), f=f, base_off=e["d_off"])
                if kinfo["valid"]:
                    sc = kinfo["supercomp"]
                    xf = kinfo.get("transferFunc", -1)
                    sc_counts[sc] = sc_counts.get(sc, 0) + 1
                    xf_counts[xf] = xf_counts.get(xf, 0) + 1

        for e in picked:
            f.seek(e["d_off"])
            e["blob"] = f.read(e["d_bytes"])
            e["ktx_info"] = parse_ktx2_header(e["blob"], f=f, base_off=e["d_off"])

    print(f"\n  Encodings : {enc_counts}  (5=BasisKTX2)")
    print(f"  GX formats: {fmt_counts}")
    print(f"  Non-mult4 : {non_mult4}/{count} entries")
    print(f"  Sampled KTX2 supercomp: {sc_counts} (1=ETC1S/BasisLZ, 2=UASTC/Zstd)")
    print(f"  Sampled KTX2 DFD xfer : {xf_counts} (1=Linear, 2=sRGB)")

    if not BASISU_BIN.is_file():
        print(f"\n  [WARN] Missing basisu binary at {BASISU_BIN}; skipping unpack comparison.")
        return picked, encode_swap

    print("\n  Sampled entries via `basisu -unpack`:")
    for e in picked:
        if e["enc"] != 5:
            continue
        sub = tmp_dir / f"u_{e['idx']}"
        sub.mkdir(exist_ok=True)
        kp = sub / "t.ktx2"
        kp.write_bytes(e["blob"])
        e["ktx_path"] = kp
        e["unpack_dir"] = sub
        run = subprocess.run(
            [str(BASISU_BIN), "-unpack", "-file", str(kp), "-output_path", str(sub)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if run.returncode != 0:
            print(f"    idx={e['idx']:4d} FAILED basisu -unpack (rc={run.returncode})")
            continue

        rgba_pngs = sorted(sub.glob("*_rgb_RGBA32_level_0*.png"))
        bc7_pngs = sorted(sub.glob("*_rgb_BC7_RGBA_level_0*.png"))
        a_pngs = sorted(sub.glob("*_a_RGBA32_0_0*.png"))
        if not rgba_pngs:
            continue

        rgb_arr = np.asarray(Image.open(rgba_pngs[0]).convert("RGB"), dtype=np.uint8)
        e["basisu_rgba_arr"] = rgb_arr
        e["basisu_rgba_mean"] = rgb_arr.astype(np.float32).mean(axis=(0, 1))
        if a_pngs:
            e["basisu_a_arr"] = np.asarray(Image.open(a_pngs[0]).convert("L"), dtype=np.uint8)

        bc7_mean_str = "n/a"
        if bc7_pngs:
            bm = np.asarray(Image.open(bc7_pngs[0]).convert("RGB"), dtype=np.float32).mean(axis=(0, 1))
            bc7_mean_str = f"[{bm[0]:5.1f}, {bm[1]:5.1f}, {bm[2]:5.1f}]"

        orig_str = ""
        sp = png_map.get(e["stem"])
        if sp:
            om = np.asarray(Image.open(sp).convert("RGB"), dtype=np.float32).mean(axis=(0, 1))
            km = e["basisu_rgba_mean"]
            swap_err = abs(om[0] - km[2]) + abs(om[2] - km[0])
            norm_err = abs(om[0] - km[0]) + abs(om[2] - km[2])
            if norm_err > 12.0 and swap_err + 8.0 < norm_err:
                encode_swap = True
                orig_str = f" | orig=[{om[0]:5.1f},{om[1]:5.1f},{om[2]:5.1f}] [R/B SWAP!]"
            else:
                orig_str = f" | orig=[{om[0]:5.1f},{om[1]:5.1f},{om[2]:5.1f}]"

        ki = e["ktx_info"]
        km = e["basisu_rgba_mean"]
        print(
            f"    idx={e['idx']:4d} {e['w']:4d}x{e['h']:<4d} sc={ki.get('supercomp', -1)} "
            f"xf={ki.get('transferFunc', -1)} fmt={e['gx_fmt']:2d} | "
            f"ktx=[{km[0]:5.1f}, {km[1]:5.1f}, {km[2]:5.1f}] | bc7={bc7_mean_str}{orig_str}"
        )

    return picked, encode_swap


# ---------------------------------------------------------------------------
# Section 4: Direct C++ transcoder probe + wide RGB/BGR channel audit
# ---------------------------------------------------------------------------
def compile_probe_binary(tmp_dir: Path) -> Path | None:
    cxx = shutil.which("g++") or shutil.which("clang++") or shutil.which("c++")
    if not cxx:
        print("  [WARN] No C++ compiler found (g++/clang++); skipping direct transcoder probe.")
        return None
    basis_lib = next(iter(BUILD_DIR.rglob("libre4_basis_transcoder.a")), None)
    zstd_lib = next(iter(BUILD_DIR.rglob("libre4_zstd.a")), None)
    if not basis_lib or not zstd_lib:
        print(f"  [WARN] Missing static libs in {BUILD_DIR} (basis={basis_lib}, zstd={zstd_lib}).")
        return None

    probe_cpp = tmp_dir / "probe.cpp"
    probe_bin = tmp_dir / "probe"
    probe_cpp.write_text(PROBE_CPP, encoding="utf-8")
    cmd = [
        cxx, "-std=c++17", "-O2",
        "-DBASISD_SUPPORT_KTX2=1",
        "-DBASISD_SUPPORT_KTX2_ZSTD=1",
        f"-I{BASIS_DIR / 'transcoder'}",
        str(probe_cpp),
        str(basis_lib),
        str(zstd_lib),
        "-pthread", "-lm",
        "-o", str(probe_bin),
    ]
    run = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if run.returncode != 0:
        err = (run.stderr or run.stdout).decode("utf-8", errors="replace").strip()
        print(f"  [WARN] Failed to compile C++ probe:\n{err}")
        return None
    return probe_bin


def run_batch_channel_audit(
    probe_bin: Path, tmp_dir: Path, pack_path: Path, label: str, max_samples: int
) -> dict:
    """Fast --stats-only RGB bias and R/B-swap audit across any KTX2 .c4tex pack."""
    stats = {"label": label, "count": 0, "blue_dom": False, "swapped_suspect": False}
    if not pack_path.is_file():
        print(f"\n  [skip] {label}: missing {pack_path}")
        return stats

    blobs: list[tuple[int, int, int, bytes]] = []
    with pack_path.open("rb") as f:
        hdr = struct.unpack(C4TEX_HEADER_FMT, f.read(128))
        magic, _, _, count, entry_sz, idx_off = hdr[0], hdr[1], hdr[2], hdr[3], hdr[4], hdr[5]
        if magic != C4TEX_MAGIC or entry_sz != 48 or count == 0:
            print(f"\n  [skip] {label}: unexpected header")
            return stats
        f.seek(idx_off)
        idx_raw = f.read(count * 48)
        step = max(1, count // max_samples)
        for i in range(0, count, step):
            _, _, _, _, _, _, enc, _, w, h, _, d_off, d_bytes, _ = struct.unpack_from(C4TEX_ENTRY_FMT, idx_raw, i * 48)
            if enc != 5 or d_bytes < 80:
                continue
            f.seek(d_off)
            blobs.append((i, w, h, f.read(d_bytes)))
            if len(blobs) >= max_samples:
                break

    if not blobs:
        print(f"\n  [skip] {label}: no KTX2 (enc=5) entries found.")
        return stats

    sub = tmp_dir / re.sub(r"[^a-zA-Z0-9_]+", "_", label)
    sub.mkdir(exist_ok=True)
    ktx_paths = []
    for i, _, _, raw in blobs:
        kp = sub / f"b_{i}.ktx2"
        kp.write_bytes(raw)
        ktx_paths.append(str(kp))

    run = subprocess.run(
        [str(probe_bin), "--stats-only"] + ktx_paths,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if run.returncode != 0:
        print(f"\n  [WARN] {label}: stats probe rc={run.returncode}")
        return stats

    rgbs = []
    for line in run.stdout.decode("utf-8", errors="replace").splitlines():
        if not line.startswith("PROBE|"):
            continue
        p = line.split("|")
        if len(p) >= 14 and p[2] == "OK":
            rgbs.append((float(p[6]), float(p[7]), float(p[8]), float(p[9])))

    if not rgbs:
        print(f"\n  [WARN] {label}: no valid decoded entries.")
        return stats

    arr = np.asarray(rgbs, dtype=np.float32)
    mean_rgba = arr.mean(axis=0)
    b_gt_r = int(np.sum(arr[:, 2] > arr[:, 0] + 0.5))
    r_gt_b = int(np.sum(arr[:, 0] > arr[:, 2] + 0.5))
    strong_b = int(np.sum(arr[:, 2] > arr[:, 0] + 3.0))
    strong_r = int(np.sum(arr[:, 0] > arr[:, 2] + 3.0))
    rgb_asc = int(np.sum((arr[:, 0] + 0.5 < arr[:, 1]) & (arr[:, 1] + 0.5 < arr[:, 2])))
    rgb_desc = int(np.sum((arr[:, 0] > arr[:, 1] + 0.5) & (arr[:, 1] > arr[:, 2] + 0.5)))
    med_b_minus_r = float(np.median(arr[:, 2] - arr[:, 0]))
    n = len(arr)

    stats.update({
        "count": n,
        "mean_rgba": mean_rgba.round(1).tolist(),
        "b_gt_r": b_gt_r,
        "r_gt_b": r_gt_b,
        "med_b_minus_r": round(med_b_minus_r, 1),
    })

    print(f"\n  --- Channel Audit: {label} ({n} sampled KTX2 entries) ---")
    print(f"    Global mean RGBA   : [{mean_rgba[0]:5.1f}, {mean_rgba[1]:5.1f}, {mean_rgba[2]:5.1f}, {mean_rgba[3]:5.1f}]")
    print(f"    B > R vs R > B     : {b_gt_r:3d}/{n} ({100.0 * b_gt_r / n:5.1f}%) vs {r_gt_b:3d}/{n} ({100.0 * r_gt_b / n:5.1f}%)")
    print(f"    |B-R| > 3.0 counts : B-heavy={strong_b:3d} vs R-heavy={strong_r:3d}")
    print(f"    R < G < B vs R>G>B : {rgb_asc:3d}/{n} vs {rgb_desc:3d}/{n}  |  median (B - R) = {med_b_minus_r:+.1f}")

    if "diffuse" in label.lower():
        if b_gt_r >= int(n * 0.72) and (mean_rgba[2] - mean_rgba[0]) > 6.0:
            stats["blue_dom"] = True
            stats["swapped_suspect"] = True
            print("    [!] STRONG BLUE BIAS / LIKELY R-B SWAP (diffuse RE4 textures are normally R > G > B!)")
    elif "normal" in label.lower():
        if mean_rgba[0] > 180.0 and mean_rgba[2] < 160.0:
            stats["swapped_suspect"] = True
            print("    [!] NORMAL MAP R/B SWAPPED! (Red carries Z instead of Blue!)")
        elif mean_rgba[2] > 180.0:
            print("    [OK] Normal Z channel sits in Blue as expected.")
    elif "orm" in label.lower():
        if mean_rgba[2] > 180.0 and mean_rgba[0] < 80.0:
            stats["swapped_suspect"] = True
            print("    [!] ORM MAP R/B SWAPPED! (Blue carries AO instead of Red!)")
        elif mean_rgba[0] > 160.0 and mean_rgba[2] < 80.0:
            print("    [OK] ORM channels look right (high AO in R, low Metal in B).")

    return stats


def save_rgb_vs_bgr_contact_sheet(valid_picked: list[dict], out_path: Path) -> None:
    """Save a side-by-side PNG (Left = As Stored RGB, Right = R/B Swapped BGR) for visual proof."""
    intro = [e for e in valid_picked if e["tex_hash"] == TARGET_INTRO_HASH]
    others = [e for e in valid_picked if e["tex_hash"] != TARGET_INTRO_HASH]
    others.sort(key=lambda e: abs(float(e["basisu_rgba_mean"][2] - e["basisu_rgba_mean"][0])), reverse=True)
    chosen = (intro + others)[:6]
    if not chosen:
        return

    tile_w = 320
    label_h = 20
    gap = 6
    tiles = []
    for e in chosen:
        rgb = e["basisu_rgba_arr"][..., :3]
        h, w = rgb.shape[:2]
        th = min(220, max(64, int(round(tile_w * (h / float(max(1, w)))))))
        im_rgb = Image.fromarray(rgb).resize((tile_w, th), Image.Resampling.LANCZOS)
        im_bgr = Image.fromarray(rgb[..., [2, 1, 0]]).resize((tile_w, th), Image.Resampling.LANCZOS)
        row = Image.new("RGB", (tile_w * 2 + gap, th + label_h), (24, 24, 24))
        row.paste(im_rgb, (0, label_h))
        row.paste(im_bgr, (tile_w + gap, label_h))
        draw = ImageDraw.Draw(row)
        m = e["basisu_rgba_mean"]
        draw.text((6, 4), f"idx={e['idx']} AS STORED RGB [{m[0]:.0f},{m[1]:.0f},{m[2]:.0f}]", fill=(235, 235, 235))
        draw.text((tile_w + gap + 6, 4), f"R/B SWAPPED BGR [{m[2]:.0f},{m[1]:.0f},{m[0]:.0f}]", fill=(255, 210, 120))
        tiles.append(row)

    total_h = sum(t.height + gap for t in tiles) + gap
    sheet = Image.new("RGB", (tile_w * 2 + gap, total_h), (12, 12, 12))
    y = gap
    for t in tiles:
        sheet.paste(t, (0, y))
        y += t.height + gap
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG")
    print(f"\n  Saved visual RGB-vs-BGR contact sheet -> {out_path}")
    print("    (Open it to immediately compare left=as stored vs right=R/B swapped!)")


def section_4_runtime_probe_and_audit(picked: list[dict], tmp_dir: Path) -> dict:
    header("4. DIRECT C++ PROBE & WIDE PACK CHANNEL AUDIT")
    res = {
        "ran": False,
        "rgba_mismatch": False,
        "bc7_mismatch": False,
        "mip_fail": False,
        "diff_bias": {},
        "nrm_bias": {},
        "orm_bias": {},
    }

    probe_bin = compile_probe_binary(tmp_dir)
    if not probe_bin:
        return res

    valid_picked = [e for e in picked if "ktx_path" in e and e["ktx_path"].is_file()]
    if valid_picked:
        run = subprocess.run(
            [str(probe_bin)] + [str(e["ktx_path"]) for e in valid_picked],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if run.returncode == 0:
            res["ran"] = True
            for line in run.stdout.decode("utf-8", errors="replace").splitlines():
                if not line.startswith("PROBE|"):
                    continue
                p = line.split("|")
                if len(p) < 14:
                    continue
                idx_pos = int(p[1])
                e = valid_picked[idx_pos]
                status = p[2]
                w, h, lvls = int(p[3]), int(p[4]), int(p[5])
                mr, mg, mb, ma = float(p[6]), float(p[7]), float(p[8]), float(p[9])
                bc7_ok, bc7_all_ok = int(p[10]), int(p[11])
                failed_mip = int(p[13])
                if status != "OK":
                    print(f"  idx={e['idx']:4d} FAILED ({status})")
                    res["rgba_mismatch"] = True
                    continue
                if not bc7_all_ok:
                    res["mip_fail"] = True

                max_diff = -1
                probe_rgba_p = Path(str(e["ktx_path"]) + ".probe.rgba")
                if probe_rgba_p.is_file() and "basisu_rgba_arr" in e:
                    raw = np.frombuffer(probe_rgba_p.read_bytes(), dtype=np.uint8).reshape((h, w, 4))
                    diff_rgb = int(np.max(np.abs(raw[..., :3].astype(np.int16) - e["basisu_rgba_arr"].astype(np.int16))))
                    if "basisu_a_arr" in e:
                        diff_a = int(np.max(np.abs(raw[..., 3].astype(np.int16) - e["basisu_a_arr"].astype(np.int16))))
                        max_diff = max(diff_rgb, diff_a)
                    else:
                        max_diff = diff_rgb
                    if max_diff > 0:
                        res["rgba_mismatch"] = True

                bc7_cmp = "SKIP"
                probe_bc7_p = Path(str(e["ktx_path"]) + ".probe.bc7")
                dds_hits = sorted(e["unpack_dir"].glob("*_transcoded_BC7_RGBA_layer_0000.dds"))
                if bc7_ok and probe_bc7_p.is_file() and dds_hits:
                    pbc7 = probe_bc7_p.read_bytes()
                    dds = dds_hits[0].read_bytes()
                    hdr_sz = 148 if (len(dds) >= 148 and dds[84:88] == b"DX10") else 128
                    dds_lvl0 = dds[hdr_sz : hdr_sz + len(pbc7)]
                    if len(dds_lvl0) == len(pbc7) and dds_lvl0 == pbc7:
                        bc7_cmp = "BIT-EXACT" if bc7_all_ok else f"LVL0-OK(mip {failed_mip} FAIL)"
                    else:
                        bc7_cmp = "MISMATCH"
                        res["bc7_mismatch"] = True
                elif not bc7_ok:
                    bc7_cmp = "FAIL"
                    res["bc7_mismatch"] = True

                swap_tag = " [B>>R]" if (mb - mr > 10.0) else ""
                print(
                    f"  idx={e['idx']:4d} {w:4d}x{h:<4d} lvls={lvls:2d} | "
                    f"probeRGBA=[{mr:5.1f},{mg:5.1f},{mb:5.1f},{ma:5.1f}] | "
                    f"vs_basisu_maxDiff={max_diff:3d} | bc7={bc7_cmp}{swap_tag}"
                )

    res["diff_bias"] = run_batch_channel_audit(probe_bin, tmp_dir, DIFF_PACK, "re4_hd.c4tex (diffuse)", max_samples=80)
    res["nrm_bias"] = run_batch_channel_audit(probe_bin, tmp_dir, TEX_DIR / "re4_hd_nrm.c4tex", "re4_hd_nrm.c4tex (normal)", max_samples=8)
    res["orm_bias"] = run_batch_channel_audit(probe_bin, tmp_dir, TEX_DIR / "re4_hd_orm.c4tex", "re4_hd_orm.c4tex (ORM)", max_samples=8)

    with_arr = [e for e in valid_picked if "basisu_rgba_arr" in e]
    save_rgb_vs_bgr_contact_sheet(with_arr, Path("/tmp/re4_blue_check/compare_rgb_vs_bgr.png"))
    return res


# ---------------------------------------------------------------------------
# Section 5: Automated verdict & optional game launch
# ---------------------------------------------------------------------------
def section_verdict(eng_flags: dict, encode_swap: bool, probe: dict) -> None:
    header("5. AUTOMATED VERDICT")
    if not eng_flags["source_has_rgba_toggle"] or not eng_flags["bin_has_rgba_toggle"]:
        print("  [!] RE4_BASIS_RGBA is NOT compiled into your active libCubeEvil4_shell.so!")
        print("      Run `python3 tools/pack_basis_c4tex.py patch` first, then re-test RE4_BASIS_RGBA=1.")
    if encode_swap:
        print("  [!] Payload mismatch / R-B swap detected inside re4_hd.c4tex vs original PNGs!")
    diff_bias = probe.get("diff_bias", {})
    if diff_bias.get("blue_dom"):
        print(
            f"  [!] WIDE DIFFUSE AUDIT FLAGGED BLUE DOMINANCE: {diff_bias.get('b_gt_r')}/{diff_bias.get('count')} "
            f"entries have B > R (mean RGBA={diff_bias.get('mean_rgba')}, median B-R={diff_bias.get('med_b_minus_r'):+.1f})!"
        )
        print("      Open /tmp/re4_blue_check/compare_rgb_vs_bgr.png and test RE4_BASIS_SWAP_RB=1 in-game!")
    if probe.get("nrm_bias", {}).get("swapped_suspect"):
        print("  [!] re4_hd_nrm.c4tex appears R/B swapped!")
    if probe.get("orm_bias", {}).get("swapped_suspect"):
        print("  [!] re4_hd_orm.c4tex appears R/B swapped!")
    if probe.get("rgba_mismatch"):
        print("  [!] libre4_basis_transcoder.a decoded cTFRGBA32 DIFFERENTLY from basisu -unpack!")
    if probe.get("bc7_mismatch"):
        print("  [!] libre4_basis_transcoder.a BC7 blocks differ from basisu -unpack DDS!")
    if probe.get("mip_fail"):
        print("  [!] One or more KTX2 mip levels failed BC7 transcoding in libre4_basis_transcoder.a!")
    if (
        eng_flags["bin_has_rgba_toggle"]
        and not encode_swap
        and not diff_bias.get("blue_dom")
        and probe.get("ran")
        and not probe.get("rgba_mismatch")
        and not probe.get("bc7_mismatch")
    ):
        print("  [OK] Source KTX2 payloads AND libre4_basis_transcoder.a output match basisu -unpack.")
        print("       If RE4_BASIS_RGBA=1 STILL shows blue, check PutHd() tail / gx_vk.cpp output above!")


def launch_game(swap_rb: bool) -> None:
    exe = BUILD_DIR / "CubeEvil4"
    if not exe.is_file():
        print(f"\n[skip] Game binary not found: {exe}")
        return
    env = os.environ.copy()
    if swap_rb:
        header("LAUNCHING CubeEvil4 WITH RE4_BASIS_SWAP_RB=1 (PBR maps disabled)")
        env["RE4_PBR_NRM"] = "none"
        env["RE4_PBR_ORM"] = "none"
        env["RE4_BASIS_SWAP_RB"] = "1"
    else:
        header("LAUNCHING CubeEvil4 WITH RE4_BASIS_RGBA=1 (unbuffered log capture)")
        env["RE4_BASIS_RGBA"] = "1"
    cmd = [str(exe)]
    if shutil.which("stdbuf"):
        cmd = ["stdbuf", "-o0", "-e0"] + cmd
    try:
        subprocess.run(cmd, env=env)
    except KeyboardInterrupt:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="CubeEvil4 KTX2 / BC7 & blue-tint diagnostic suite.")
    parser.add_argument("--run-game", action="store_true", help="Launch CubeEvil4 with RE4_BASIS_RGBA=1 afterward.")
    parser.add_argument("--swap-rb", action="store_true", help="Launch CubeEvil4 with RE4_BASIS_SWAP_RB=1 afterward.")
    args = parser.parse_args()

    eng_flags = section_1_engine_and_binaries()
    section_2_build_flags()
    with tempfile.TemporaryDirectory(prefix="re4_diag_") as tmp_root:
        tmp_dir = Path(tmp_root)
        picked, encode_swap = section_3_pack_audit(tmp_dir)
        probe = section_4_runtime_probe_and_audit(picked, tmp_dir)
    section_verdict(eng_flags, encode_swap, probe)

    if args.swap_rb:
        launch_game(swap_rb=True)
    elif args.run_game:
        launch_game(swap_rb=False)


if __name__ == "__main__":
    main()