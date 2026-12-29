#!/usr/bin/env python3
"""
CubeEvil4 Reflection Calibration & Typewriter-Backdrop Fix (gx_gl_shader.cpp).

Fixes four shader-side causes of smudged environment maps (such as the Typewriter
Save/Load screen) and noisy/blocky reflections on walls and faces:
  1. Exact GX UV alignment on s8/s9/s0: scales pbrUv by coordSize[0].xy / mapSize[0].xy
     so scaled UI/backdrop quads and props align 1:1 with GameCube texmap0().
  2. Balanced normal-map slope scale: lowers in-shader mapN.xy multiplier from
     bumpStr * 1.50 -> bumpStr * 0.75 (stops over-tilted normal breakup on walls/faces).
  3. Natural brushed-metal roughness: replaces the aggressive `ormSample.g * 0.60`
     clamped to `0.08..0.36` mirror crush with `mix(ormSample.g, clamp(ormSample.g * 0.85, 0.22, 0.55), metalMask)`.
  4. Zero smudged HDRI on dark backdrops & matte walls:
     - Removes the 0.18 bright floor on `roomExp` in darkness (`smoothstep(0.015, 0.12, irrLuma)`).
     - Lowers dielectric IBL floor (`0.04 + 0.65 * gloss^3`) so matte walls/faces/menus
       stay clean while lit steel/wet surfaces reflect naturally.
     - Strengthens Specular AA (`min(nVar * 0.55, 0.25)`) for smoother low-poly reflections.

Usage (from the CubeEvil4-Android repository root):
  python3 tools/fix_reflections_and_backdrop.py
"""

import argparse
from pathlib import Path
import subprocess
import sys

GL_SHADER = Path("port/android-decomp/app/src/main/cpp/gx_gl_shader.cpp")
BUILD_DIR = Path("port/build/desktop-linux")


def patch_shader() -> bool:
    src = GL_SHADER.read_text(encoding="utf-8")
    original = src

    # Isolate the companion PBR / BSDF section so we never touch unrelated code
    anchor = "if (hasCompanionPbr) {"
    start_idx = src.find(anchor)
    if start_idx < 0:
        raise RuntimeError("Could not find `if (hasCompanionPbr) {` in gx_gl_shader.cpp.")
    end_idx = src.find("  // fog\n", start_idx)
    if end_idx < 0:
        end_idx = min(len(src), start_idx + 12000)

    block = src[start_idx:end_idx]

    edits = [
        (
            '             "      vec2 pbrUv = (abs(vTex0.z) > 1e-6) ? (vTex0.xy / vTex0.z) : vTex0.xy;\\n"\n',
            '             "      vec2 pbrUv = ((abs(vTex0.z) > 1e-6) ? (vTex0.xy / vTex0.z) : vTex0.xy) * (coordSize[0].xy / max(mapSize[0].xy, vec2(1.0)));\\n"\n',
            "aligned companion pbrUv with GX coordSize/mapSize ratio",
        ),
        (
            '             "        mapN.xy *= bumpStr * 1.50;\\n"\n',
            '             "        mapN.xy *= bumpStr * 0.75;\\n"\n',
            "calibrated in-shader normal slope multiplier (1.50 -> 0.75)",
        ),
        (
            '             "        float ormRough = mix(ormSample.g, clamp(ormSample.g * 0.60, 0.08, 0.36), metalMask);\\n"\n',
            '             "        float ormRough = mix(ormSample.g, clamp(ormSample.g * 0.85, 0.22, 0.55), metalMask);\\n"\n',
            "replaced 0.08..0.36 mirror crush with satin/brushed metal roughness",
        ),
        (
            '           "      float aaRough = sqrt(clamp(roughness * roughness + min(nVar * 0.35, 0.18), 0.0025, 0.96));\\n"\n',
            '           "      float aaRough = sqrt(clamp(roughness * roughness + min(nVar * 0.55, 0.25), 0.01, 0.96));\\n"\n',
            "strengthened Valve/Filament Specular AA for smooth curved reflections",
        ),
        (
            '           "      float roomExp = useTexPbr ? 0.68 : clamp(0.18 + irrLuma * 0.78, 0.16, 1.05);\\n"\n',
            '           "      float roomExp = useTexPbr ? 0.68 : (clamp(irrLuma * 0.75, 0.0, 0.90) * smoothstep(0.015, 0.12, irrLuma));\\n"\n',
            "removed 0.18 dark-room HDRI floor (fixes smudged dark backdrops/typewriter screen)",
        ),
        (
            '           "      float iblVis = mix(0.18 + 0.82 * gloss * gloss, 1.0, metallic);\\n"\n',
            '           "      float iblVis = mix(0.04 + 0.65 * gloss * gloss * gloss, 0.85, metallic);\\n"\n',
            "reduced matte dielectric IBL glare (0.18 -> 0.04) while preserving lit metal reflections",
        ),
    ]

    for old_s, new_s, desc in edits:
        if new_s in block:
            print(f"    [skip] already applied: {desc}")
        elif old_s in block:
            block = block.replace(old_s, new_s, 1)
            print(f"    [ok]   {desc}")
        else:
            print(f"    [warn] pattern not matched for: {desc}")

    new_src = src[:start_idx] + block + src[end_idx:]
    if new_src != original:
        GL_SHADER.write_text(new_src, encoding="utf-8")
        return True
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Fix CubeEvil4 reflection calibration and dark-backdrop IBL smudging.")
    parser.add_argument("--no-build", action="store_true", help="Patch gx_gl_shader.cpp without rebuilding.")
    args = parser.parse_args()

    if not GL_SHADER.is_file():
        sys.exit(f"Error: missing {GL_SHADER}. Run from the CubeEvil4-Android repository root.")

    print("==> Patching gx_gl_shader.cpp reflection calibration & dark-backdrop IBL...")
    patch_shader()

    if not args.no_build:
        print(f"==> Rebuilding CubeEvil4 and gx_sandbox in {BUILD_DIR}...")
        subprocess.run(["ninja", "-C", str(BUILD_DIR), "CubeEvil4", "gx_sandbox"], check=True)
        print("==> Rebuild complete!")


if __name__ == "__main__":
    main()