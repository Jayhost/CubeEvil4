#!/usr/bin/env python3
"""
CubeEvil4 Lost-Alpha & Black-Texture Pinpointer (GameCube Native vs re4_hd.c4tex).

Uses CubeEvil4's built-in RE4_TEX_PACK_DUMP hook to capture the GameCube's original
native RGBA8 textures as they render on screen (e.g. Treasure Examine menu or boulder
push area), then compares every single one pixel-for-pixel against its replacement
inside re4_hd.c4tex.

What this reveals immediately:
  1. Global KTX2 alpha audit across all 5,403 unique payloads in re4_hd.c4tex
     (how many actually carry an alpha channel vs opaque RGB-only).
  2. Exact list of screen textures where the GameCube original has transparency
     (alpha < 128) while re4_hd.c4tex is opaque (alpha > 200) -> guaranteed solid
     black rectangles blocking treasures, dust clouds, glass, and overlays!
  3. Exact list of textures where re4_hd.c4tex is drastically darker/black or has
     mismatched alpha compared to the GameCube original.
  4. Side-by-side contact sheet (/tmp/re4_black_check/gc_vs_hd_mismatches.png) with
     Left = GameCube Native and Right = re4_hd.c4tex over a magenta checkerboard.

Usage (from the CubeEvil4-Android repository root):
  # Launch CubeEvil4, open Treasure Examine (with the black block), then close it:
  python3 tools/inspect_treasure_black.py

  # Or simultaneously test if RE4_BASIS_RGBA=1 changes the black block on the treasure:
  python3 tools/inspect_treasure_black.py --rgba

  # Re-analyze an existing /tmp/re4_gc_dump without relaunching the game:
  python3 tools/inspect_treasure_black.py --compare-only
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

try:
    import numpy as np
    from PIL import Image, ImageDraw
except ImportError as exc:
    sys.exit(f"Missing Python dependency ({exc}). Install with: pip install numpy pillow")

BUILD_DIR = Path("port/build/desktop-linux")
GAME_BIN = BUILD_DIR / "CubeEvil4"
DIFF_PACK = BUILD_DIR / "data" / "textures" / "re4_hd.c4tex"
BASIS_REPO = Path("port/third_party/basis_universal")
DEFAULT_DUMP_DIR = Path("/tmp/re4_gc_dump")
OUT_SHEET = Path("/tmp/re4_black_check/gc_vs_hd_mismatches.png")

C4TEX_MAGIC = b"C4TEXPAK"
C4TEX_HEADER_FMT = "<8sIIIIQQQIIIII60s"
C4TEX_ENTRY_FMT = "<QQHHBBBBHHIQII"
ENC_BASIS_KTX2 = 5
FLAG_MIP_NAME = 1 << 0
FLAG_TLUT = 1 << 1
FLAG_TLUT_ANY = 1 << 2

GX_FMT_NAMES = {
    0: "I4", 1: "I8", 2: "IA4", 3: "IA8",
    4: "RGB565", 5: "RGB5A3", 6: "RGBA8",
    8: "C4", 9: "C8", 10: "C14X2", 14: "CMPR",
}

HELPER_CPP = r"""
#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>

#include "basisu_transcoder.h"

