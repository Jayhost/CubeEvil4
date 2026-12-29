#!/usr/bin/env python3
"""
CubeEvil4 All-in-One Diagnostic for:
  1. Pixelated walls / faces (4x4 ETC1S block amplification in _nrm, sampler/anisotropy/LOD settings)
  2. Random black screen-filling textures (boulder dust/mist IA4/IA8 alpha loss, shader NaNs,
     transparent/additive draws hitting the PBR shader, or Vulkan staging buffer overflow)
  3. Lag / stutter on texture loads (synchronous render-thread LoadPbrMaps KTX2->BC7 timing,
     missing background thread / cache eviction leaks)

Usage (from the CubeEvil4-Android repository root):
  python3 tools/diagnose_pbr_issues.py
"""

from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile

try:
    import numpy as np
except ImportError as exc:
    sys.exit(f"Missing Python dependency ({exc}). Install with: pip install numpy")

BUILD_DIR = Path("port/build/desktop-linux")
TEX_DIR = BUILD_DIR / "data" / "textures"
DIFF_PACK = TEX_DIR / "re4_hd.c4tex"
NRM_PACK = TEX_DIR / "re4_hd_nrm.c4tex"
ORM_PACK = TEX_DIR / "re4_hd_orm.c4tex"

BASIS_REPO = Path("port/third_party/basis_universal")
GX_CORE_CPP = Path("port/android-decomp/app/src/main/cpp/gx_core.cpp")
GX_VK_CPP = Path("port/android-decomp/app/src/main/cpp/gx_vk.cpp")
GX_GL_SHADER = Path("port/android-decomp/app/src/main/cpp/gx_gl_shader.cpp")

C4TEX_MAGIC = b"C4TEXPAK"
C4TEX_HEADER_FMT = "<8sIIIIQQQIIIII60s"
C4TEX_ENTRY_FMT = "<QQHHBBBBHHIQII"
ENC_BASIS_KTX2 = 5

