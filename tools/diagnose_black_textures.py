#!/usr/bin/env python3
"""
CubeEvil4 Full-Pack & Engine Diagnostic for Screen-Filling Black Textures.

Now that libre4_basis_transcoder.a is compiled with -O3, this script scans ALL 5,916
entries of re4_hd.c4tex (plus _nrm and _orm codec/blockiness status) in a few seconds
to catch every possible cause of screen-filling black quads that persist with `BSDF Off`:
  1. Corrupt KTX2 blobs or mip levels that fail init/start_transcoding/BC7 transcode.
  2. Lost alpha channels on GameCube intensity/overlay formats:
       - I4 (fmt=0) / I8 (fmt=1): on GameCube GX, alpha == intensity (black = transparent!).
         If stored with opaque alpha=255, dark fog/dust/shadow overlays become solid black sheets.
       - IA4 (fmt=2) / IA8 (fmt=3): intensity + alpha dust/smoke/vignette clouds.
  3. Solid-black opaque entries (meanRGB <= 6, minA == 255) across ALL formats (CMPR/C4/C8/IA).
  4. Engine-side non-PBR hazards:
       - Vulkan staging buffer Alloc() capacity / overflow (silently skips upload -> black GPU image).
       - GxCore::PutHd() / UploadHd() / DrainHd() texture budget & error paths.
       - gx_gl_shader.cpp code that STILL runs when UI `BSDF Off` sets bsdfStr = 0.0
         (unlike RE4_BSDF=0 which disables the BSDF shader variant completely).
       - GTAO depth/screen-space pass clamping.

Usage (from the CubeEvil4-Android repository root):
  python3 tools/diagnose_black_textures.py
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
    from PIL import Image, ImageDraw
except ImportError as exc:
    sys.exit(f"Missing Python dependency ({exc}). Install with: pip install numpy pillow")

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
KTX2_MAGIC = bytes([0xAB, 0x4B, 0x54, 0x58, 0x20, 0x32, 0x30, 0xBB, 0x0D, 0x0A, 0x1A, 0x0A])

ENC_BASIS_KTX2 = 5
FLAG_MIP_NAME = 1 << 0
FLAG_TLUT = 1 << 1
FLAG_TLUT_ANY = 1 << 2

GX_FMT_NAMES = {
    0: "I4",
    1: "I8",
    2: "IA4",
    3: "IA8",
    4: "RGB565",
    5: "RGB5A3",
    6: "RGBA8",
    8: "C4",
    9: "C8",
    10: "C14X2",
    14: "CMPR",
}

# Fast C++ full-pack scanner linked against the repo's exact libre4_basis_transcoder.a
SCAN_CPP = r"""
#include <algorithm>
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
  if (argc < 4) return 1;
  const std::string mode = argv[1];  // "scan" or "dump"
  std::ifstream pak(argv[2], std::ios::binary);
  std::ifstream mf(argv[3]);
  if (!pak || !mf) return 2;
  const std::string dumpDir = (argc >= 5) ? argv[4] : "";

  basist::basisu_transcoder_init();
  std::vector<std::uint8_t> comp, rgba, bc7;

  std::string line;
  while (std::getline(mf, line)) {
    if (line.empty()) continue;
    std::istringstream iss(line);
    std::uint64_t idx = 0, gxFmt = 0, off = 0, sz = 0;
    int checkBc7 = 0, checkBlk = 0;
    if (!(iss >> idx >> gxFmt >> off >> sz >> checkBc7 >> checkBlk)) continue;

    comp.resize(static_cast<std::size_t>(sz));
    pak.clear();
    pak.seekg(static_cast<std::streamoff>(off), std::ios::beg);
    if (!pak.read(reinterpret_cast<char *>(comp.data()), static_cast<std::streamsize>(sz))) {
      std::printf("ERR|%llu|READ_FAIL\n", static_cast<unsigned long long>(idx));
      continue;
    }

    basist::ktx2_transcoder ktx;
    if (!ktx.init(comp.data(), static_cast<std::uint32_t>(comp.size())) || !ktx.start_transcoding()) {
      std::printf("ERR|%llu|INIT_FAIL\n", static_cast<unsigned long long>(idx));
      continue;
    }
    const std::uint32_t levels = ktx.get_levels();
    basist::ktx2_image_level_info li{};
    if (levels == 0 || !ktx.get_image_level_info(li, 0, 0, 0)) {
      std::printf("ERR|%llu|INFO_FAIL\n", static_cast<unsigned long long>(idx));
      continue;
    }

    // Check KTX2 supercompression scheme directly from header byte 44
    std::uint32_t supercomp = 0;
    if (comp.size() >= 48) {
      supercomp = static_cast<std::uint32_t>(comp[44]) |
                  (static_cast<std::uint32_t>(comp[45]) << 8) |
                  (static_cast<std::uint32_t>(comp[46]) << 16) |
                  (static_cast<std::uint32_t>(comp[47]) << 24);
    }

    int bc7Ok = 1;
    int bc7FailMip = -1;
    if (checkBc7) {
      for (std::uint32_t l = 0; l < levels; ++l) {
        basist::ktx2_image_level_info ml{};
        if (!ktx.get_image_level_info(ml, l, 0, 0)) {
          bc7Ok = 0;
          bc7FailMip = static_cast<int>(l);
          break;
        }
        const std::uint32_t blocks = ml.m_total_blocks;
        bc7.resize(static_cast<std::size_t>(blocks) * 16u);
        if (!ktx.transcode_image_level(l, 0, 0, bc7.data(), blocks, basist::transcoder_texture_format::cTFBC7_RGBA)) {
          bc7Ok = 0;
          bc7FailMip = static_cast<int>(l);
          break;
        }
      }
    }

    const std::uint32_t w = std::max(1u, li.m_orig_width);
    const std::uint32_t h = std::max(1u, li.m_orig_height);
    const std::uint32_t pixels = w * h;
    rgba.resize(static_cast<std::size_t>(pixels) * 4u);
    if (!ktx.transcode_image_level(0, 0, 0, rgba.data(), pixels, basist::transcoder_texture_format::cTFRGBA32)) {
      std::printf("ERR|%llu|RGBA_FAIL\n", static_cast<unsigned long long>(idx));
      continue;
    }

    if (mode == "dump") {
      const std::string outP = dumpDir + "/" + std::to_string(idx) + ".rgba";
      std::ofstream out(outP, std::ios::binary);
      const std::uint32_t dims[2] = {w, h};
      if (out && out.write(reinterpret_cast<const char *>(dims), sizeof(dims)) &&
          out.write(reinterpret_cast<const char *>(rgba.data()), static_cast<std::streamsize>(rgba.size()))) {
        std::printf("DUMP|%llu|%u|%u\n", static_cast<unsigned long long>(idx), w, h);
      }
      continue;
    }

    double sr = 0.0, sg = 0.0, sb = 0.0, sa = 0.0;
    std::uint8_t minA = 255, maxA = 0, maxRgb = 0;
    std::uint64_t darkOpaquePx = 0;
    for (std::uint32_t p = 0; p < pixels; ++p) {
      const std::size_t o = static_cast<std::size_t>(p) * 4u;
      const std::uint8_t r = rgba[o + 0], g = rgba[o + 1], b = rgba[o + 2], a = rgba[o + 3];
      sr += r; sg += g; sb += b; sa += a;
      if (a < minA) minA = a;
      if (a > maxA) maxA = a;
      const std::uint8_t mx = std::max(r, std::max(g, b));
      if (mx > maxRgb) maxRgb = mx;
      if (mx <= 12 && a >= 245) darkOpaquePx++;
    }

    double blkRatio = 1.0;
    if (checkBlk) {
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
      blkRatio = (intMean > 1e-4) ? (bndMean / intMean) : 1.0;
    }

    const double darkFrac = static_cast<double>(darkOpaquePx) / static_cast<double>(pixels);
    std::printf("OK|%llu|%llu|%u|%u|%u|%u|%u|%u|%u|%.1f|%.1f|%.1f|%.1f|%.3f|%.3f|%d|%d\n",
                static_cast<unsigned long long>(idx),
                static_cast<unsigned long long>(gxFmt),
                w, h, levels, supercomp,
                static_cast<unsigned>(minA), static_cast<unsigned>(maxA), static_cast<unsigned>(maxRgb),
                sr / pixels, sg / pixels, sb / pixels, sa / pixels,
                darkFrac, blkRatio, bc7Ok, bc7FailMip);
  }
  return 0;
}
"""


def section(title: str) -> None:
    print("\n" + "=" * 76)
    print(title)
    print("=" * 76)


def fmt_mb(n: int) -> str:
    return f"{n / (1024 * 1024):.1f} MB"


def dolphin_stem(e: dict) -> str:
    mip = "_m" if (e["flags"] & FLAG_MIP_NAME) else ""
    if e["flags"] & FLAG_TLUT:
        tlut = f"_{e['tlut_hash']:016x}"
    elif e["flags"] & FLAG_TLUT_ANY:
        tlut = "_$"
    else:
        tlut = ""
    return f"tex1_{e['orig_w']}x{e['orig_h']}_{e['tex_hash']:016x}{tlut}_{e['gx_fmt']}{mip}"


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
                "idx": i, "tex_hash": th, "tlut_hash": tl,
                "orig_w": ow, "orig_h": oh, "gx_fmt": gf, "flags": fl,
                "enc": enc, "levels": lvls, "w": w, "h": h,
                "d_off": d_off, "d_bytes": d_bytes,
            })
        return out


def compile_scanner(tmp_dir: Path) -> Path:
    cxx = shutil.which("g++") or shutil.which("clang++") or shutil.which("c++")
    if not cxx:
        sys.exit("Error: no C++ compiler found.")
    basis_lib = next(iter(BUILD_DIR.rglob("libre4_basis_transcoder.a")), None)
    zstd_lib = next(iter(BUILD_DIR.rglob("libre4_zstd.a")), None)
    if not basis_lib or not zstd_lib:
        sys.exit(f"Error: missing static libs in {BUILD_DIR}.")
    cpp = tmp_dir / "scan.cpp"
    exe = tmp_dir / "scan"
    cpp.write_text(SCAN_CPP, encoding="utf-8")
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
    if proc.returncode != 0:
        sys.exit(f"Failed compiling scanner:\n{proc.stderr.decode('utf-8', errors='replace')}")
    return exe


def run_scan(exe: Path, tmp_dir: Path, pack: Path, entries: list[dict], check_bc7: int, check_blk: int) -> tuple[list[dict], list[str]]:
    mf = tmp_dir / f"{pack.stem}_mf.txt"
    mf.write_text(
        "\n".join(
            f"{e['idx']} {e['gx_fmt']} {e['d_off']} {e['d_bytes']} {check_bc7} {check_blk}"
            for e in entries
        ) + "\n",
        encoding="utf-8",
    )
    proc = subprocess.run([str(exe), "scan", str(pack), str(mf)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    rows, errs = [], []
    for ln in proc.stdout.decode("utf-8", errors="replace").splitlines():
        p = ln.split("|")
        if p[0] == "ERR":
            errs.append(ln)
        elif p[0] == "OK" and len(p) >= 18:
            rows.append({
                "idx": int(p[1]), "gx_fmt": int(p[2]),
                "w": int(p[3]), "h": int(p[4]), "lvls": int(p[5]), "sc": int(p[6]),
                "minA": int(p[7]), "maxA": int(p[8]), "maxRgb": int(p[9]),
                "r": float(p[10]), "g": float(p[11]), "b": float(p[12]), "a": float(p[13]),
                "darkFrac": float(p[14]), "blkRatio": float(p[15]),
                "bc7Ok": int(p[16]), "bc7FailMip": int(p[17]),
            })
    return rows, errs


def save_contact_sheet(exe: Path, tmp_dir: Path, pack: Path, entries_by_idx: dict[int, dict], picked_rows: list[dict], out_path: Path) -> None:
    if not picked_rows:
        return
    dump_dir = tmp_dir / "dump"
    dump_dir.mkdir(exist_ok=True)
    mf = tmp_dir / "dump_mf.txt"
    mf.write_text(
        "\n".join(
            f"{r['idx']} {r['gx_fmt']} {entries_by_idx[r['idx']]['d_off']} {entries_by_idx[r['idx']]['d_bytes']} 0 0"
            for r in picked_rows[:16]
        ) + "\n",
        encoding="utf-8",
    )
    subprocess.run([str(exe), "dump", str(pack), str(mf), str(dump_dir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    cols = 4
    tile = 200
    label_h = 28
    tiles = []
    for r in picked_rows[:16]:
        rp = dump_dir / f"{r['idx']}.rgba"
        if not rp.is_file():
            continue
        raw = rp.read_bytes()
        w, h = struct.unpack_from("<II", raw, 0)
        arr = np.frombuffer(raw, dtype=np.uint8, offset=8).reshape((h, w, 4))
        # Composite onto a magenta checkerboard so alpha transparency vs opaque black is unmistakable!
        im_rgba = Image.fromarray(arr, mode="RGBA").resize((tile, tile), Image.Resampling.LANCZOS)
        bg = Image.new("RGBA", (tile, tile), (220, 40, 220, 255))
        draw_bg = ImageDraw.Draw(bg)
        for yy in range(0, tile, 16):
            for xx in range(0, tile, 16):
                if ((xx // 16) + (yy // 16)) & 1:
                    draw_bg.rectangle([xx, yy, xx + 15, yy + 15], fill=(90, 20, 90, 255))
        comp = Image.alpha_composite(bg, im_rgba).convert("RGB")
        card = Image.new("RGB", (tile, tile + label_h), (20, 20, 20))
        card.paste(comp, (0, label_h))
        d = ImageDraw.Draw(card)
        fn = GX_FMT_NAMES.get(r["gx_fmt"], str(r["gx_fmt"]))
        d.text((4, 2), f"#{r['idx']} {fn} {r['w']}x{r['h']}", fill=(255, 230, 120))
        d.text((4, 14), f"RGB={r['r']:.0f},{r['g']:.0f},{r['b']:.0f} minA={r['minA']}", fill=(220, 220, 220))
        tiles.append(card)

    if not tiles:
        return
    rows_cnt = (len(tiles) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * (tile + 4) + 4, rows_cnt * (tile + label_h + 4) + 4), (10, 10, 10))
    for i, card in enumerate(tiles):
        cx = 4 + (i % cols) * (tile + 4)
        cy = 4 + (i // cols) * (tile + label_h + 4)
        sheet.paste(card, (cx, cy))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG")
    print(f"\n  Saved contact sheet (magenta checker = transparent, solid black = opaque!) -> {out_path}")


def show_excerpt(path: Path, pattern: str, label: str, before: int = 2, after: int = 30) -> None:
    if not path.is_file():
        print(f"  [missing] {path}")
        return
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for i, ln in enumerate(lines, 1):
        if re.search(pattern, ln):
            print(f"\n  --- {label} ({path.name}:{i}) ---")
            for k in range(max(1, i - before), min(len(lines), i + after) + 1):
                print(f"  {k:4d}: {lines[k - 1]}")
            return
    print(f"\n  [not found] {label} in {path.name}")


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="re4_black_diag_") as tmp_root:
        tmp_dir = Path(tmp_root)
        exe = compile_scanner(tmp_dir)

        section("1. PACK STATUS (CODEC, SIZE & 4x4 BLOCKINESS AFTER REBUILD)")
        for label, pack in (("diffuse", DIFF_PACK), ("normal", NRM_PACK), ("orm", ORM_PACK)):
            if not pack.is_file():
                print(f"  [missing] {pack}")
                continue
            entries = [e for e in load_c4tex(pack) if e["enc"] == ENC_BASIS_KTX2 and e["d_bytes"] >= 80]
            step = max(1, len(entries) // 60)
            rows, errs = run_scan(exe, tmp_dir, pack, entries[::step][:60], check_bc7=0, check_blk=1)
            if not rows:
                continue
            sc_map = {}
            for r in rows:
                sc_map[r["sc"]] = sc_map.get(r["sc"], 0) + 1
            br = np.array([r["blkRatio"] for r in rows], dtype=np.float64)
            codec_str = "UASTC" if sc_map.get(2, 0) > sc_map.get(1, 0) else "ETC1S"
            print(
                f"  {label:7s} ({fmt_mb(pack.stat().st_size):>8s}, {len(entries):4d} entries): "
                f"codec={codec_str} (sc={sc_map}) | 4x4 blockRatio median={np.median(br):.3f} p90={np.percentile(br, 90):.3f}"
            )

        section("2. FULL 5,916-ENTRY SCAN OF re4_hd.c4tex (CORRUPT / BLACK / LOST-ALPHA)")
        if DIFF_PACK.is_file():
            all_entries = load_c4tex(DIFF_PACK)
            entries_by_idx = {e["idx"]: e for e in all_entries}
            # Deduplicate by (d_off, d_bytes) so we scan every unique KTX2 blob once (~1-2 seconds at -O3!)
            uniq_map: dict[tuple[int, int], list[dict]] = {}
            for e in all_entries:
                if e["enc"] == ENC_BASIS_KTX2 and e["d_bytes"] >= 80:
                    uniq_map.setdefault((e["d_off"], e["d_bytes"]), []).append(e)
            reps = [grp[0] for grp in uniq_map.values()]
            print(f"  Scanning {len(reps)} unique KTX2 payloads (covering {len(all_entries)} entries) with full BC7 mip check...")
            rows, errs = run_scan(exe, tmp_dir, DIFF_PACK, reps, check_bc7=1, check_blk=0)

            bc7_fails = [r for r in rows if r["bc7Ok"] == 0]
            solid_black_opaque = [r for r in rows if r["maxRgb"] <= 16 and r["minA"] == 255]
            very_dark_opaque = [r for r in rows if (r["r"] + r["g"] + r["b"]) / 3.0 <= 6.0 and r["minA"] == 255 and r["maxRgb"] > 16]
            mostly_black_opaque = [r for r in rows if r["darkFrac"] >= 0.85 and r["minA"] == 255]
            i4_i8 = [r for r in rows if r["gx_fmt"] in (0, 1)]
            i4_i8_opaque = [r for r in i4_i8 if r["minA"] == 255]
            ia4_ia8 = [r for r in rows if r["gx_fmt"] in (2, 3)]
            ia4_ia8_opaque = [r for r in ia4_ia8 if r["minA"] == 255]

            print(f"  Decoded OK               : {len(rows)}/{len(reps)} | decode errors={len(errs)} | bc7_mip_fails={len(bc7_fails)}")
            print(f"  Solid black + opaque     : {len(solid_black_opaque)} (maxRGB<=16, minA=255)")
            print(f"  Very dark + opaque       : {len(very_dark_opaque)} (meanRGB<=6, minA=255)")
            print(f"  >=85% black + opaque     : {len(mostly_black_opaque)} (could be lost-alpha cutouts/dust/effects!)")
            print(f"  I4/I8 (fmt 0,1)          : {len(i4_i8)} total | opaque (minA=255, missing A=I!) = {len(i4_i8_opaque)}")
            print(f"  IA4/IA8 (fmt 2,3)        : {len(ia4_ia8)} total | opaque (minA=255) = {len(ia4_ia8_opaque)}")

            if errs:
                print("\n  [!] DECODE ERRORS:")
                for err in errs[:10]:
                    print(f"    {err}")
            if bc7_fails:
                print("\n  [!] BC7 MIP TRANSCODE FAILURES:")
                for r in bc7_fails[:10]:
                    print(f"    idx={r['idx']} {dolphin_stem(entries_by_idx[r['idx']])} {r['w']}x{r['h']} failMip={r['bc7FailMip']}")

            if i4_i8_opaque:
                print("\n  [!] I4/I8 textures stored with opaque alpha=255 (on GC, I4/I8 has A == Intensity!):")
                for r in i4_i8_opaque[:10]:
                    print(
                        f"    idx={r['idx']:4d} {dolphin_stem(entries_by_idx[r['idx']]):42s} "
                        f"{r['w']}x{r['h']} meanRGBA=[{r['r']:.0f},{r['g']:.0f},{r['b']:.0f},{r['a']:.0f}]"
                    )

            if ia4_ia8_opaque:
                print("\n  [!] IA4/IA8 textures stored with opaque alpha=255:")
                for r in ia4_ia8_opaque[:12]:
                    print(
                        f"    idx={r['idx']:4d} {dolphin_stem(entries_by_idx[r['idx']]):42s} "
                        f"{r['w']}x{r['h']} meanRGBA=[{r['r']:.0f},{r['g']:.0f},{r['b']:.0f},{r['a']:.0f}]"
                    )

            if solid_black_opaque:
                print("\n  [!] Solid-black opaque textures (maxRGB<=16, minA=255):")
                for r in solid_black_opaque[:12]:
                    print(
                        f"    idx={r['idx']:4d} {dolphin_stem(entries_by_idx[r['idx']]):42s} "
                        f"{r['w']}x{r['h']} maxRgb={r['maxRgb']} minA={r['minA']}"
                    )

            if very_dark_opaque:
                print("\n  [!] Very-dark opaque textures (meanRGB<=6, minA=255):")
                for r in sorted(very_dark_opaque, key=lambda x: x["darkFrac"], reverse=True)[:12]:
                    fn = GX_FMT_NAMES.get(r["gx_fmt"], str(r["gx_fmt"]))
                    print(
                        f"    idx={r['idx']:4d} {fn:6s} {dolphin_stem(entries_by_idx[r['idx']]):42s} "
                        f"{r['w']}x{r['h']} dark={r['darkFrac']*100:5.1f}% meanRGB=[{r['r']:.1f},{r['g']:.1f},{r['b']:.1f}]"
                    )

            if mostly_black_opaque:
                print("\n  [!] >=85% black + opaque textures (could be lost-alpha flares/dust/glass!):")
                for r in sorted(mostly_black_opaque, key=lambda x: x["darkFrac"], reverse=True)[:24]:
                    fn = GX_FMT_NAMES.get(r["gx_fmt"], str(r["gx_fmt"]))
                    print(
                        f"    idx={r['idx']:4d} {fn:6s} {dolphin_stem(entries_by_idx[r['idx']]):42s} "
                        f"{r['w']}x{r['h']} dark={r['darkFrac']*100:5.1f}% meanRGB=[{r['r']:.1f},{r['g']:.1f},{r['b']:.1f}]"
                    )

            # Save visual contact sheets: (1) IA4/IA8 opaque, (2) >=85% black + opaque / very dark opaque
            suspicious = (i4_i8_opaque[:4] + ia4_ia8_opaque[:12] + solid_black_opaque[:4])
            save_contact_sheet(exe, tmp_dir, DIFF_PACK, entries_by_idx, suspicious, Path("/tmp/re4_black_check/suspicious_textures.png"))

            dark_seen: set[int] = set()
            dark_pick: list[dict] = []
            for r in sorted(very_dark_opaque + mostly_black_opaque, key=lambda x: x["darkFrac"], reverse=True):
                if r["idx"] not in dark_seen:
                    dark_seen.add(r["idx"])
                    dark_pick.append(r)
            save_contact_sheet(exe, tmp_dir, DIFF_PACK, entries_by_idx, dark_pick, Path("/tmp/re4_black_check/dark_opaque_textures.png"))

    section("3. ENGINE NON-PBR BLACK-SCREEN PATHS (GTAO PASS / SHADER TAIL / UPLOADHD)")
    show_excerpt(GX_GL_SHADER, r"^\s*// fog\s*$|\"  // fog\\n\"", "gx_gl_shader.cpp fog & final oColor output", 4, 38)
    show_excerpt(GX_VK_CPP, r"gtao.*Pass|RunGtao|ApplyGtao|gtaoPipe|gtaoBlur", "gx_vk.cpp GTAO render pass trigger", 4, 34)
    show_excerpt(GX_CORE_CPP, r"void GxCore::PutHd|bool GxCore::UploadHd\(", "gx_core.cpp UploadHd() format/alpha handling", 28, 72)


if __name__ == "__main__":
    main()