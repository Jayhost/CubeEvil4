#!/usr/bin/env python3
"""
CubeEvil4 Permanent Lost-Alpha Black-Texture Guard (GxCore::UploadHd).

Why black rectangles appear over the Treasure Examine menu, boulder push canyon,
glass reflections, and dust/mist overlays:
  Certain HD replacements inside re4_hd.c4tex (e.g. idx=1159 tex1_160x288_..._9)
  were encoded as opaque RGB-only (KTX2 has_alpha == false, minA == 255) even
  though the GameCube's original native texture is transparent (e.g. 55% alpha=0).
  When RE4 draws that quad over the treasure or across the screen, the opaque
  black pixels block everything behind it.

How this patch fixes EVERY lost-alpha texture across all of Disc 1 & Disc 2:
  Inside GxCore::UploadHd(), right after texPack->Find(k) succeeds:
    1. Checks whether the HD entry actually carries an alpha channel
       (ktx2_transcoder::init() -> get_has_alpha(), cached in O(1) per entry).
    2. For HD entries that DO have alpha (~zero cost), skips the check completely.
    3. For opaque RGB-only HD entries on non-RGB565 GX formats, decodes the tiny
       GameCube native level-0 texture via GxDecodeTexture() and checks if >=0.5%
       of pixels have alpha < 240 (with minA < 220).
    4. If the GameCube original is transparent while the HD replacement is opaque,
       rejects the broken HD entry (returning false) so CubeEvil4 seamlessly renders
       the GameCube's native transparent texture and skips PBR maps on it.

Set RE4_ALLOW_LOST_ALPHA=1 to disable the guard for A/B comparison.

Usage (from the CubeEvil4-Android repository root):
  python3 tools/fix_lost_alpha_and_smooth_pbr.py
"""

import argparse
from pathlib import Path
import subprocess
import sys

GX_CORE_CPP = Path("port/android-decomp/app/src/main/cpp/gx_core.cpp")
BUILD_DIR = Path("port/build/desktop-linux")

GUARD_BLOCK = r'''  if (!e) {
    stats.hdMisses++;
    return false;
  }
  // Lost-alpha guard: if the GameCube native texture has transparency (alpha < 240)
  // while the HD replacement in .c4tex is opaque RGB-only (e.g. KTX2 has_alpha == false
  // or ETC2 RGB), reject the opaque HD replacement so treasure overlays, glass, fog,
  // and boulder dust clouds never render as solid black rectangles.
  // Set RE4_ALLOW_LOST_ALPHA=1 to disable this guard for A/B comparison.
  static const bool allowLostAlpha = [] {
    const char *v = std::getenv("RE4_ALLOW_LOST_ALPHA");
    return v && *v == '1';
  }();
  if (!allowLostAlpha && t.format != 4) {  // GX_TF_RGB565 (4) has no alpha channel
    bool hdHasAlpha = true;
    if (e->encoding == c4tex::kEtc2Rgb) {
      hdHasAlpha = false;
    } else if (e->encoding == c4tex::kBasisKtx2) {
#ifdef RE4_HAS_BASIS_TRANSCODER
      static std::once_flag sAlphaBasisInit;
      std::call_once(sAlphaBasisInit, [] { basist::basisu_transcoder_init(); });
      static const TexPack *sAlphaPack = nullptr;
      static std::unordered_map<const c4tex::Entry *, bool> sEntryHasAlpha;
      if (sAlphaPack != texPack.get()) {
        sAlphaPack = texPack.get();
        sEntryHasAlpha.clear();
      }
      auto ait = sEntryHasAlpha.find(e);
      if (ait != sEntryHasAlpha.end()) {
        hdHasAlpha = ait->second;
      } else {
        std::vector<std::uint8_t> ktxBuf;
        if (texPack->Read(*e, 0, ktxBuf)) {
          basist::ktx2_transcoder kt;
          if (kt.init(ktxBuf.data(), static_cast<std::uint32_t>(ktxBuf.size())))
            hdHasAlpha = kt.get_has_alpha();
        }
        sEntryHasAlpha[e] = hdHasAlpha;
      }
#endif
    }
    if (!hdHasAlpha) {
      std::vector<std::uint8_t> gcRgba;
      GxDecodeTexture(
          data, level0, t.format, t.width, t.height, palette,
          palette ? std::min<unsigned>(GxPaletteEntries(t.format), static_cast<unsigned>(paletteBytes / 2)) : 0,
          (t.tlut >> 10) & 3, gcRgba);
      const std::size_t pxCount = gcRgba.size() / 4u;
      std::size_t transCount = 0;
      std::uint8_t minA = 255;
      for (std::size_t p = 0; p < pxCount; ++p) {
        const std::uint8_t a = gcRgba[p * 4u + 3u];
        if (a < minA)
          minA = a;
        if (a < 240u)
          transCount++;
      }
      if (pxCount > 0 && minA < 220u && transCount * 200u >= pxCount) {
        static unsigned sLostAlphaSkipped = 0;
        if (++sLostAlphaSkipped <= 20 || (sLostAlphaSkipped % 50) == 0) {
          GXLOG("texture pack: skipped lost-alpha HD texture #%u (%ux%u %016llx fmt=%u: GC %.1f%% transparent, HD opaque)",
                sLostAlphaSkipped, t.width, t.height, static_cast<unsigned long long>(k.tex),
                static_cast<unsigned>(t.format),
                100.0 * static_cast<double>(transCount) / static_cast<double>(pxCount));
        }
        if (pbrNrmPack || pbrOrmPack) {
          const std::uint64_t gkey = static_cast<std::uint64_t>(t.keyHi) << 32 | t.keyLo;
          pbrKeyMeta.erase(gkey);
        }
        stats.hdMisses++;
        return false;
      }
    }
  }
'''


