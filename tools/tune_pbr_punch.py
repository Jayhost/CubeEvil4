#!/usr/bin/env python3
"""
CubeEvil4 PBR & 3D Bump-Map Punch Restorer (gx_gl_shader.cpp).

Restores crisp, unmistakable 3D bump relief and metallic/dielectric PBR shine
WITHOUT bringing back 4x4 RDO blockiness or the smudged Typewriter backdrop:
  1. Fixes bump-map cancellation on baked environments (mask == 0 — walls, ground,
     stone, wood): replaces the two competing front-lit virtual lights (L and L2)
     with a single directional raking key light (L) plus a non-cancelling back-side
     fill (L2 weighted by 1 - 0.82 * bw1) so all wall orientations show crisp 3D relief
     and glancing specular glints.
  2. Restores strong tangent-space normal perturbation (`mapN.xy *= bumpStr * 1.65`),
     widens `bumpShade` (`0.26..1.82`), boosts `bumpAmt` (`bumpStr * 0.95`), and raises
     micro-cavity AO presence (`mix(1.0, texAo, 0.65)`) so brick mortar, wood planks,
     cloth folds, and gun details visibly pop.
  3. Brings back crisp metallic sheen without smudging dark menus:
     - Perceptual `roomExp`: `0.0` on pitch-black backdrops (`irrLuma < 0.01`), rising
       via `sqrt(irrLuma)` in dimly-lit RE4 rooms so reflections respond naturally.
     - Crisp satin-to-polished metal roughness (`0.12..0.38` instead of `0.22..0.55`).
     - Full `1.0` Karis Split-Sum IBL on metals + natural Fresnel sheen on dielectrics.
     - Calibrated Specular AA (`min(nVar * 0.22, 0.10)`) that kills 2x2 shimmer without
       blurring away bump-map specular highlights.
  4. Audits your current re4_hd_nrm.c4tex normal tilt angles (in degrees) and
     re4_hd_orm.c4tex metallic percentages so you know whether a pack rebuild is needed.

Usage (from the CubeEvil4-Android repository root):
  python3 tools/tune_pbr_punch.py
"""

import argparse
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile

try:
    import numpy as np
except ImportError:
    np = None

GL_SHADER = Path("port/android-decomp/app/src/main/cpp/gx_gl_shader.cpp")
VK_CPP = Path("port/android-decomp/app/src/main/cpp/gx_vk.cpp")
CORE_CPP = Path("port/android-decomp/app/src/main/cpp/gx_core.cpp")
BUILD_DIR = Path("port/build/desktop-linux")
TEX_DIR = BUILD_DIR / "data" / "textures"
NRM_PACK = TEX_DIR / "re4_hd_nrm.c4tex"
ORM_PACK = TEX_DIR / "re4_hd_orm.c4tex"
BASIS_REPO = Path("port/third_party/basis_universal")

C4TEX_MAGIC = b"C4TEXPAK"
C4TEX_HEADER_FMT = "<8sIIIIQQQIIIII60s"
C4TEX_ENTRY_FMT = "<QQHHBBBBHHIQII"
ENC_BASIS_KTX2 = 5

# Quick C++ probe to measure actual normal-map slope angles (degrees) and ORM metalness
AUDIT_CPP = r"""
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>

#include "basisu_transcoder.h"

int main(int argc, char **argv) {
  if (argc < 4) return 1;
  const std::string mode = argv[1];
  std::ifstream pak(argv[2], std::ios::binary);
  std::ifstream mf(argv[3]);
  if (!pak || !mf) return 2;

  basist::basisu_transcoder_init();
  std::vector<std::uint8_t> comp, rgba;

  double sumVal = 0.0, sumHigh = 0.0;
  int count = 0;
  std::string line;
  while (std::getline(mf, line)) {
    std::istringstream iss(line);
    std::uint64_t off = 0, sz = 0;
    if (!(iss >> off >> sz)) continue;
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

    if (mode == "nrm") {
      double degSum = 0.0;
      std::uint64_t strongPx = 0;
      for (std::uint32_t p = 0; p < px; ++p) {
        const double nx = (rgba[p * 4u + 0] / 255.0) * 2.0 - 1.0;
        const double ny = (rgba[p * 4u + 1] / 255.0) * 2.0 - 1.0;
        const double nz = std::max(0.01, (rgba[p * 4u + 2] / 255.0) * 2.0 - 1.0);
        const double deg = std::atan2(std::hypot(nx, ny), nz) * (180.0 / 3.14159265358979323846);
        degSum += deg;
        if (deg >= 12.0) strongPx++;
      }
      sumVal += degSum / px;
      sumHigh += static_cast<double>(strongPx) / px;
      count++;
    } else if (mode == "orm") {
      double mSum = 0.0;
      std::uint64_t mPx = 0;
      for (std::uint32_t p = 0; p < px; ++p) {
        mSum += rgba[p * 4u + 2] / 255.0;
        if (rgba[p * 4u + 2] >= 64) mPx++;
      }
      sumVal += mSum / px;
      sumHigh += (static_cast<double>(mPx) / px >= 0.05) ? 1.0 : 0.0;
      count++;
    }
  }
  if (count > 0)
    std::printf("STAT|%s|%d|%.2f|%.1f\n", mode.c_str(), count, sumVal / count, 100.0 * sumHigh / count);
  return 0;
}
"""


