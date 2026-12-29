#!/usr/bin/env python3
"""
CubeEvil4 Deep Reflection, Typewriter-Backdrop & Normal-Blockiness Diagnostic.

Inspects the three exact places that can cause blocky reflections on walls/faces
and a smudged environment map on the Typewriter save/load screen:
  1. Full GLSL companion-PBR / UV / TBN / IBL shader block in gx_gl_shader.cpp
     (lines 820..1095) plus gx_vk.cpp pbrMap/s8/s9/s10 binding & uniform packing.
  2. Wide ORM metallic & roughness audit across 200 entries of re4_hd_orm.c4tex
     (checks if neutral grey walls / typewriter backdrops are getting high metallic
     and low roughness from pbr_texgen's auto heuristic).
  3. Controlled A/B test on 6 normal maps comparing UASTC with no RDO vs rdo_l=0.5,
     1.0, and 3.5 so we see exactly why normal 4x4 blockRatio jumped to 1.746.

Usage (from the CubeEvil4-Android repository root):
  python3 tools/diagnose_reflections_deep.py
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
    from PIL import Image
except ImportError as exc:
    sys.exit(f"Missing Python dependency ({exc}). Install with: pip install numpy pillow")

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
from pbr_texgen import generate_pbr_maps

BUILD_DIR = Path("port/build/desktop-linux")
TEX_DIR = BUILD_DIR / "data" / "textures"
DIFF_PACK = TEX_DIR / "re4_hd.c4tex"
NRM_PACK = TEX_DIR / "re4_hd_nrm.c4tex"
ORM_PACK = TEX_DIR / "re4_hd_orm.c4tex"

BASIS_REPO = Path("port/third_party/basis_universal")
BASISU_BIN = Path("port/build/basis_universal/basisu")

GX_GL_SHADER = Path("port/android-decomp/app/src/main/cpp/gx_gl_shader.cpp")
GX_VK_CPP = Path("port/android-decomp/app/src/main/cpp/gx_vk.cpp")
GX_CORE_CPP = Path("port/android-decomp/app/src/main/cpp/gx_core.cpp")

C4TEX_MAGIC = b"C4TEXPAK"
C4TEX_HEADER_FMT = "<8sIIIIQQQIIIII60s"
C4TEX_ENTRY_FMT = "<QQHHBBBBHHIQII"
ENC_BASIS_KTX2 = 5

PROBE_CPP = r"""
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>

#include "basisu_transcoder.h"

static double CalcBlockRatio(const std::uint8_t *rgba, std::uint32_t w, std::uint32_t h) {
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
  return (intMean > 1e-4) ? (bndMean / intMean) : 1.0;
}