def patch_gx_core() -> bool:
    src = GX_CORE_CPP.read_text(encoding="utf-8")
    if "RE4_ALLOW_LOST_ALPHA" in src:
        print("    [skip] gx_core.cpp: lost-alpha guard already present in UploadHd().")
        return False

    fn_idx = src.find("bool GxCore::UploadHd(")
    if fn_idx < 0:
        raise RuntimeError("Could not find `bool GxCore::UploadHd(` in gx_core.cpp.")

    anchor = "  if (!e) {\n    stats.hdMisses++;\n    return false;\n  }\n"
    hit_idx = src.find(anchor, fn_idx)
    if hit_idx < 0 or hit_idx - fn_idx > 6000:
        raise RuntimeError("Could not find `if (!e) { stats.hdMisses++; return false; }` inside UploadHd().")

    new_src = src[:hit_idx] + GUARD_BLOCK + src[hit_idx + len(anchor):]
    GX_CORE_CPP.write_text(new_src, encoding="utf-8")
    print("    [ok]   gx_core.cpp: added automatic lost-alpha HD texture guard in UploadHd().")
    return True


def verify_binary() -> None:
    shell_so = BUILD_DIR / "libCubeEvil4_shell.so"
    if shell_so.is_file():
        ok = b"RE4_ALLOW_LOST_ALPHA" in shell_so.read_bytes()
        print(f"    [verify] {shell_so.name} contains RE4_ALLOW_LOST_ALPHA: {ok}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Patch CubeEvil4 UploadHd() to block lost-alpha opaque black HD textures.")
    parser.add_argument("--no-build", action="store_true", help="Patch gx_core.cpp without running ninja.")
    args = parser.parse_args()

    if not GX_CORE_CPP.is_file():
        sys.exit(f"Error: missing {GX_CORE_CPP}. Run from the CubeEvil4-Android repository root.")

    print("==> Patching GxCore::UploadHd() with automatic lost-alpha protection...")
    patch_gx_core()

    if not args.no_build:
        print(f"==> Rebuilding CubeEvil4 and gx_sandbox in {BUILD_DIR}...")
        subprocess.run(["ninja", "-C", str(BUILD_DIR), "CubeEvil4", "gx_sandbox"], check=True)
        verify_binary()
        print("==> Done! Launch CubeEvil4 and check the Treasure Examine menu and boulder push area.")


if __name__ == "__main__":
    main()