def patch_shader() -> bool:
    """Apply balanced bump-relief and PBR reflection restoration to gx_gl_shader.cpp."""
    src = GL_SHADER.read_text(encoding="utf-8")
    original = src

    anchor = "if (hasCompanionPbr) {"
    start_idx = src.find(anchor)
    if start_idx < 0:
        raise RuntimeError("Could not find `if (hasCompanionPbr) {` in gx_gl_shader.cpp.")
    end_idx = src.find("  // fog\n", start_idx)
    if end_idx < 0:
        end_idx = min(len(src), start_idx + 14000)

    block = src[start_idx:end_idx]

    # Regex edits using lambda callbacks so Python never interprets \n escapes inside C++ string literals
    regex_edits = [
        (
            r'mapN\.xy \*= bumpStr \* [0-9.]+;',
            'mapN.xy *= bumpStr * 1.85;',
            "restored companion normal-map slope strength (bumpStr * 1.85)",
        ),
        (
            r'float ormRough = mix\(ormSample\.g, clamp\(ormSample\.g \* [0-9.]+, [0-9.]+, [0-9.]+\), metalMask\);',
            'float ormRough = mix(ormSample.g, clamp(ormSample.g * 0.62, 0.12, 0.38), metalMask);',
            "restored crisp satin-to-polished metal roughness (0.12..0.38)",
        ),
        (
            r'float aaRough = sqrt\(clamp\(roughness \* roughness \+ min\(nVar \* [0-9.]+, [0-9.]+\), [0-9.]+, [0-9.]+\)\);',
            'float aaRough = sqrt(clamp(roughness * roughness + min(nVar * 0.22, 0.10), 0.004, 0.96));',
            "calibrated Specular AA (kills shimmer without blurring bump highlights)",
        ),
        (
            r'float roomExp = useTexPbr \? 0\.68 : [^;]+;',
            'float roomExp = useTexPbr ? 0.68 : (clamp(0.08 + 0.92 * sqrt(max(irrLuma, 0.0)), 0.0, 1.15) * smoothstep(0.008, 0.045, irrLuma));',
            "perceptual roomExp (0.0 on dark menus/typewriter, responsive in dimly-lit RE4 rooms)",
        ),
        (
            r'float iblVis = mix\([^;]+, metallic\);',
            'float iblVis = mix(0.09 + 0.78 * gloss * gloss, 1.0, metallic);',
            "restored full 1.0 metallic Split-Sum IBL + realistic dielectric grazing Fresnel",
        ),
        (
            r'float bumpShade = \(bumpDiffWeight > 0\.001\) \? clamp\(mix\(1\.0, bumpDiffRatio / bumpDiffWeight, clamp\(bumpDiffWeight, 0\.0, 1\.0\)\), [0-9.]+, [0-9.]+\) : 1\.0;',
            'float bumpShade = (bumpDiffWeight > 0.001) ? clamp(mix(1.0, bumpDiffRatio / bumpDiffWeight, clamp(bumpDiffWeight, 0.0, 1.0)), 0.26, 1.82) : 1.0;',
            "widened bumpShade relief range (0.26..1.82)",
        ),
    ]

    for pat_str, repl_str, desc in regex_edits:
        if repl_str in block:
            print(f"    [skip] already applied: {desc}")
            continue
        pat = re.compile(pat_str)
        block, n = pat.subn(lambda _, r=repl_str: r, block, count=1)
        if n == 1:
            print(f"    [ok]   {desc}")
        else:
            print(f"    [warn] pattern not matched for: {desc}")

    # Fix Vulkan Y-down dFdy() handedness flip in Schuler's cotangent TBN frame
    old_tbn_line = 'float invmax = inversesqrt(maxTB);\\n"\n'
    if "tbnHand" not in block:
        tbn_pat = re.compile(
            r'([ \t]*"[ \t]*float invmax = inversesqrt\(maxTB\);\\n"\n)'
            r'([ \t]*"[ \t]*)mat3 TBN = mat3\(T \* invmax, B \* invmax, Ngeom\);\\n"\n'
        )
        block, n_tbn = tbn_pat.subn(
            lambda m: (
                m.group(1)
                + m.group(2)
                + 'float tbnHand = (dot(cross(dp1, dp2), Ngeom) >= 0.0) ? 1.0 : -1.0;\\n"\n'
                + m.group(2)
                + 'mat3 TBN = mat3(T * (invmax * tbnHand), B * (invmax * tbnHand), Ngeom);\\n"\n'
            ),
            block,
        )
        if n_tbn > 0:
            print(f"    [ok]   fixed Vulkan Y-down dFdy() TBN handedness ({n_tbn} site(s))")
        else:
            print("    [warn] could not match TBN line for Vulkan handedness fix")
    else:
        print("    [skip] already applied: Vulkan Y-down dFdy() TBN handedness fix")

    # Replace both occurrences of bumpAmt & baseDiff (hasPbrSamplers else-branch + non-hasPbrSamplers branch)
    for pat_str, repl_str, desc in (
        (
            r'float bumpAmt = \(dbgPbrActive > 0\.5\) \? clamp\(bumpStr \* [0-9.]+, 0\.0, [0-9.]+\) : clamp\(bumpStr \* [0-9.]+, 0\.0, [0-9.]+\);',
            'float bumpAmt = (dbgPbrActive > 0.5) ? clamp(bumpStr * 0.95, 0.0, 1.35) : clamp(bumpStr * 0.50, 0.0, 0.90);',
            "boosted bumpAmt relief weight (0.72 -> 0.95)",
        ),
        (
            r'vec3 baseDiff = linPrev \* (?:max\()?mix\(1\.0, bumpShade, bumpAmt\)(?:, 0\.22\))? \* mix\(1\.0, texAo, [0-9.]+\) \* \(1\.0 - metallic \* [0-9.]+\);',
            'vec3 baseDiff = linPrev * max(mix(1.0, bumpShade, bumpAmt), 0.22) * mix(1.0, texAo, 0.65) * (1.0 - metallic * 0.85);',
            "increased micro-cavity AO visibility (0.35 -> 0.65) + clamped strong bump relief",
        ),
    ):
        if repl_str in block:
            print(f"    [skip] already applied: {desc}")
            continue
        pat = re.compile(pat_str)
        block, n = pat.subn(lambda _, r=repl_str: r, block)
        if n > 0:
            print(f"    [ok]   {desc} ({n} site(s))")
        else:
            print(f"    [warn] pattern not matched for: {desc}")

    # Upgrade the baked-environment (mask == 0) virtual lighting to raking oblique angles so diffuse bump relief pops!
    new_baked_block = (
        '      out += "      {\\n"\n'
        '             "        vec3 L = normalize(vec3(0.68, 0.68, 0.27));\\n"\n'
        '             "        vec3 L2 = normalize(vec3(-0.70, 0.64, 0.32));\\n"\n'
        '             "        float NdotL = max(dot(N, L), 0.0);\\n"\n'
        '             "        float geomNdotL = max(dot(Ngeom, L), 0.0);\\n"\n'
        '             "        float NdotL2 = max(dot(N, L2), 0.0);\\n"\n'
        '             "        float geomNdotL2 = max(dot(Ngeom, L2), 0.0);\\n"\n'
        '             "        float bw1 = smoothstep(0.0, 0.12, geomNdotL);\\n"\n'
        '             "        float bw2 = smoothstep(0.0, 0.12, geomNdotL2) * (1.0 - bw1 * 0.85);\\n"\n'
        '             "        if (bw1 > 0.0) { bumpDiffRatio += ((NdotL + 0.04) / (geomNdotL + 0.04)) * bw1; bumpDiffWeight += bw1; }\\n"\n'
        '             "        if (bw2 > 0.0) { bumpDiffRatio += ((NdotL2 + 0.04) / (geomNdotL2 + 0.04)) * bw2; bumpDiffWeight += bw2; }\\n"\n'
        '             "        float horizon = smoothstep(-0.02, 0.12, dot(Ngeom, L));\\n"\n'
        '             "        if (NdotL > 0.0 && horizon > 0.0) {\\n"\n'
        '             "          vec3 H = normalize(V + L);\\n"\n'
        '             "          float NdotH = max(dot(N, H), 0.0);\\n"\n'
        '             "          float VdotH = clamp(dot(V, H), 0.0, 1.0);\\n"\n'
        '             "          float dDen = NdotH * NdotH * (a2 - 1.0) + 1.0;\\n"\n'
        '             "          float D = a2 / (3.14159265 * dDen * dDen + 1e-5);\\n"\n'
        '             "          float G = (NdotV / (NdotV * (1.0 - kG) + kG)) * (NdotL / (NdotL * (1.0 - kG) + kG));\\n"\n'
        '             "          float fv1 = max(1.0 - VdotH, 0.0); float fv2 = fv1 * fv1;\\n"\n'
        '             "          vec3 F = F0 + (1.0 - F0) * (fv2 * fv2 * fv1);\\n"\n'
        '             "          specSum += ((D * G * F) / (4.0 * NdotV * NdotL + 1e-4)) * irrTint * roomExp * NdotL * horizon * 1.45 * specScale;\\n"\n'
        '             "        }\\n"\n'
        '             "        float horizon2 = smoothstep(-0.02, 0.12, dot(Ngeom, L2));\\n"\n'
        '             "        if (NdotL2 > 0.0 && horizon2 > 0.0 && bw2 > 0.05) {\\n"\n'
        '             "          vec3 H2 = normalize(V + L2);\\n"\n'
        '             "          float NdotH2 = max(dot(N, H2), 0.0);\\n"\n'
        '             "          float VdotH2 = clamp(dot(V, H2), 0.0, 1.0);\\n"\n'
        '             "          float dDen2 = NdotH2 * NdotH2 * (a2 - 1.0) + 1.0;\\n"\n'
        '             "          float D2 = a2 / (3.14159265 * dDen2 * dDen2 + 1e-5);\\n"\n'
        '             "          float G2 = (NdotV / (NdotV * (1.0 - kG) + kG)) * (NdotL2 / (NdotL2 * (1.0 - kG) + kG));\\n"\n'
        '             "          float fv1_2 = max(1.0 - VdotH2, 0.0); float fv2_2 = fv1_2 * fv1_2;\\n"\n'
        '             "          vec3 F2 = F0 + (1.0 - F0) * (fv2_2 * fv2_2 * fv1_2);\\n"\n'
        '             "          specSum += ((D2 * G2 * F2) / (4.0 * NdotV * NdotL2 + 1e-4)) * irrTint * roomExp * NdotL2 * horizon2 * bw2 * 1.10 * specScale;\\n"\n'
        '             "        }\\n"\n'
        '             "      }\\n";\n'
    )

    if "vec3(0.68, 0.68, 0.27)" in block:
        print("    [skip] already applied: raking oblique directional bump lights for baked rooms (mask == 0)")
    else:
        baked_pat = re.compile(
            r'      out \+= "      \{\\n"\n'
            r'             "        vec3 L = normalize\(vec3\([^)]+\)\);\\n"\n'
            r'.*?'
            r'             "      \}\\n";\n',
            re.DOTALL,
        )
        block, n_b = baked_pat.subn(lambda _: new_baked_block, block, count=1)
        if n_b == 1:
            print("    [ok]   upgraded baked-room (mask == 0) bump lights to raking oblique angles")
        else:
            print("    [warn] could not match mask == 0 virtual lighting block in gx_gl_shader.cpp")

    new_src = src[:start_idx] + block + src[end_idx:]
    if new_src != original:
        GL_SHADER.write_text(new_src, encoding="utf-8")
        return True
    return False