PROBE_CPP = r"""
#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>

#include "basisu_transcoder.h"

int main(int argc, char **argv) {
  if (argc < 3) return 1;
  std::ifstream pak(argv[1], std::ios::binary);
  std::ifstream mf(argv[2]);
  if (!pak || !mf) return 2;

  basist::basisu_transcoder_init();
  std::vector<std::uint8_t> comp, rgba, bc7;

  std::string line;
  while (std::getline(mf, line)) {
    if (line.empty()) continue;
    std::istringstream iss(line);
    std::uint64_t idx = 0, gxFmt = 0, off = 0, sz = 0;
    if (!(iss >> idx >> gxFmt >> off >> sz)) continue;

    comp.resize(static_cast<std::size_t>(sz));
    pak.clear();
    pak.seekg(static_cast<std::streamoff>(off), std::ios::beg);
    if (!pak.read(reinterpret_cast<char *>(comp.data()), static_cast<std::streamsize>(sz))) {
      std::printf("ERR|%llu|READ\n", static_cast<unsigned long long>(idx));
      continue;
    }

    using Clock = std::chrono::steady_clock;
    const auto t0 = Clock::now();
    basist::ktx2_transcoder ktx;
    if (!ktx.init(comp.data(), static_cast<std::uint32_t>(comp.size())) || !ktx.start_transcoding()) {
      std::printf("ERR|%llu|INIT\n", static_cast<unsigned long long>(idx));
      continue;
    }
    const std::uint32_t levels = ktx.get_levels();
    basist::ktx2_image_level_info li{};
    if (levels == 0 || !ktx.get_image_level_info(li, 0, 0, 0)) {
      std::printf("ERR|%llu|INFO\n", static_cast<unsigned long long>(idx));
      continue;
    }

    int bc7Ok = 1;
    for (std::uint32_t l = 0; l < levels; ++l) {
      basist::ktx2_image_level_info ml{};
      if (!ktx.get_image_level_info(ml, l, 0, 0)) {
        bc7Ok = 0;
        break;
      }
      const std::uint32_t blocks = ml.m_total_blocks;
      bc7.resize(static_cast<std::size_t>(blocks) * 16u);
      if (!ktx.transcode_image_level(l, 0, 0, bc7.data(), blocks, basist::transcoder_texture_format::cTFBC7_RGBA)) {
        bc7Ok = 0;
        break;
      }
    }
    const std::uint64_t bc7Us = static_cast<std::uint64_t>(
        std::chrono::duration_cast<std::chrono::microseconds>(Clock::now() - t0).count());

    const std::uint32_t w = std::max(1u, li.m_orig_width);
    const std::uint32_t h = std::max(1u, li.m_orig_height);
    const std::uint32_t pixels = w * h;
    rgba.resize(static_cast<std::size_t>(pixels) * 4u);
    if (!ktx.transcode_image_level(0, 0, 0, rgba.data(), pixels, basist::transcoder_texture_format::cTFRGBA32)) {
      std::printf("ERR|%llu|RGBA\n", static_cast<unsigned long long>(idx));
      continue;
    }

    double sr = 0.0, sg = 0.0, sb = 0.0, sa = 0.0;
    std::uint8_t minA = 255, maxA = 0;
    for (std::uint32_t p = 0; p < pixels; ++p) {
      const std::size_t o = static_cast<std::size_t>(p) * 4u;
      sr += rgba[o + 0];
      sg += rgba[o + 1];
      sb += rgba[o + 2];
      const std::uint8_t a = rgba[o + 3];
      sa += a;
      if (a < minA) minA = a;
      if (a > maxA) maxA = a;
    }

    // Measure 4x4 block-boundary energy vs interior pixel gradient on R & G channels
    double bndSum = 0.0, intSum = 0.0;
    std::uint64_t bndCnt = 0, intCnt = 0;
    for (std::uint32_t y = 0; y < h; ++y) {
      for (std::uint32_t x = 0; x + 1 < w; ++x) {
        const std::size_t o0 = (static_cast<std::size_t>(y) * w + x) * 4u;
        const std::size_t o1 = o0 + 4u;
        const double d = std::abs(int(rgba[o1 + 0]) - int(rgba[o0 + 0])) +
                         std::abs(int(rgba[o1 + 1]) - int(rgba[o0 + 1]));
        if ((x & 3u) == 3u) { bndSum += d; bndCnt++; }
        else { intSum += d; intCnt++; }
      }
    }
    for (std::uint32_t y = 0; y + 1 < h; ++y) {
      for (std::uint32_t x = 0; x < w; ++x) {
        const std::size_t o0 = (static_cast<std::size_t>(y) * w + x) * 4u;
        const std::size_t o1 = o0 + static_cast<std::size_t>(w) * 4u;
        const double d = std::abs(int(rgba[o1 + 0]) - int(rgba[o0 + 0])) +
                         std::abs(int(rgba[o1 + 1]) - int(rgba[o0 + 1]));
        if ((y & 3u) == 3u) { bndSum += d; bndCnt++; }
        else { intSum += d; intCnt++; }
      }
    }
    const double bndMean = bndCnt ? (bndSum / bndCnt) : 0.0;
    const double intMean = intCnt ? (intSum / intCnt) : 0.0;
    const double blkRatio = (intMean > 1e-4) ? (bndMean / intMean) : 1.0;

    std::printf("OK|%llu|%llu|%u|%u|%u|%u|%u|%.1f|%.1f|%.1f|%.1f|%.3f|%d|%llu\n",
                static_cast<unsigned long long>(idx),
                static_cast<unsigned long long>(gxFmt),
                w, h, levels,
                static_cast<unsigned>(minA), static_cast<unsigned>(maxA),
                sa / pixels, sr / pixels, sg / pixels, sb / pixels,
                blkRatio, bc7Ok, static_cast<unsigned long long>(bc7Us));
  }
  return 0;
}
"""


def section(title: str) -> None:
    print("\n" + "=" * 74)
    print(title)
    print("=" * 74)


def show_excerpt(path: Path, pattern: str, label: str, before: int = 1, after: int = 28) -> None:
    if not path.is_file():
        print(f"  [missing] {path}")
        return
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for i, ln in enumerate(lines, 1):
        if re.search(pattern, ln):
            print(f"\n  --- {label} ({path.name}:{i}) ---")
            lo = max(1, i - before)
            hi = min(len(lines), i + after)
            for k in range(lo, hi + 1):
                print(f"  {k:4d}: {lines[k - 1]}")
            return
    print(f"\n  [not found] {label} in {path.name}")