int main(int argc, char **argv) {
  if (argc < 3) return 1;
  const std::string mode = argv[1];
  basist::basisu_transcoder_init();
  std::vector<std::uint8_t> comp, rgba;

  if (mode == "file_blk") {
    for (int i = 2; i < argc; ++i) {
      std::ifstream in(argv[i], std::ios::binary | std::ios::ate);
      if (!in) continue;
      const std::streamsize sz = in.tellg();
      comp.resize(static_cast<std::size_t>(sz));
      in.seekg(0, std::ios::beg);
      if (!in.read(reinterpret_cast<char *>(comp.data()), sz)) continue;
      basist::ktx2_transcoder ktx;
      if (!ktx.init(comp.data(), static_cast<std::uint32_t>(comp.size())) || !ktx.start_transcoding()) continue;
      basist::ktx2_image_level_info li{};
      if (ktx.get_levels() == 0 || !ktx.get_image_level_info(li, 0, 0, 0)) continue;
      const std::uint32_t w = li.m_orig_width, h = li.m_orig_height;
      rgba.resize(static_cast<std::size_t>(w) * h * 4u);
      if (!ktx.transcode_image_level(0, 0, 0, rgba.data(), w * h, basist::transcoder_texture_format::cTFRGBA32)) continue;
      std::printf("BLK|%s|%zu|%.3f\n", argv[i], comp.size(), CalcBlockRatio(rgba.data(), w, h));
    }
    return 0;
  }

  if (mode == "orm_audit" && argc >= 4) {
    std::ifstream pak(argv[2], std::ios::binary);
    std::ifstream mf(argv[3]);
    std::string line;
    while (std::getline(mf, line)) {
      std::istringstream iss(line);
      std::uint64_t idx = 0, off = 0, sz = 0;
      if (!(iss >> idx >> off >> sz)) continue;
      comp.resize(static_cast<std::size_t>(sz));
      pak.clear();
      pak.seekg(static_cast<std::streamoff>(off), std::ios::beg);
      if (!pak.read(reinterpret_cast<char *>(comp.data()), static_cast<std::streamsize>(sz))) continue;
      basist::ktx2_transcoder ktx;
      if (!ktx.init(comp.data(), static_cast<std::uint32_t>(comp.size())) || !ktx.start_transcoding()) continue;
      basist::ktx2_image_level_info li{};
      if (ktx.get_levels() == 0 || !ktx.get_image_level_info(li, 0, 0, 0)) continue;
      const std::uint32_t w = li.m_orig_width, h = li.m_orig_height, px = w * h;
      rgba.resize(static_cast<std::size_t>(px) * 4u);
      if (!ktx.transcode_image_level(0, 0, 0, rgba.data(), px, basist::transcoder_texture_format::cTFRGBA32)) continue;
      double sR = 0, sG = 0, sB = 0;
      std::uint64_t metalPx = 0, glossPx = 0;
      for (std::uint32_t p = 0; p < px; ++p) {
        const std::size_t o = static_cast<std::size_t>(p) * 4u;
        sR += rgba[o + 0];
        sG += rgba[o + 1];
        sB += rgba[o + 2];
        if (rgba[o + 2] >= 64) metalPx++;
        if (rgba[o + 1] <= 102) glossPx++; // roughness <= 0.40
      }
      std::printf("ORM|%llu|%.1f|%.1f|%.1f|%.3f|%.3f\n",
                  static_cast<unsigned long long>(idx),
                  sR / px, sG / px, sB / px,
                  static_cast<double>(metalPx) / px,
                  static_cast<double>(glossPx) / px);
    }
    return 0;
  }

  if (mode == "dump_rgb" && argc >= 5) {
    std::ifstream pak(argv[2], std::ios::binary);
    std::ifstream mf(argv[3]);
    const std::string outDir = argv[4];
    std::string line;
    while (std::getline(mf, line)) {
      std::istringstream iss(line);
      std::uint64_t idx = 0, off = 0, sz = 0;
      if (!(iss >> idx >> off >> sz)) continue;
      comp.resize(static_cast<std::size_t>(sz));
      pak.clear();
      pak.seekg(static_cast<std::streamoff>(off), std::ios::beg);
      if (!pak.read(reinterpret_cast<char *>(comp.data()), static_cast<std::streamsize>(sz))) continue;
      basist::ktx2_transcoder ktx;
      if (!ktx.init(comp.data(), static_cast<std::uint32_t>(comp.size())) || !ktx.start_transcoding()) continue;
      basist::ktx2_image_level_info li{};
      if (ktx.get_levels() == 0 || !ktx.get_image_level_info(li, 0, 0, 0)) continue;
      const std::uint32_t w = li.m_orig_width, h = li.m_orig_height, px = w * h;
      rgba.resize(static_cast<std::size_t>(px) * 4u);
      if (!ktx.transcode_image_level(0, 0, 0, rgba.data(), px, basist::transcoder_texture_format::cTFRGBA32)) continue;
      std::vector<std::uint8_t> rgb(static_cast<std::size_t>(px) * 3u);
      for (std::uint32_t p = 0; p < px; ++p) {
        rgb[p * 3 + 0] = rgba[p * 4 + 0];
        rgb[p * 3 + 1] = rgba[p * 4 + 1];
        rgb[p * 3 + 2] = rgba[p * 4 + 2];
      }
      std::ofstream out(outDir + "/" + std::to_string(idx) + ".raw", std::ios::binary);
      const std::uint32_t dims[2] = {w, h};
      out.write(reinterpret_cast<const char *>(dims), sizeof(dims));
      out.write(reinterpret_cast<const char *>(rgb.data()), static_cast<std::streamsize>(rgb.size()));
    }
    return 0;
  }
  return 1;
}
"""


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def print_range(path: Path, start_ln: int, end_ln: int) -> None:
    if not path.is_file():
        print(f"  [missing] {path}")
        return
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for ln in range(max(1, start_ln), min(len(lines), end_ln) + 1):
        print(f"  {ln:4d}: {lines[ln - 1]}")


def show_match(path: Path, pat: str, label: str, before: int = 2, after: int = 24) -> None:
    if not path.is_file():
        return
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for i, ln in enumerate(lines, 1):
        if re.search(pat, ln):
            print(f"\n  --- {label} ({path.name}:{i}) ---")
            print_range(path, i - before, i + after)
            return
    print(f"\n  [not found] {label} in {path.name}")


def load_c4tex(pack: Path) -> list[dict]:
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
                "idx": i, "tex_hash": th, "gx_fmt": gf, "enc": enc,
                "w": w, "h": h, "d_off": d_off, "d_bytes": d_bytes,
            })
        return out


def compile_probe(tmp_dir: Path) -> Path | None:
    cxx = shutil.which("g++") or shutil.which("clang++") or shutil.which("c++")
    basis_lib = next(iter(BUILD_DIR.rglob("libre4_basis_transcoder.a")), None)
    zstd_lib = next(iter(BUILD_DIR.rglob("libre4_zstd.a")), None)
    if not cxx or not basis_lib or not zstd_lib:
        return None
    cpp = tmp_dir / "probe.cpp"
    exe = tmp_dir / "probe"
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


def calc_np_block_ratio(rgb_u8: np.ndarray) -> float:
    a = rgb_u8.astype(np.float32)
    dx = np.abs(a[:, 1:, 0] - a[:, :-1, 0]) + np.abs(a[:, 1:, 1] - a[:, :-1, 1])
    dy = np.abs(a[1:, :, 0] - a[:-1, :, 0]) + np.abs(a[1:, :, 1] - a[:-1, :, 1])
    x_idx = np.arange(dx.shape[1])
    y_idx = np.arange(dy.shape[0])
    xb = (x_idx & 3) == 3
    yb = (y_idx & 3) == 3
    bnd = (dx[:, xb].sum() + dy[yb, :].sum()) / max(1, dx[:, xb].size + dy[yb, :].size)
    inn = (dx[:, ~xb].sum() + dy[~yb, :].sum()) / max(1, dx[:, ~xb].size + dy[~yb, :].size)
    return float(bnd / max(inn, 1e-4))


def main() -> None:
    section("1. FULL BSDF / COMPANION-PBR SHADER BLOCK (gx_gl_shader.cpp:820..1095)")
    print_range(GX_GL_SHADER, 820, 1095)

    section("2. ENGINE pbrMap, coordSize PACKING & BuildPbrEnvMap CALL SITE")
    show_match(GX_VK_CPP, r"pbrMap", "gx_vk.cpp pbrMap selection & s8/s9 binding", 6, 40)
    show_match(GX_VK_CPP, r"BuildPbrEnvMap\(\)", "gx_vk.cpp BuildPbrEnvMap() call site", 8, 12)
    show_match(GX_CORE_CPP, r"GetBsdfLiveConfig\(\)", "gx_core.cpp GetBsdfLiveConfig() uniform packing", 4, 24)

    with tempfile.TemporaryDirectory(prefix="re4_refl_diag_") as tmp_root:
        tmp_dir = Path(tmp_root)
        exe = compile_probe(tmp_dir)
        if not exe:
            print("\n[WARN] Could not compile probe; skipping ORM & UASTC RDO benchmarks.")
            return

        section("3. ORM METALLIC & GLOSSINESS AUDIT (200 SAMPLES OF re4_hd_orm.c4tex)")
        if ORM_PACK.is_file():
            entries = [e for e in load_c4tex(ORM_PACK) if e["enc"] == ENC_BASIS_KTX2 and e["d_bytes"] >= 80]
            step = max(1, len(entries) // 200)
            picked = entries[::step][:200]
            mf = tmp_dir / "orm_mf.txt"
            mf.write_text("\n".join(f"{e['idx']} {e['d_off']} {e['d_bytes']}" for e in picked) + "\n", encoding="utf-8")
            proc = subprocess.run([str(exe), "orm_audit", str(ORM_PACK), str(mf)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            rows = []
            for ln in proc.stdout.decode("utf-8", errors="replace").splitlines():
                p = ln.split("|")
                if p[0] == "ORM" and len(p) >= 7:
                    rows.append((int(p[1]), float(p[2]), float(p[3]), float(p[4]), float(p[5]), float(p[6])))
            if rows:
                arr = np.array(rows, dtype=np.float64)
                n = len(rows)
                has_metal_10 = int(np.sum(arr[:, 4] >= 0.10))
                has_metal_30 = int(np.sum(arr[:, 4] >= 0.30))
                has_gloss_20 = int(np.sum(arr[:, 5] >= 0.20))
                print(f"  Sampled ORM entries         : {n}")
                print(f"  Mean AO / Rough / Metal     : R={arr[:,1].mean():.1f}, G={arr[:,2].mean():.1f}, B={arr[:,3].mean():.1f}")
                print(f"  Textures >=10% metallic px  : {has_metal_10}/{n} ({100.0*has_metal_10/n:.1f}%)")
                print(f"  Textures >=30% metallic px  : {has_metal_30}/{n} ({100.0*has_metal_30/n:.1f}%)")
                print(f"  Textures >=20% glossy(<=.4) : {has_gloss_20}/{n} ({100.0*has_gloss_20/n:.1f}%)")
                top_m = sorted(rows, key=lambda r: r[4], reverse=True)[:8]
                print("  Most metallic sampled entries:")
                for r in top_m:
                    print(f"    idx={r[0]:4d} meanORM=[{r[1]:5.1f},{r[2]:5.1f},{r[3]:5.1f}] metalPx={r[4]*100:5.1f}% glossPx={r[5]*100:5.1f}%")

        section("4. UASTC RDO BENCHMARK ON NORMAL MAPS (WHY blockRatio JUMPED TO 1.746)")
        if DIFF_PACK.is_file() and BASISU_BIN.is_file():
            d_entries = [e for e in load_c4tex(DIFF_PACK) if e["enc"] == ENC_BASIS_KTX2 and e["w"] >= 512 and e["h"] >= 512]
            step = max(1, len(d_entries) // 6)
            chosen = d_entries[::step][:6]
            mf = tmp_dir / "diff6.txt"
            mf.write_text("\n".join(f"{e['idx']} {e['d_off']} {e['d_bytes']}" for e in chosen) + "\n", encoding="utf-8")
            raw_dir = tmp_dir / "raw6"
            raw_dir.mkdir(exist_ok=True)
            subprocess.run([str(exe), "dump_rgb", str(DIFF_PACK), str(mf), str(raw_dir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            raw_pngs = []
            uncomp_ratios = []
            for e in chosen:
                rp = raw_dir / f"{e['idx']}.raw"
                if not rp.is_file():
                    continue
                buf = rp.read_bytes()
                w, h = struct.unpack_from("<II", buf, 0)
                rgb = np.frombuffer(buf, dtype=np.uint8, offset=8).reshape((h, w, 3))
                # Downscale to 512x512 smoothly and generate normal map
                im = Image.fromarray(rgb, mode="RGB").resize((512, 512), Image.Resampling.LANCZOS)
                nrm_u8, _ = generate_pbr_maps(np.asarray(im, dtype=np.uint8), strength=1.5, macro_weight=0.72, denoise=0.018)
                uncomp_ratios.append(calc_np_block_ratio(nrm_u8))
                png_p = tmp_dir / f"nrm_{e['idx']}.png"
                Image.fromarray(nrm_u8, mode="RGB").save(png_p, format="PNG")
                raw_pngs.append(png_p)

            print(f"  Uncompressed PNG normal 4x4 blockRatio (6 textures): median={np.median(uncomp_ratios):.3f}")

            configs = [
                ("uastc NO-RDO (lvl1)", ["-uastc", "-uastc_level", "1"]),
                ("uastc rdo=0.5 (lvl1)", ["-uastc", "-uastc_level", "1", "-uastc_rdo_l", "0.50"]),
                ("uastc rdo=1.0 (lvl1)", ["-uastc", "-uastc_level", "1", "-uastc_rdo_l", "1.00"]),
                ("uastc rdo=3.5 (curr)", ["-uastc", "-uastc_level", "1", "-uastc_rdo_l", "3.50"]),
            ]
            for cname, flags in configs:
                ktx_files = []
                for i, png_p in enumerate(raw_pngs):
                    out_k = tmp_dir / f"{re.sub(r'[^a-zA-Z0-9]', '_', cname)}_{i}.ktx2"
                    cmd = [str(BASISU_BIN), "-ktx2", "-mipmap", "-linear", "-no_multithreading", "-quiet", "-output_file", str(out_k)] + flags + [str(png_p)]
                    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    if proc.returncode == 0 and out_k.is_file():
                        ktx_files.append(str(out_k))
                if not ktx_files:
                    continue
                run = subprocess.run([str(exe), "file_blk"] + ktx_files, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                sizes, ratios = [], []
                for ln in run.stdout.decode("utf-8", errors="replace").splitlines():
                    p = ln.split("|")
                    if p[0] == "BLK" and len(p) >= 4:
                        sizes.append(int(p[2]))
                        ratios.append(float(p[3]))
                if ratios:
                    print(
                        f"  {cname:22s}: median blockRatio={np.median(ratios):.3f} max={np.max(ratios):.3f} | "
                        f"avgSize={np.mean(sizes)/1024:6.1f} KB (est 5916 pack ~ {np.mean(sizes)*5400/(1024**2):.0f} MB)"
                    )


if __name__ == "__main__":
    main()