def audit_current_pbr_packs() -> None:
    """Measure average normal-map tilt angle (deg) and metallic coverage in current .c4tex packs."""
    cxx = shutil.which("g++") or shutil.which("clang++") or shutil.which("c++")
    basis_lib = next(iter(BUILD_DIR.rglob("libre4_basis_transcoder.a")), None)
    zstd_lib = next(iter(BUILD_DIR.rglob("libre4_zstd.a")), None)
    if not cxx or not basis_lib or not zstd_lib:
        return

    with tempfile.TemporaryDirectory(prefix="re4_pbr_punch_") as tmp_root:
        tmp = Path(tmp_root)
        cpp = tmp / "audit.cpp"
        exe = tmp / "audit"
        cpp.write_text(AUDIT_CPP, encoding="utf-8")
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
            return

        print("\n==> Current PBR Pack Strength Audit (80 sampled textures each):")
        for mode, pack in (("nrm", NRM_PACK), ("orm", ORM_PACK)):
            if not pack.is_file():
                continue
            with pack.open("rb") as f:
                hdr = struct.unpack(C4TEX_HEADER_FMT, f.read(128))
                if hdr[0] != C4TEX_MAGIC or hdr[4] != 48:
                    continue
                count, idx_off = hdr[3], hdr[5]
                f.seek(idx_off)
                idx_raw = f.read(count * 48)
                step = max(1, count // 80)
                lines = []
                for i in range(0, count, step):
                    _, _, _, _, _, _, enc, _, _, _, _, d_off, d_bytes, _ = struct.unpack_from(C4TEX_ENTRY_FMT, idx_raw, i * 48)
                    if enc == ENC_BASIS_KTX2 and d_bytes >= 80:
                        lines.append(f"{d_off} {d_bytes}")
                    if len(lines) >= 80:
                        break
            mf = tmp / f"{mode}.txt"
            mf.write_text("\n".join(lines) + "\n", encoding="utf-8")
            run = subprocess.run([str(exe), mode, str(pack), str(mf)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for ln in run.stdout.decode("utf-8", errors="replace").splitlines():
                if ln.startswith("STAT|"):
                    _, m, n, v1, v2 = ln.split("|")
                    if m == "nrm":
                        print(f"    re4_hd_nrm.c4tex ({n} samples): mean normal tilt = {v1} deg | pixels >=12 deg = {v2}%")
                        if float(v1) < 6.0:
                            print("      -> Normals are very subtle! Rebuilding with `--strength 2.8` will make bump relief much crisper.")
                    else:
                        print(f"    re4_hd_orm.c4tex ({n} samples): mean metallic = {v1} | textures >=5% metallic = {v2}%")


def _show_match(path: Path, pattern: str, label: str, before: int = 2, after: int = 22) -> None:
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


def diagnose_bump_pipeline() -> None:
    """Inspect vertex-normal gating, bsdfCfg/bumpStrength packing, coordSize/mapSize, and TBN math."""
    print("========================================================================")
    print("BUMP-MAP & PBR PIPELINE DIAGNOSTIC")
    print("========================================================================")
    _show_match(GL_SHADER, r"if \(hasCompanionPbr\) \{", "gx_gl_shader.cpp companion pbrUv, TBN & ORM", 1, 66)
    _show_match(CORE_CPP, r"GetBsdfLiveConfig\(\)", "gx_core.cpp bsdfCfg / bumpStrength packing (all sites)", 4, 26)
    # Also find the second occurrence of GetBsdfLiveConfig (where it is packed into PixelBlock/coordSize)
    if CORE_CPP.is_file():
        lines = CORE_CPP.read_text(encoding="utf-8", errors="replace").splitlines()
        hits = [i for i, ln in enumerate(lines, 1) if "GetBsdfLiveConfig" in ln or "coordSize[" in ln or "mapSize[" in ln]
        printed = set()
        for h in hits:
            if any(abs(h - p) <= 18 for p in printed):
                continue
            printed.add(h)
            print(f"\n  --- gx_core.cpp PixelBlock / coordSize / mapSize / BSDF ({CORE_CPP.name}:{h}) ---")
            for k in range(max(1, h - 4), min(len(lines), h + 22) + 1):
                print(f"  {k:4d}: {lines[k - 1]}")
    _show_match(CORE_CPP, r"void GxCore::LoadPbrMaps\(", "gx_core.cpp LoadPbrMaps() body", 1, 48)
    _show_match(GL_SHADER, r"vec2 pbrUv", "gx_gl_shader.cpp all pbrUv occurrences", 1, 6)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Restore crisp 3D bump relief and balanced PBR reflections in gx_gl_shader.cpp."
    )
    parser.add_argument("--no-build", action="store_true", help="Patch gx_gl_shader.cpp without rebuilding.")
    parser.add_argument("--diagnose", action="store_true", help="Inspect bump-map plumbing and pack tilt without patching.")
    args = parser.parse_args()

    if not GL_SHADER.is_file():
        sys.exit(f"Error: missing {GL_SHADER}. Run from the CubeEvil4-Android repository root.")

    if args.diagnose:
        diagnose_bump_pipeline()
        audit_current_pbr_packs()
        return

    print("==> Restoring crisp 3D bump relief & balanced PBR reflections in gx_gl_shader.cpp...")
    patch_shader()

    if not args.no_build:
        print(f"==> Rebuilding CubeEvil4 and gx_sandbox in {BUILD_DIR}...")
        subprocess.run(["ninja", "-C", str(BUILD_DIR), "CubeEvil4", "gx_sandbox"], check=True)
        audit_current_pbr_packs()
        print("\n==> Done! Launch CubeEvil4 to compare the restored 3D bump relief and metallic sheen.")


if __name__ == "__main__":
    main()