int main(int argc, char **argv) {
  if (argc < 4) return 1;
  const std::string mode = argv[1];  // "alpha_audit" or "dump"
  std::ifstream pak(argv[2], std::ios::binary);
  std::ifstream mf(argv[3]);
  if (!pak || !mf) return 2;
  const std::string outDir = (argc >= 5) ? argv[4] : "";

  basist::basisu_transcoder_init();
  std::vector<std::uint8_t> comp, rgba;

  std::string line;
  if (mode == "alpha_audit") {
    std::uint64_t total = 0, hasAlpha = 0, noAlpha = 0, errs = 0;
    while (std::getline(mf, line)) {
      if (line.empty()) continue;
      std::istringstream iss(line);
      std::uint64_t idx = 0, off = 0, sz = 0;
      if (!(iss >> idx >> off >> sz)) continue;
      total++;
      comp.resize(static_cast<std::size_t>(sz));
      pak.clear();
      pak.seekg(static_cast<std::streamoff>(off), std::ios::beg);
      if (!pak.read(reinterpret_cast<char *>(comp.data()), static_cast<std::streamsize>(sz))) {
        errs++;
        continue;
      }
      basist::ktx2_transcoder ktx;
      if (!ktx.init(comp.data(), static_cast<std::uint32_t>(comp.size()))) {
        errs++;
        continue;
      }
      if (ktx.get_has_alpha()) hasAlpha++;
      else noAlpha++;
    }
    std::printf("AUDIT|%llu|%llu|%llu|%llu\n",
                static_cast<unsigned long long>(total),
                static_cast<unsigned long long>(hasAlpha),
                static_cast<unsigned long long>(noAlpha),
                static_cast<unsigned long long>(errs));
    return 0;
  }

  while (std::getline(mf, line)) {
    if (line.empty()) continue;
    std::istringstream iss(line);
    std::uint64_t idx = 0, off = 0, sz = 0;
    if (!(iss >> idx >> off >> sz)) continue;

    comp.resize(static_cast<std::size_t>(sz));
    pak.clear();
    pak.seekg(static_cast<std::streamoff>(off), std::ios::beg);
    if (!pak.read(reinterpret_cast<char *>(comp.data()), static_cast<std::streamsize>(sz))) {
      std::printf("ERR|%llu|READ\n", static_cast<unsigned long long>(idx));
      continue;
    }

    basist::ktx2_transcoder ktx;
    if (!ktx.init(comp.data(), static_cast<std::uint32_t>(comp.size())) || !ktx.start_transcoding()) {
      std::printf("ERR|%llu|INIT\n", static_cast<unsigned long long>(idx));
      continue;
    }
    const std::uint32_t hasA = ktx.get_has_alpha() ? 1u : 0u;
    basist::ktx2_image_level_info li{};
    if (ktx.get_levels() == 0 || !ktx.get_image_level_info(li, 0, 0, 0)) {
      std::printf("ERR|%llu|INFO\n", static_cast<unsigned long long>(idx));
      continue;
    }
    const std::uint32_t w = std::max(1u, li.m_orig_width);
    const std::uint32_t h = std::max(1u, li.m_orig_height);
    const std::uint32_t pixels = w * h;
    rgba.resize(static_cast<std::size_t>(pixels) * 4u);
    if (!ktx.transcode_image_level(0, 0, 0, rgba.data(), pixels, basist::transcoder_texture_format::cTFRGBA32)) {
      std::printf("ERR|%llu|RGBA\n", static_cast<unsigned long long>(idx));
      continue;
    }
    const std::string outP = outDir + "/" + std::to_string(idx) + ".rgba";
    std::ofstream out(outP, std::ios::binary);
    const std::uint32_t hdr[3] = {w, h, hasA};
    if (out && out.write(reinterpret_cast<const char *>(hdr), sizeof(hdr)) &&
        out.write(reinterpret_cast<const char *>(rgba.data()), static_cast<std::streamsize>(rgba.size()))) {
      std::printf("OK|%llu|%u|%u|%u\n", static_cast<unsigned long long>(idx), w, h, hasA);
    }
  }
  return 0;
}
"""


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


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
            sys.exit(f"Invalid .c4tex header in {pack}")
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


def compile_helper(tmp_dir: Path) -> Path:
    cxx = shutil.which("g++") or shutil.which("clang++") or shutil.which("c++")
    if not cxx:
        sys.exit("Error: no C++ compiler found.")
    basis_lib = next(iter(BUILD_DIR.rglob("libre4_basis_transcoder.a")), None)
    zstd_lib = next(iter(BUILD_DIR.rglob("libre4_zstd.a")), None)
    if not basis_lib or not zstd_lib:
        sys.exit(f"Error: missing static libs in {BUILD_DIR}.")
    cpp = tmp_dir / "helper.cpp"
    exe = tmp_dir / "helper"
    cpp.write_text(HELPER_CPP, encoding="utf-8")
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
        sys.exit(f"Failed compiling helper:\n{proc.stderr.decode('utf-8', errors='replace')}")
    return exe


def composite_checker(im_rgba: Image.Image, size: tuple[int, int]) -> Image.Image:
    w, h = size
    im = im_rgba.resize((w, h), Image.Resampling.BILINEAR)
    bg = Image.new("RGBA", (w, h), (220, 40, 220, 255))
    draw = ImageDraw.Draw(bg)
    for y in range(0, h, 14):
        for x in range(0, w, 14):
            if ((x // 14) + (y // 14)) & 1:
                draw.rectangle([x, y, x + 13, y + 13], fill=(95, 20, 95, 255))
    return Image.alpha_composite(bg, im).convert("RGB")


def save_mismatch_sheet(records: list[dict], out_path: Path) -> None:
    if not records:
        return
    tile = 180
    gap = 6
    label_h = 30
    pair_w = tile * 2 + gap
    cols = 2
    cards = []
    for rec in records[:12]:
        left = composite_checker(rec["gc_img"], (tile, tile))
        right = composite_checker(rec["hd_img"], (tile, tile))
        card = Image.new("RGB", (pair_w, tile + label_h), (20, 20, 20))
        card.paste(left, (0, label_h))
        card.paste(right, (tile + gap, label_h))
        d = ImageDraw.Draw(card)
        fn = GX_FMT_NAMES.get(rec["gx_fmt"], str(rec["gx_fmt"]))
        d.text(
            (4, 2),
            f"GC NATIVE ({fn} {rec['orig_w']}x{rec['orig_h']}) minA={rec['gc_minA']} trans={rec['gc_trans']*100:.0f}%",
            fill=(140, 255, 160),
        )
        d.text(
            (4, 15),
            f"HD #{rec['idx']} hasA={rec['hd_hasA']} minA={rec['hd_minA']} lostA={rec['lost_alpha']*100:.0f}% aMAE={rec['alpha_mae']:.0f}",
            fill=(255, 180, 110),
        )
        cards.append(card)

    rows = (len(cards) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * (pair_w + 8) + 8, rows * (tile + label_h + 8) + 8), (8, 8, 8))
    for i, c in enumerate(cards):
        x = 8 + (i % cols) * (pair_w + 8)
        y = 8 + (i // cols) * (tile + label_h + 8)
        sheet.paste(c, (x, y))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG")
    print(f"\n  Saved GC-Native vs HD mismatch sheet -> {out_path}")
    print("    (Left = GameCube Native, Right = re4_hd.c4tex | Magenta checker = transparent!)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Capture & compare GameCube native RGBA vs re4_hd.c4tex.")
    parser.add_argument("--dump-dir", default=str(DEFAULT_DUMP_DIR), help="Folder for RE4_TEX_PACK_DUMP capture")
    parser.add_argument("--compare-only", action="store_true", help="Skip launching game; analyze existing dump dir")
    parser.add_argument("--rgba", action="store_true", help="Also set RE4_BASIS_RGBA=1 during capture")
    args = parser.parse_args()

    if not DIFF_PACK.is_file():
        sys.exit(f"Error: missing {DIFF_PACK}")

    all_entries = load_c4tex(DIFF_PACK)
    by_hash_wh: dict[tuple[int, int, int], list[dict]] = {}
    for e in all_entries:
        by_hash_wh.setdefault((e["tex_hash"], e["orig_w"], e["orig_h"]), []).append(e)

    with tempfile.TemporaryDirectory(prefix="re4_alpha_cmp_") as tmp_root:
        tmp_dir = Path(tmp_root)
        exe = compile_helper(tmp_dir)

        section("1. GLOBAL ALPHA CHANNEL AUDIT OF re4_hd.c4tex (ALL 5,916 ENTRIES)")
        uniq_map: dict[tuple[int, int], dict] = {}
        for e in all_entries:
            if e["enc"] == ENC_BASIS_KTX2 and e["d_bytes"] >= 80:
                uniq_map.setdefault((e["d_off"], e["d_bytes"]), e)
        mf_audit = tmp_dir / "audit_mf.txt"
        mf_audit.write_text(
            "\n".join(f"{e['idx']} {e['d_off']} {e['d_bytes']}" for e in uniq_map.values()) + "\n",
            encoding="utf-8",
        )
        proc = subprocess.run([str(exe), "alpha_audit", str(DIFF_PACK), str(mf_audit)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for ln in proc.stdout.decode("utf-8", errors="replace").splitlines():
            if ln.startswith("AUDIT|"):
                _, tot, has_a, no_a, errs = ln.split("|")
                pct_a = 100.0 * int(has_a) / max(1, int(tot))
                print(
                    f"  Unique KTX2 blobs : {tot} (covering {len(all_entries)} entries) | errors={errs}\n"
                    f"  KTX2 WITH alpha   : {has_a} ({pct_a:.1f}%)\n"
                    f"  KTX2 OPAQUE only  : {no_a} ({100.0 - pct_a:.1f}%)"
                )

        dump_dir = Path(args.dump_dir)
        if not args.compare_only:
            if not GAME_BIN.is_file():
                sys.exit(f"Error: game binary not found at {GAME_BIN}")
            if dump_dir.exists():
                shutil.rmtree(dump_dir)
            dump_dir.mkdir(parents=True, exist_ok=True)
            section("2. CAPTURING ON-SCREEN GAMECUBE TEXTURES (RE4_TEX_PACK_DUMP)")
            print("  Launching CubeEvil4...")
            print("  -> Load your save, open the Treasure Examine menu (where the black block appears),")
            print("     optionally walk to the boulder area, then close the game!")
            if args.rgba:
                print("  -> RE4_BASIS_RGBA=1 is ON: note whether the black block disappears or stays!")
            env = os.environ.copy()
            env["RE4_TEX_PACK_DUMP"] = str(dump_dir)
            if args.rgba:
                env["RE4_BASIS_RGBA"] = "1"
            try:
                subprocess.run([str(GAME_BIN)], env=env)
            except KeyboardInterrupt:
                pass

        if not dump_dir.is_dir():
            sys.exit(f"Error: dump directory does not exist: {dump_dir}")

        gc_files = sorted(dump_dir.glob("*.rgba"))
        section(f"3. PIXEL-BY-PIXEL COMPARISON: {len(gc_files)} CAPTURED TEXTURES (GC NATIVE vs re4_hd.c4tex)")
        if not gc_files:
            print("  No .rgba files were dumped! Make sure the HD texture pack is enabled in CubeEvil4.")
            return

        # Match dumped files (<16hex>_<w>x<h>.rgba) to entries in re4_hd.c4tex
        fname_re = re.compile(r"^([0-9a-fA-F]{16})_(\d+)x(\d+)\.rgba$")
        matched_pairs: list[tuple[Path, int, int, dict]] = []
        to_dump_entries: dict[int, dict] = {}
        for p in gc_files:
            m = fname_re.match(p.name)
            if not m:
                continue
            th = int(m.group(1), 16)
            ow, oh = int(m.group(2)), int(m.group(3))
            cands = by_hash_wh.get((th, ow, oh), [])
            for e in cands:
                if e["enc"] == ENC_BASIS_KTX2 and e["d_bytes"] >= 80:
                    matched_pairs.append((p, ow, oh, e))
                    to_dump_entries[e["idx"]] = e

        hd_dir = tmp_dir / "hd_dump"
        hd_dir.mkdir(exist_ok=True)
        mf_dump = tmp_dir / "dump_mf.txt"
        mf_dump.write_text(
            "\n".join(f"{e['idx']} {e['d_off']} {e['d_bytes']}" for e in to_dump_entries.values()) + "\n",
            encoding="utf-8",
        )
        subprocess.run([str(exe), "dump", str(DIFF_PACK), str(mf_dump), str(hd_dir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        results = []
        for gc_p, ow, oh, e in matched_pairs:
            gc_raw = gc_p.read_bytes()
            if len(gc_raw) != ow * oh * 4:
                continue
            hd_p = hd_dir / f"{e['idx']}.rgba"
            if not hd_p.is_file():
                continue
            hd_raw = hd_p.read_bytes()
            hw, hh, hd_has_a = struct.unpack_from("<III", hd_raw, 0)
            if len(hd_raw) != 12 + hw * hh * 4:
                continue

            gc_arr = np.frombuffer(gc_raw, dtype=np.uint8).reshape((oh, ow, 4))
            hd_arr = np.frombuffer(hd_raw, dtype=np.uint8, offset=12).reshape((hh, hw, 4))

            gc_img = Image.fromarray(gc_arr, mode="RGBA")
            hd_img = Image.fromarray(hd_arr, mode="RGBA")
            # Resize HD down to GC's exact dimensions for direct pixel-by-pixel alpha & RGB comparison
            hd_cmp = np.asarray(hd_img.resize((ow, oh), Image.Resampling.BILINEAR), dtype=np.int16)
            gc_i16 = gc_arr.astype(np.int16)

            gc_a = gc_i16[..., 3]
            hd_a = hd_cmp[..., 3]
            gc_min_a = int(gc_a.min())
            hd_min_a = int(hd_arr[..., 3].min())
            gc_trans = float(np.mean(gc_a < 245))
            hd_trans = float(np.mean(hd_arr[..., 3] < 245))
            lost_alpha = float(np.mean((gc_a < 128) & (hd_a > 200)))
            alpha_mae = float(np.mean(np.abs(gc_a - hd_a)))
            # Compare RGB on pixels that are visible in GameCube native
            vis = gc_a >= 128
            if np.any(vis):
                gc_rgb_mean = float(np.mean(gc_i16[..., :3][vis]))
                hd_rgb_mean = float(np.mean(hd_cmp[..., :3][vis]))
                rgb_mae = float(np.mean(np.abs(gc_i16[..., :3][vis] - hd_cmp[..., :3][vis])))
            else:
                gc_rgb_mean = float(np.mean(gc_i16[..., :3]))
                hd_rgb_mean = float(np.mean(hd_cmp[..., :3]))
                rgb_mae = float(np.mean(np.abs(gc_i16[..., :3] - hd_cmp[..., :3])))

            results.append({
                "idx": e["idx"], "stem": dolphin_stem(e), "gx_fmt": e["gx_fmt"],
                "orig_w": ow, "orig_h": oh, "hd_w": hw, "hd_h": hh,
                "gc_minA": gc_min_a, "hd_minA": hd_min_a, "hd_hasA": hd_has_a,
                "gc_trans": gc_trans, "hd_trans": hd_trans,
                "lost_alpha": lost_alpha, "alpha_mae": alpha_mae,
                "gc_rgb": gc_rgb_mean, "hd_rgb": hd_rgb_mean, "rgb_mae": rgb_mae,
                "gc_img": gc_img, "hd_img": hd_img,
            })

        lost_alpha_hits = [r for r in results if r["lost_alpha"] >= 0.05]
        alpha_diff_hits = [r for r in results if r["alpha_mae"] >= 20.0]
        black_rep_hits = [r for r in results if r["gc_rgb"] >= 25.0 and r["hd_rgb"] <= 10.0]

        print(f"  Compared matched entries            : {len(results)}")
        print(f"  [!] LOST ALPHA (GC trans -> HD opq) : {len(lost_alpha_hits)}")
        print(f"  [!] LARGE ALPHA DIFF (alphaMAE>=20) : {len(alpha_diff_hits)}")
        print(f"  [!] DARK/BLACK REPLACED             : {len(black_rep_hits)}")

        # Sort most severe mismatches first
        ranked = sorted(
            [r for r in results if r["lost_alpha"] >= 0.02 or r["alpha_mae"] >= 15.0 or (r["gc_rgb"] >= 25.0 and r["hd_rgb"] <= 12.0)],
            key=lambda r: (r["lost_alpha"] * 200.0 + r["alpha_mae"] + max(0.0, r["gc_rgb"] - r["hd_rgb"])),
            reverse=True,
        )
        if ranked:
            print("\n  Top Mismatches (GC Native vs re4_hd.c4tex):")
            for r in ranked[:20]:
                fn = GX_FMT_NAMES.get(r["gx_fmt"], str(r["gx_fmt"]))
                print(
                    f"    idx={r['idx']:4d} {fn:6s} {r['stem']:44s} "
                    f"GC(minA={r['gc_minA']:3d} trans={r['gc_trans']*100:4.0f}% rgb={r['gc_rgb']:5.1f}) -> "
                    f"HD(hasA={r['hd_hasA']} minA={r['hd_minA']:3d} trans={r['hd_trans']*100:4.0f}% rgb={r['hd_rgb']:5.1f}) | "
                    f"lostA={r['lost_alpha']*100:4.0f}% aMAE={r['alpha_mae']:5.1f}"
                )
            save_mismatch_sheet(ranked, OUT_SHEET)
        else:
            print("\n  [OK] Zero alpha or black-replacement mismatches found among captured textures!")
            print("       If the black block STILL appeared during this capture, the issue is in")
            print("       hardware BC7 / PutHd() upload rather than the decoded KTX2 pixels —")
            print("       verify with: python3 tools/inspect_treasure_black.py --rgba")


if __name__ == "__main__":
    main()