def compile_probe(tmp_dir: Path) -> Path | None:
    cxx = shutil.which("g++") or shutil.which("clang++") or shutil.which("c++")
    if not cxx:
        return None
    basis_lib = next(iter(BUILD_DIR.rglob("libre4_basis_transcoder.a")), None)
    zstd_lib = next(iter(BUILD_DIR.rglob("libre4_zstd.a")), None)
    if not basis_lib or not zstd_lib:
        return None
    cpp = tmp_dir / "issue_probe.cpp"
    exe = tmp_dir / "issue_probe"
    cpp.write_text(PROBE_CPP, encoding="utf-8")
    proc = subprocess.run(
        [
            cxx, "-std=c++17", "-O2",
            "-DBASISD_SUPPORT_KTX2=1",
            "-DBASISD_SUPPORT_KTX2_ZSTD=1",
            f"-I{BASIS_REPO / 'transcoder'}",
            str(cpp), str(basis_lib), str(zstd_lib),
            "-pthread", "-lm", "-o", str(exe),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return exe if proc.returncode == 0 else None


def load_entries(pack: Path) -> list[dict]:
    with pack.open("rb") as f:
        hdr = struct.unpack(C4TEX_HEADER_FMT, f.read(128))
        magic, _, _, count, entry_sz, idx_off = hdr[0], hdr[1], hdr[2], hdr[3], hdr[4], hdr[5]
        if magic != C4TEX_MAGIC or entry_sz != 48:
            return []
        f.seek(idx_off)
        idx_raw = f.read(count * 48)
        out = []
        for i in range(count):
            th, tl, ow, oh, gf, fl, enc, lvls, w, h, crc, d_off, d_bytes, _ = struct.unpack_from(
                C4TEX_ENTRY_FMT, idx_raw, i * 48
            )
            out.append({
                "idx": i, "gx_fmt": gf, "enc": enc, "w": w, "h": h,
                "d_off": d_off, "d_bytes": d_bytes,
            })
        return out


def probe_pack(exe: Path, tmp_dir: Path, pack: Path, label: str, picked: list[dict]) -> list[dict]:
    if not pack.is_file() or not picked:
        return []
    mf = tmp_dir / f"{label}.txt"
    mf.write_text(
        "\n".join(f"{e['idx']} {e['gx_fmt']} {e['d_off']} {e['d_bytes']}" for e in picked) + "\n",
        encoding="utf-8",
    )
    proc = subprocess.run([str(exe), str(pack), str(mf)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    rows = []
    for ln in proc.stdout.decode("utf-8", errors="replace").splitlines():
        p = ln.split("|")
        if p[0] == "OK" and len(p) >= 15:
            rows.append({
                "idx": int(p[1]), "gx_fmt": int(p[2]),
                "w": int(p[3]), "h": int(p[4]), "lvls": int(p[5]),
                "minA": int(p[6]), "maxA": int(p[7]), "meanA": float(p[8]),
                "r": float(p[9]), "g": float(p[10]), "b": float(p[11]),
                "blkRatio": float(p[12]), "bc7Ok": int(p[13]), "bc7Us": int(p[14]),
            })
    return rows


def main() -> None:
    section("1. TEXTURE PACK BLOCKINESS, ALPHA-OVERLAY & BC7 TIMING AUDIT")
    with tempfile.TemporaryDirectory(prefix="re4_issue_diag_") as tmp_root:
        tmp_dir = Path(tmp_root)
        exe = compile_probe(tmp_dir)
        if not exe:
            print("  [WARN] Could not compile C++ probe; skipping pack measurements.")
        else:
            for label, pack in (("diffuse", DIFF_PACK), ("normal", NRM_PACK), ("orm", ORM_PACK)):
                if not pack.is_file():
                    print(f"  [missing] {pack}")
                    continue
                entries = [e for e in load_entries(pack) if e["enc"] == ENC_BASIS_KTX2 and e["d_bytes"] >= 80]
                step = max(1, len(entries) // 80)
                picked = entries[::step][:80]
                rows = probe_pack(exe, tmp_dir, pack, label, picked)
                if not rows:
                    continue
                br = np.array([r["blkRatio"] for r in rows], dtype=np.float64)
                us = np.array([r["bc7Us"] for r in rows], dtype=np.float64)
                bc7_fail = sum(1 for r in rows if r["bc7Ok"] == 0)
                black_opaque = sum(
                    1 for r in rows if (r["r"] < 4.0 and r["g"] < 4.0 and r["b"] < 4.0 and r["minA"] == 255)
                )
                print(
                    f"  {label:7s} ({len(rows):2d} samples): "
                    f"4x4 blockRatio median={np.median(br):.3f} p90={np.percentile(br, 90):.3f} max={np.max(br):.3f} | "
                    f"BC7 transcode avg={np.mean(us)/1000:.2f}ms p90={np.percentile(us, 90)/1000:.2f}ms max={np.max(us)/1000:.2f}ms | "
                    f"bc7_fail={bc7_fail} | solidBlackOpaque={black_opaque}"
                )
                if np.median(br) > 1.15:
                    print(
                        f"           [!] HIGH 4x4 BLOCK ARTIFACT RATIO ({np.median(br):.3f} > 1.15) in {label}! "
                        "4x4 ETC1S block boundaries are visibly baked into this pack."
                    )

            # Specifically inspect all IA4(2) / IA8(3) / I4(0) / I8(1) dust/fog/overlay textures in re4_hd.c4tex
            if DIFF_PACK.is_file():
                all_diff = load_entries(DIFF_PACK)
                ia_entries = [e for e in all_diff if e["gx_fmt"] in (0, 1, 2, 3) and e["enc"] == ENC_BASIS_KTX2]
                ia_rows = probe_pack(exe, tmp_dir, DIFF_PACK, "ia_overlays", ia_entries)
                if ia_rows:
                    ia23 = [r for r in ia_rows if r["gx_fmt"] in (2, 3)]
                    ia23_opaque = [r for r in ia23 if r["minA"] == 255]
                    ia23_dark_opaque = [
                        r for r in ia23_opaque if (r["r"] + r["g"] + r["b"]) / 3.0 < 35.0
                    ]
                    print(
                        f"\n  Overlay/Dust GX formats (I4/I8/IA4/IA8): {len(ia_rows)} total | "
                        f"IA4/IA8 (alpha formats)={len(ia23)} | fully-opaque (minA=255)={len(ia23_opaque)} | "
                        f"dark+opaque={len(ia23_dark_opaque)}"
                    )
                    if ia23_opaque:
                        print("           [!] Some IA4/IA8 alpha textures have minA=255 (could render as solid black quads!):")
                        for r in ia23_opaque[:8]:
                            print(
                                f"             idx={r['idx']:4d} fmt={r['gx_fmt']} {r['w']}x{r['h']} "
                                f"meanRGBA=[{r['r']:.1f},{r['g']:.1f},{r['b']:.1f},{r['meanA']:.1f}]"
                            )

    section("2. ENGINE SAMPLER, LOADER THREAD & STAGING BUFFER CHECK")
    show_excerpt(GX_CORE_CPP, r"GxSamplerDesc GxCore::SamplerFor\(", "gx_core.cpp SamplerFor()", 0, 32)
    show_excerpt(GX_CORE_CPP, r"void GxCore::DropTextures\(", "gx_core.cpp DropTextures() / eviction", 0, 26)
    show_excerpt(GX_CORE_CPP, r"bool GxCore::UploadHd\(", "gx_core.cpp UploadHd()", 0, 34)
    show_excerpt(GX_CORE_CPP, r"struct TexLoader|class TexLoader", "gx_core.cpp TexLoader", 0, 28)
    show_excerpt(GX_VK_CPP, r"bool Alloc\(.*staging|Alloc\(std::vector<Buffer>", "gx_vk.cpp staging Alloc()", 0, 30)
    show_excerpt(GX_VK_CPP, r"VkSampler SamplerOf\(", "gx_vk.cpp SamplerOf()", 0, 32)

    section("3. SHADER PBR GATING & BLACK-SCREEN / NaN HAZARD CHECK")
    show_excerpt(GX_GL_SHADER, r"bool BsdfEnabled\(", "gx_gl_shader.cpp BsdfEnabled()", 0, 14)
    show_excerpt(GX_GL_SHADER, r"hasCompanionPbr", "gx_gl_shader.cpp PBR companion + blend/alpha path", 4, 85)


if __name__ == "__main__":
    main()