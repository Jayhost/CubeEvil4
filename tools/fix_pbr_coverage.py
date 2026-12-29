#!/usr/bin/env python3
"""
CubeEvil4 PBR Coverage Auditor & Full-Pack Rebuilder.

Why you may see large red areas (including player, guns, or ground) in PBR Active debug mode:
  1. Coverage gap: your re4_hd.c4tex has 5,916 entries while re4_hd_nrm.c4tex and re4_hd_orm.c4tex
     only had 4,406 entries — leaving 1,510 textures (25.5% of the HD pack) completely unmapped.
  2. Inverted ORM metallic heuristic: re4_hd_orm.c4tex was originally generated when re4_hd.c4tex
     still had Red & Blue swapped, so pbr_texgen's cool_bias treated warm wood/stone as cool metal
     and blued steel/gunmetal as warm dielectric.
  3. Alpha / shader gating: the PBR Active debug view (pbrDebug == 2) only paints green when
     (hasCompanionPbr && (nrmSample.a > 0.5 || ormSample.a > 0.5)).

Subcommands:
  audit   : Inspects exact 1:1 key parity across re4_hd / _nrm / _orm, flags missing vs near-miss
            keys (different flags/TLUT), validates KTX2 headers + decoded alpha + all-mip BC7 via
            libre4_basis_transcoder.a, and prints relevant gx_core.cpp / gx_vk.cpp / gx_gl_shader.cpp
            binding checks.
  rebuild : Decodes the now color-corrected re4_hd.c4tex directly in fast C++ batches (zero need
            for deleted data/files or data/pbr_output), generates multi-scale tangent-space normals
            and physically accurate ORM maps via tools/pbr_texgen.py, encodes strictly opaque RGB
            linear Basis Universal KTX2 payloads (alpha=255 guaranteed), and writes 5,916/5,916
            1:1 key-matched re4_hd_nrm.c4tex and re4_hd_orm.c4tex atomically.

Usage (from the CubeEvil4-Android repository root):
  python3 tools/fix_pbr_coverage.py audit
  python3 tools/fix_pbr_coverage.py rebuild --backup
  python3 tools/fix_pbr_coverage.py rebuild --only-missing --backup   # faster top-up only
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib

try:
    import numpy as np
    from PIL import Image
except ImportError as exc:
    sys.exit(f"Missing Python dependency ({exc}). Install with: pip install numpy pillow")

# Import generate_pbr_maps directly from tools/pbr_texgen.py
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
try:
    from pbr_texgen import generate_pbr_maps
except ImportError as exc:
    sys.exit(f"Error: could not import generate_pbr_maps from {SCRIPT_DIR / 'pbr_texgen.py'} ({exc}).")

# ---------------------------------------------------------------------------
# Repository paths & binary layout constants
# ---------------------------------------------------------------------------
BUILD_DIR = Path("port/build/desktop-linux")
TEX_DIR = BUILD_DIR / "data" / "textures"
DEFAULT_DIFF_PACK = TEX_DIR / "re4_hd.c4tex"

BASIS_REPO = Path("port/third_party/basis_universal")
BASISU_BIN = Path("port/build/basis_universal/basisu")

GX_CORE_CPP = Path("port/android-decomp/app/src/main/cpp/gx_core.cpp")
GX_VK_CPP = Path("port/android-decomp/app/src/main/cpp/gx_vk.cpp")
GX_GL_SHADER_CPP = Path("port/android-decomp/app/src/main/cpp/gx_gl_shader.cpp")

C4TEX_MAGIC = b"C4TEXPAK"
C4TEX_HEADER_FMT = "<8sIIIIQQQIIIII60s"  # 128 bytes
C4TEX_ENTRY_FMT = "<QQHHBBBBHHIQII"      # 48 bytes
C4TEX_ALIGN = 16
KTX2_MAGIC = bytes([0xAB, 0x4B, 0x54, 0x58, 0x20, 0x32, 0x30, 0xBB, 0x0D, 0x0A, 0x1A, 0x0A])

FLAG_MIP_NAME = 1 << 0
FLAG_TLUT = 1 << 1
FLAG_TLUT_ANY = 1 << 2
FLAG_ZSTD = 1 << 4
ENC_BASIS_KTX2 = 5

# Known boot misses printed in earlier logs (for quick verification)
LOGGED_MISS_HASHES = (
    0x4120CCF4F07A5B5B,
    0x6F6A19D131A4EB3A,
    0x5B48FC7E475F45AA,
    0x5153CC529BDF4420,
    0x3407C009CDF0A681,
)

# ---------------------------------------------------------------------------
# Fast C++ batch KTX2 reader linked directly against libre4_basis_transcoder.a
# ---------------------------------------------------------------------------
BATCH_CPP = r"""
#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>

#include "basisu_transcoder.h"

int main(int argc, char **argv) {
  if (argc < 4) {
    std::fprintf(stderr, "Usage:\n"
                         "  batch_probe stats <pack.c4tex> <manifest.txt> <check_bc7_0_or_1>\n"
                         "  batch_probe dump  <pack.c4tex> <manifest.txt> <out_dir> <max_side>\n");
    return 1;
  }
  const std::string mode = argv[1];
  const std::string packPath = argv[2];
  const std::string manifestPath = argv[3];

  std::ifstream pak(packPath, std::ios::binary);
  if (!pak) {
    std::fprintf(stderr, "Failed to open pack: %s\n", packPath.c_str());
    return 2;
  }
  std::ifstream mf(manifestPath);
  if (!mf) {
    std::fprintf(stderr, "Failed to open manifest: %s\n", manifestPath.c_str());
    return 2;
  }

  const bool isStats = (mode == "stats");
  const bool checkBc7 = isStats && (std::atoi(argv[4]) != 0);
  const std::string outDir = (!isStats && argc >= 5) ? argv[4] : "";
  const std::uint32_t maxSide = (!isStats && argc >= 6) ? static_cast<std::uint32_t>(std::max(0, std::atoi(argv[5]))) : 0u;

  basist::basisu_transcoder_init();
  std::vector<std::uint8_t> comp;
  std::vector<std::uint8_t> rgba;
  std::vector<std::uint8_t> rgb;
  std::vector<std::uint8_t> bc7;

  std::string line;
  while (std::getline(mf, line)) {
    if (line.empty()) continue;
    std::istringstream iss(line);
    std::uint64_t id = 0, offset = 0, size = 0;
    if (!(iss >> id >> offset >> size)) continue;

    comp.resize(static_cast<std::size_t>(size));
    pak.clear();
    pak.seekg(static_cast<std::streamoff>(offset), std::ios::beg);
    if (!pak.read(reinterpret_cast<char *>(comp.data()), static_cast<std::streamsize>(size))) {
      std::printf("ERR|%llu|READ_FAIL\n", static_cast<unsigned long long>(id));
      continue;
    }

    basist::ktx2_transcoder ktx;
    if (!ktx.init(comp.data(), static_cast<std::uint32_t>(comp.size())) || !ktx.start_transcoding()) {
      std::printf("ERR|%llu|INIT_FAIL\n", static_cast<unsigned long long>(id));
      continue;
    }
    const std::uint32_t levels = ktx.get_levels();
    if (levels == 0) {
      std::printf("ERR|%llu|NO_LEVELS\n", static_cast<unsigned long long>(id));
      continue;
    }

    std::uint32_t useLvl = 0;
    basist::ktx2_image_level_info li{};
    if (!isStats && maxSide > 0) {
      for (std::uint32_t l = 1; l < levels; ++l) {
        basist::ktx2_image_level_info ml{};
        if (!ktx.get_image_level_info(ml, l, 0, 0)) break;
        if (ml.m_orig_width >= 4 && ml.m_orig_height >= 4 &&
            std::max(ml.m_orig_width, ml.m_orig_height) >= maxSide) {
          useLvl = l;
        } else {
          break;
        }
      }
    }
    if (!ktx.get_image_level_info(li, useLvl, 0, 0)) {
      std::printf("ERR|%llu|INFO_FAIL\n", static_cast<unsigned long long>(id));
      continue;
    }

    const std::uint32_t w = std::max(1u, li.m_orig_width);
    const std::uint32_t h = std::max(1u, li.m_orig_height);
    const std::uint32_t pixels = w * h;
    rgba.resize(static_cast<std::size_t>(pixels) * 4u);
    if (!ktx.transcode_image_level(useLvl, 0, 0, rgba.data(), pixels, basist::transcoder_texture_format::cTFRGBA32)) {
      std::printf("ERR|%llu|RGBA_FAIL\n", static_cast<unsigned long long>(id));
      continue;
    }

    if (isStats) {
      double sr = 0.0, sg = 0.0, sb = 0.0, sa = 0.0;
      std::uint8_t minA = 255;
      for (std::uint32_t p = 0; p < pixels; ++p) {
        const std::size_t o = static_cast<std::size_t>(p) * 4u;
        sr += rgba[o + 0];
        sg += rgba[o + 1];
        sb += rgba[o + 2];
        const std::uint8_t a = rgba[o + 3];
        sa += a;
        if (a < minA) minA = a;
      }
      int bc7Ok = 1;
      int failMip = -1;
      if (checkBc7) {
        for (std::uint32_t l = 0; l < levels; ++l) {
          basist::ktx2_image_level_info ml{};
          if (!ktx.get_image_level_info(ml, l, 0, 0)) {
            bc7Ok = 0;
            failMip = static_cast<int>(l);
            break;
          }
          const std::uint32_t blocks = ml.m_total_blocks;
          bc7.resize(static_cast<std::size_t>(blocks) * 16u);
          if (!ktx.transcode_image_level(l, 0, 0, bc7.data(), blocks, basist::transcoder_texture_format::cTFBC7_RGBA)) {
            bc7Ok = 0;
            failMip = static_cast<int>(l);
            break;
          }
        }
      }
      std::printf("OK|%llu|%u|%u|%u|%u|%.2f|%.2f|%.2f|%.2f|%d|%d\n",
                  static_cast<unsigned long long>(id), w, h, levels, static_cast<unsigned>(minA),
                  sr / pixels, sg / pixels, sb / pixels, sa / pixels, bc7Ok, failMip);
    } else {
      rgb.resize(static_cast<std::size_t>(pixels) * 3u);
      for (std::uint32_t p = 0; p < pixels; ++p) {
        const std::size_t s = static_cast<std::size_t>(p) * 4u;
        const std::size_t d = static_cast<std::size_t>(p) * 3u;
        rgb[d + 0] = rgba[s + 0];
        rgb[d + 1] = rgba[s + 1];
        rgb[d + 2] = rgba[s + 2];
      }
      const std::string outPath = outDir + "/" + std::to_string(id) + ".raw";
      std::ofstream out(outPath, std::ios::binary);
      const std::uint32_t dims[2] = {w, h};
      if (!out ||
          !out.write(reinterpret_cast<const char *>(dims), sizeof(dims)) ||
          !out.write(reinterpret_cast<const char *>(rgb.data()), static_cast<std::streamsize>(rgb.size()))) {
        std::printf("ERR|%llu|WRITE_FAIL\n", static_cast<unsigned long long>(id));
        continue;
      }
      std::printf("OK|%llu|%u|%u\n", static_cast<unsigned long long>(id), w, h);
    }
  }
  return 0;
}
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def align_up(n: int, align: int = C4TEX_ALIGN) -> int:
    return (n + align - 1) & ~(align - 1)


def fmt_size(n: int) -> str:
    if n >= 1024**3:
        return f"{n / (1024**3):.2f} GB"
    return f"{n / (1024**2):.1f} MB"


def header(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def entry_key(e: dict) -> tuple[int, int, int, int, int, int]:
    """Canonical TexPack::Find() key: (tex_hash, tlut_hash, orig_w, orig_h, gx_fmt, flags & 7)."""
    return (e["tex_hash"], e["tlut_hash"], e["orig_w"], e["orig_h"], e["gx_fmt"], e["flags"] & 7)


def dolphin_stem(e: dict) -> str:
    mip = "_m" if (e["flags"] & FLAG_MIP_NAME) else ""
    if e["flags"] & FLAG_TLUT:
        tlut = f"_{e['tlut_hash']:016x}"
    elif e["flags"] & FLAG_TLUT_ANY:
        tlut = "_$"
    else:
        tlut = ""
    return f"tex1_{e['orig_w']}x{e['orig_h']}_{e['tex_hash']:016x}{tlut}_{e['gx_fmt']}{mip}"


def load_c4tex_index(pack_path: Path) -> tuple[dict, list[dict], bytes]:
    with pack_path.open("rb") as f:
        raw_hdr = f.read(128)
        if len(raw_hdr) < 128:
            raise RuntimeError(f"{pack_path}: shorter than 128-byte header")
        (
            magic, ver, hdr_sz, count, entry_sz, idx_off, data_off, file_bytes,
            max_side, idx_crc, info_off, info_bytes, hdr_crc, _
        ) = struct.unpack(C4TEX_HEADER_FMT, raw_hdr)
        if magic != C4TEX_MAGIC or entry_sz != 48:
            raise RuntimeError(f"{pack_path}: invalid c4tex header (magic={magic!r}, v={ver})")
        info_data = b""
        if info_bytes:
            f.seek(info_off)
            info_data = f.read(info_bytes)
        f.seek(idx_off)
        idx_raw = f.read(count * 48)
        entries = []
        for i in range(count):
            th, tl, ow, oh, gf, fl, enc, lvls, w, h, crc, d_off, d_bytes, _ = struct.unpack_from(
                C4TEX_ENTRY_FMT, idx_raw, i * 48
            )
            entries.append({
                "idx": i, "tex_hash": th, "tlut_hash": tl,
                "orig_w": ow, "orig_h": oh, "gx_fmt": gf, "flags": fl,
                "enc": enc, "levels": lvls, "w": w, "h": h,
                "crc": crc, "d_off": d_off, "d_bytes": d_bytes,
            })
    hdr = {
        "version": ver, "count": count, "max_side": max_side,
        "file_bytes": file_bytes, "size_disk": pack_path.stat().st_size,
    }
    return hdr, entries, info_data


def compile_batch_probe(tmp_dir: Path) -> Path:
    cxx = shutil.which("g++") or shutil.which("clang++") or shutil.which("c++")
    if not cxx:
        sys.exit("Error: no C++ compiler found (g++/clang++).")
    basis_lib = next(iter(BUILD_DIR.rglob("libre4_basis_transcoder.a")), None)
    zstd_lib = next(iter(BUILD_DIR.rglob("libre4_zstd.a")), None)
    if not basis_lib or not zstd_lib:
        sys.exit(f"Error: missing libre4_basis_transcoder.a / libre4_zstd.a under {BUILD_DIR}.")
    cpp_path = tmp_dir / "batch_probe.cpp"
    bin_path = tmp_dir / "batch_probe"
    cpp_path.write_text(BATCH_CPP, encoding="utf-8")
    cmd = [
        cxx, "-std=c++17", "-O2",
        "-DBASISD_SUPPORT_KTX2=1",
        "-DBASISD_SUPPORT_KTX2_ZSTD=1",
        f"-I{BASIS_REPO / 'transcoder'}",
        str(cpp_path),
        str(basis_lib),
        str(zstd_lib),
        "-pthread", "-lm",
        "-o", str(bin_path),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
        sys.exit(f"Error compiling batch_probe:\n{err}")
    return bin_path


def write_c4tex_v3(
    out_path: Path,
    template_entries: list[dict],
    entry_payloads: list[tuple[bytes, int, int, int]],
    info_text: str,
    backup: bool,
) -> tuple[int, int]:
    """
    Atomically write a deduplicated .c4tex v3 (Basis KTX2) archive preserving template_entries'
    exact sort order and keys. entry_payloads[i] = (ktx2_bytes, width, height, levels).
    """
    if backup and out_path.is_file():
        bak = out_path.with_suffix(".c4tex.bak")
        if not bak.exists():
            shutil.copy2(out_path, bak)
            print(f"    saved backup: {bak.name}")

    info_data = info_text.encode("utf-8")
    unique_blobs: dict[bytes, bytes] = {}
    blob_order: list[bytes] = []
    final_recs = []
    deduped = 0
    max_side_out = 0

    for e, (blob, w, h, lvls) in zip(template_entries, entry_payloads):
        max_side_out = max(max_side_out, w, h)
        dig = hashlib.sha256(blob).digest()
        if dig not in unique_blobs:
            unique_blobs[dig] = blob
            blob_order.append(dig)
        else:
            deduped += 1
        final_recs.append((
            e["tex_hash"], e["tlut_hash"], e["orig_w"], e["orig_h"],
            e["gx_fmt"], e["flags"] & ~FLAG_ZSTD, ENC_BASIS_KTX2, lvls, w, h,
            zlib.crc32(blob) & 0xFFFFFFFF, dig, len(blob),
        ))

    info_off_out = 128
    data_off_out = align_up(info_off_out + len(info_data), C4TEX_ALIGN)
    blob_offsets: dict[bytes, int] = {}
    cur_off = data_off_out
    for dig in blob_order:
        blob_offsets[dig] = cur_off
        cur_off = align_up(cur_off + len(unique_blobs[dig]), C4TEX_ALIGN)

    idx_off_out = cur_off
    idx_buf = bytearray(len(final_recs) * 48)
    for i, rec in enumerate(final_recs):
        th, tl, ow, oh, gf, fl, enc, lvls, w, h, crc, dig, blen = rec
        struct.pack_into(
            C4TEX_ENTRY_FMT, idx_buf, i * 48,
            th, tl, ow, oh, gf, fl, enc, lvls, w, h, crc, blob_offsets[dig], blen, 0,
        )

    idx_crc = zlib.crc32(idx_buf) & 0xFFFFFFFF
    file_bytes_out = idx_off_out + len(idx_buf)
    hdr_first64 = struct.pack(
        "<8sIIIIQQQIIII",
        C4TEX_MAGIC, 3, 128, len(final_recs), 48,
        idx_off_out, data_off_out, file_bytes_out, max_side_out,
        idx_crc, info_off_out, len(info_data),
    )
    hdr_crc = zlib.crc32(hdr_first64) & 0xFFFFFFFF
    hdr_out = hdr_first64 + struct.pack("<I60s", hdr_crc, b"\x00" * 60)

    tmp_out = out_path.with_suffix(out_path.suffix + ".tmp")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tmp_out.open("wb") as out_f:
        out_f.write(hdr_out)
        if info_data:
            out_f.write(info_data)
        pad = data_off_out - out_f.tell()
        if pad > 0:
            out_f.write(b"\x00" * pad)
        for dig in blob_order:
            blob = unique_blobs[dig]
            out_f.write(blob)
            rem = align_up(len(blob), C4TEX_ALIGN) - len(blob)
            if rem > 0:
                out_f.write(b"\x00" * rem)
        out_f.write(idx_buf)

    tmp_out.replace(out_path)
    return out_path.stat().st_size, deduped


def encode_rgb_png_to_ktx2(
    rgb_u8: np.ndarray,
    tmp_dir: Path,
    tag: str,
    mode: str,
    max_side: int,
    quality: int,
    rdo_l: float,
) -> tuple[bytes, int, int, int]:
    """Save an opaque RGB uint8 array as PNG (no alpha -> alpha=255 guaranteed) and encode linear KTX2."""
    h, w = rgb_u8.shape[:2]
    nw, nh = w, h
    if max_side > 0 and max(nw, nh) > max_side:
        scale = max_side / float(max(nw, nh))
        nw = max(4, int(round(nw * scale)))
        nh = max(4, int(round(nh * scale)))
    nw = max(4, (nw + 3) & ~3)
    nh = max(4, (nh + 3) & ~3)

    im = Image.fromarray(rgb_u8, mode="RGB")
    if (nw, nh) != (w, h):
        im = im.resize((nw, nh), Image.Resampling.LANCZOS)

    png_p = tmp_dir / f"{tag}.png"
    ktx_p = tmp_dir / f"{tag}.ktx2"
    im.save(png_p, format="PNG")

    cmd = [
        str(BASISU_BIN),
        "-ktx2",
        "-mipmap",
        "-linear",
        "-no_multithreading",
        "-quiet",
        "-output_file", str(ktx_p),
    ]
    if mode == "uastc":
        cmd += ["-uastc", "-uastc_level", "1"]
        if rdo_l > 0.0:
            cmd += ["-uastc_rdo_l", f"{rdo_l:.2f}"]
    else:
        cmd += ["-q", str(quality), "-comp_level", "2"]
    cmd.append(str(png_p))

    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    png_p.unlink(missing_ok=True)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"basisu failed on {tag} (rc={proc.returncode}): {err}")
    blob = ktx_p.read_bytes()
    ktx_p.unlink(missing_ok=True)
    kw, kh, _, _, _, klvls = struct.unpack_from("<6I", blob, 20)
    return blob, kw, kh, max(1, klvls)


def deblock_etc1s_4x4(rgb_u8: np.ndarray, edge_thresh: float = 0.20, smooth_blend: float = 0.45) -> np.ndarray:
    """
    Edge-preserving 4x4 ETC1S deblocking filter + mild 3x3 pre-smooth for PBR map generation.
    Must run at native KTX2 level-0 resolution (BEFORE any downscaling) so 4x4 block-boundary
    steps baked into ETC1S diffuse packs align cleanly with cols 3|4, 7|8 and rows 3|4, 7|8.
    """
    h, w = rgb_u8.shape[:2]
    img = rgb_u8.astype(np.float32) * (1.0 / 255.0)

    # 1. Smooth across vertical 4x4 seams (columns 3|4, 7|8, ...) where jump is below edge_thresh
    if w >= 8:
        c0 = np.arange(3, w - 1, 4)
        c1 = c0 + 1
        d_seam = np.max(np.abs(img[:, c1, :] - img[:, c0, :]), axis=-1, keepdims=True)
        w_seam = 0.42 * np.clip(1.0 - d_seam / max(edge_thresh, 1e-4), 0.0, 1.0)
        delta = (img[:, c1, :] - img[:, c0, :]) * w_seam
        img[:, c0, :] += delta
        img[:, c1, :] -= delta
        # Gentle secondary tap on immediate neighbors (c0-1, c1+1)
        valid_l = c0 - 1
        img[:, valid_l, :] += delta * 0.25
        mask_r = (c1 + 1) < w
        if np.any(mask_r):
            img[:, c1[mask_r] + 1, :] -= delta[:, mask_r, :] * 0.25

    # 2. Smooth across horizontal 4x4 seams (rows 3|4, 7|8, ...) where jump is below edge_thresh
    if h >= 8:
        r0 = np.arange(3, h - 1, 4)
        r1 = r0 + 1
        d_seam = np.max(np.abs(img[r1, :, :] - img[r0, :, :]), axis=-1, keepdims=True)
        w_seam = 0.42 * np.clip(1.0 - d_seam / max(edge_thresh, 1e-4), 0.0, 1.0)
        delta = (img[r1, :, :] - img[r0, :, :]) * w_seam
        img[r0, :, :] += delta
        img[r1, :, :] -= delta
        valid_u = r0 - 1
        img[valid_u, :, :] += delta * 0.25
        mask_d = (r1 + 1) < h
        if np.any(mask_d):
            img[r1[mask_d] + 1, :, :] -= delta[mask_d, :, :] * 0.25

    # 3. Light 3x3 separable [1, 2, 1] / 4 pre-smooth blended only on moderate-gradient regions
    if smooth_blend > 0.0 and h >= 4 and w >= 4:
        px = np.pad(img, ((0, 0), (1, 1), (0, 0)), mode="wrap")
        bx = 0.25 * px[:, :-2, :] + 0.50 * px[:, 1:-1, :] + 0.25 * px[:, 2:, :]
        py = np.pad(bx, ((1, 1), (0, 0), (0, 0)), mode="wrap")
        blur3 = 0.25 * py[:-2, :, :] + 0.50 * py[1:-1, :, :] + 0.25 * py[2:, :, :]
        diff = np.max(np.abs(img - blur3), axis=-1, keepdims=True)
        k = smooth_blend * np.clip(1.0 - diff / 0.22, 0.25, 1.0)
        img = img * (1.0 - k) + blur3 * k

    return np.clip(np.round(img * 255.0), 0.0, 255.0).astype(np.uint8)


# ---------------------------------------------------------------------------
# Subcommand 1: audit
# ---------------------------------------------------------------------------
def audit_engine_code() -> None:
    header("3. ENGINE PBR SHADER & BINDING CHECKS")
    if GX_CORE_CPP.is_file():
        lines = GX_CORE_CPP.read_text(encoding="utf-8", errors="replace").splitlines()
        for pat, label, before, after in (
            (r"bool GxCore::UploadHd\(", "gx_core.cpp UploadHd()", 0, 26),
            (r"pbrKeyMeta\[", "gx_core.cpp pbrKeyMeta write", 3, 6),
        ):
            for idx, ln in enumerate(lines, 1):
                if re.search(pat, ln):
                    print(f"\n  --- {label} (line {idx}) ---")
                    for k in range(max(1, idx - before), min(len(lines), idx + after) + 1):
                        print(f"  {k:4d}: {lines[k - 1]}")
                    break

    if GX_VK_CPP.is_file():
        lines = GX_VK_CPP.read_text(encoding="utf-8", errors="replace").splitlines()
        for idx, ln in enumerate(lines, 1):
            if "Binding 8 (s8)" in ln or "views[8]" in ln:
                print(f"\n  --- gx_vk.cpp s8/s9 companion binding (line {idx}) ---")
                for k in range(max(1, idx - 1), min(len(lines), idx + 22) + 1):
                    print(f"  {k:4d}: {lines[k - 1]}")
                break

    if GX_GL_SHADER_CPP.is_file():
        lines = GX_GL_SHADER_CPP.read_text(encoding="utf-8", errors="replace").splitlines()
        for pat, label, before, after in (
            (r"bool BsdfEnabled\(", "gx_gl_shader.cpp BsdfEnabled()", 0, 8),
            (r"hasCompanionPbr\s*=", "gx_gl_shader.cpp hasCompanionPbr", 2, 6),
            (r"pbrDebug == 2", "gx_gl_shader.cpp pbrDebug == 2", 2, 5),
        ):
            for idx, ln in enumerate(lines, 1):
                if re.search(pat, ln):
                    print(f"\n  --- {label} (line {idx}) ---")
                    for k in range(max(1, idx - before), min(len(lines), idx + after) + 1):
                        print(f"  {k:4d}: {lines[k - 1]}")
                    break


def cmd_audit(args: argparse.Namespace) -> None:
    diff_pack = Path(args.diffuse_pack)
    nrm_pack = diff_pack.parent / f"{diff_pack.stem}_nrm.c4tex"
    orm_pack = diff_pack.parent / f"{diff_pack.stem}_orm.c4tex"
    if not diff_pack.is_file():
        sys.exit(f"Error: diffuse pack not found: {diff_pack}")

    header("1. EXACT PACK-TO-PACK KEY COVERAGE (re4_hd vs _nrm / _orm)")
    d_hdr, d_entries, _ = load_c4tex_index(diff_pack)
    print(f"  Diffuse : {diff_pack.name} | v={d_hdr['version']} | {d_hdr['count']} entries | {fmt_size(d_hdr['size_disk'])}")

    d_by_key = {entry_key(e): e for e in d_entries}
    for label, p in (("Normal ", nrm_pack), ("ORM    ", orm_pack)):
        if not p.is_file():
            print(f"  {label}: MISSING ({p})")
            continue
        hdr, entries, _ = load_c4tex_index(p)
        keys = {entry_key(e) for e in entries}
        by_hash: dict[int, list[dict]] = {}
        for e in entries:
            by_hash.setdefault(e["tex_hash"], []).append(e)

        matched = sum(1 for k in d_by_key if k in keys)
        missing_total = len(d_by_key) - matched
        near_miss = 0
        absent = 0
        miss_by_fmt: dict[int, int] = {}
        near_examples = []
        for k, de in d_by_key.items():
            if k in keys:
                continue
            miss_by_fmt[de["gx_fmt"]] = miss_by_fmt.get(de["gx_fmt"], 0) + 1
            if de["tex_hash"] in by_hash:
                near_miss += 1
                if len(near_examples) < 3:
                    other = by_hash[de["tex_hash"]][0]
                    near_examples.append(f"diff={dolphin_stem(de)} vs {label.strip()}={dolphin_stem(other)}")
            else:
                absent += 1

        pct = 100.0 * matched / max(1, len(d_by_key))
        enc_counts: dict[int, int] = {}
        for e in entries:
            enc_counts[e["enc"]] = enc_counts.get(e["enc"], 0) + 1
        print(
            f"  {label}: {p.name} | v={hdr['version']} | {hdr['count']} entries | "
            f"{fmt_size(hdr['size_disk'])} | enc={enc_counts}"
        )
        print(
            f"           Exact hits: {matched}/{len(d_by_key)} ({pct:.1f}%) | "
            f"MISSING: {missing_total} (absent={absent}, flag/TLUT near-miss={near_miss})"
        )
        print(f"           Missing by GX format: {miss_by_fmt}")
        for ex in near_examples:
            print(f"           near-miss: {ex}")

        # Check the 5 previously logged boot-miss hashes
        found_log = []
        for h in LOGGED_MISS_HASHES:
            in_diff = any(e["tex_hash"] == h for e in d_entries)
            in_pbr = h in by_hash
            found_log.append(f"{h:016x}(diff={'Y' if in_diff else 'N'},pbr={'Y' if in_pbr else 'N'})")
        print("           Boot-miss hashes: " + ", ".join(found_log[:3]))
        print("                             " + ", ".join(found_log[3:]))

    header("2. KTX2 ALPHA, CHANNEL & BC7 TRANSCODE INTEGRITY PROBE")
    with tempfile.TemporaryDirectory(prefix="re4_pbr_audit_") as tmp_root:
        tmp_dir = Path(tmp_root)
        probe_bin = compile_batch_probe(tmp_dir)
        for label, p in (("diffuse", diff_pack), ("normal ", nrm_pack), ("ORM    ", orm_pack)):
            if not p.is_file():
                continue
            _, entries, _ = load_c4tex_index(p)
            ktx_entries = [e for e in entries if e["enc"] == ENC_BASIS_KTX2 and e["d_bytes"] >= 80]
            if not ktx_entries:
                print(f"  {label}: no KTX2 entries found!")
                continue
            step = max(1, len(ktx_entries) // max(1, args.samples))
            picked = ktx_entries[::step][: args.samples]
            mf = tmp_dir / f"{label.strip()}.manifest"
            mf.write_text(
                "\n".join(f"{e['idx']} {e['d_off']} {e['d_bytes']}" for e in picked) + "\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [str(probe_bin), "stats", str(p), str(mf), "1"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            if proc.returncode != 0:
                print(f"  {label}: probe failed (rc={proc.returncode})")
                continue
            errs = []
            bc7_fails = []
            low_alpha = 0
            rgbs = []
            min_a_global = 255
            for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
                parts = line.split("|")
                if parts[0] == "ERR":
                    errs.append(line)
                elif parts[0] == "OK" and len(parts) >= 12:
                    min_a = int(parts[5])
                    if min_a < min_a_global:
                        min_a_global = min_a
                    if min_a <= 128:
                        low_alpha += 1
                    rgbs.append((float(parts[6]), float(parts[7]), float(parts[8]), float(parts[9])))
                    if int(parts[10]) == 0:
                        bc7_fails.append(f"idx={parts[1]}(mip={parts[11]})")
            n = len(rgbs)
            mean = np.asarray(rgbs, dtype=np.float32).mean(axis=0) if rgbs else np.zeros(4)
            print(
                f"  {label}: probed {n}/{len(picked)} OK | errors={len(errs)} | "
                f"bc7_mip_fails={len(bc7_fails)} | alpha<=128={low_alpha} (minA={min_a_global}) | "
                f"meanRGBA=[{mean[0]:5.1f},{mean[1]:5.1f},{mean[2]:5.1f},{mean[3]:5.1f}]"
            )
            if errs:
                print(f"           sample errs: {errs[:4]}")
            if bc7_fails:
                print(f"           sample BC7 fails: {bc7_fails[:6]}")
            if label.strip() in ("normal", "ORM") and low_alpha > 0:
                print(f"           [!] WARNING: {low_alpha}/{n} {label.strip()} maps have alpha<=128 -> pbrDebug shows RED!")
            if label.strip() == "diffuse" and mean[2] > mean[0] + 6.0:
                print("           [!] WARNING: diffuse pack still shows blue dominance!")

    audit_engine_code()

    header("AUDIT VERDICT")
    print("  If _nrm/_orm exact hits are below 100%, run:")
    print("    python3 tools/fix_pbr_coverage.py rebuild --backup")
    print("  That fills all missing textures (e.g. 4,406 -> 5,916) AND regenerates _orm")
    print("  from the corrected RGB diffuse pack with guaranteed opaque alpha=255.")


# ---------------------------------------------------------------------------
# Subcommand 2: rebuild
# ---------------------------------------------------------------------------
def cmd_rebuild(args: argparse.Namespace) -> None:
    if not BASISU_BIN.is_file():
        sys.exit(f"Error: basisu encoder not found at {BASISU_BIN}.")
    diff_pack = Path(args.diffuse_pack)
    if not diff_pack.is_file():
        sys.exit(f"Error: diffuse pack not found: {diff_pack}")
    if args.nrm_only and args.orm_only:
        sys.exit("Error: --nrm-only and --orm-only cannot both be set.")

    do_nrm = not args.orm_only
    do_orm = not args.nrm_only
    nrm_pack = diff_pack.parent / f"{diff_pack.stem}_nrm.c4tex"
    orm_pack = diff_pack.parent / f"{diff_pack.stem}_orm.c4tex"
    workers = args.workers if args.workers > 0 else min(16, max(1, os.cpu_count() or 4))

    t0 = time.time()
    d_hdr, d_entries, _ = load_c4tex_index(diff_pack)
    print(
        f"==> Rebuilding PBR packs from {diff_pack.name} ({d_hdr['count']} entries)\n"
        f"    nrm={'ON' if do_nrm else 'off'} [{args.nrm_mode}, maxSide={args.nrm_max_side}, q={args.nrm_quality}, rdo={args.nrm_rdo}] | "
        f"orm={'ON' if do_orm else 'off'} [{args.orm_mode}, maxSide={args.orm_max_side}, q={args.orm_quality}, rdo={args.orm_rdo}]\n"
        f"    mode={'ONLY-MISSING top-up' if args.only_missing else 'FULL REBUILD'} | "
        f"deblock={'OFF' if args.no_deblock else 'ON'} | strength={args.strength} | denoise={args.denoise} | workers={workers}"
    )

    # Optionally load existing valid KTX2 entries so --only-missing keeps them untouched
    existing_nrm: dict[tuple, tuple[bytes, int, int, int]] = {}
    existing_orm: dict[tuple, tuple[bytes, int, int, int]] = {}
    if args.only_missing:
        for label, pack_p, dst_map in (("normal", nrm_pack, existing_nrm), ("ORM", orm_pack, existing_orm)):
            if not pack_p.is_file():
                continue
            _, ex_entries, _ = load_c4tex_index(pack_p)
            with pack_p.open("rb") as pf:
                for e in ex_entries:
                    if e["enc"] != ENC_BASIS_KTX2 or e["d_bytes"] < 80:
                        continue
                    pf.seek(e["d_off"])
                    dst_map[entry_key(e)] = (pf.read(e["d_bytes"]), e["w"], e["h"], e["levels"])
            print(f"    loaded {len(dst_map)} existing {label} entries for --only-missing reuse")

    # Group work by unique (d_off, d_bytes) diffuse payload so shared textures are processed once
    need_payload_ids: list[tuple[int, int]] = []
    payload_to_uid: dict[tuple[int, int], int] = {}
    entry_uids: list[int] = [-1] * len(d_entries)
    nrm_payloads: list[tuple[bytes, int, int, int] | None] = [None] * len(d_entries)
    orm_payloads: list[tuple[bytes, int, int, int] | None] = [None] * len(d_entries)

    reused_nrm = 0
    reused_orm = 0
    for i, e in enumerate(d_entries):
        k = entry_key(e)
        have_nrm = (not do_nrm) or (args.only_missing and k in existing_nrm)
        have_orm = (not do_orm) or (args.only_missing and k in existing_orm)
        if do_nrm and args.only_missing and k in existing_nrm:
            nrm_payloads[i] = existing_nrm[k]
            reused_nrm += 1
        if do_orm and args.only_missing and k in existing_orm:
            orm_payloads[i] = existing_orm[k]
            reused_orm += 1
        if have_nrm and have_orm:
            continue
        if e["enc"] != ENC_BASIS_KTX2 or e["d_bytes"] < 80:
            raise RuntimeError(f"Entry {i} in {diff_pack.name} is not KTX2 (enc={e['enc']}); cannot decode with Basis.")
        pk = (e["d_off"], e["d_bytes"])
        uid = payload_to_uid.get(pk)
        if uid is None:
            uid = len(need_payload_ids)
            payload_to_uid[pk] = uid
            need_payload_ids.append(pk)
        entry_uids[i] = uid

    print(
        f"    unique diffuse textures to process: {len(need_payload_ids)} "
        f"(reused nrm={reused_nrm}, reused orm={reused_orm})"
    )

    decode_max = max(args.nrm_max_side if do_nrm else 0, args.orm_max_side if do_orm else 0)
    uid_nrm: dict[int, tuple[bytes, int, int, int]] = {}
    uid_orm: dict[int, tuple[bytes, int, int, int]] = {}
    metal_hits = 0

    with tempfile.TemporaryDirectory(prefix="re4_pbr_rebuild_") as tmp_root:
        tmp_dir = Path(tmp_root)
        probe_bin = compile_batch_probe(tmp_dir)

        batch_size = max(16, workers * 4)
        total_u = len(need_payload_ids)
        done = 0

        for start in range(0, total_u, batch_size):
            end = min(total_u, start + batch_size)
            batch_dir = tmp_dir / "batch"
            batch_dir.mkdir(exist_ok=True)
            mf_path = batch_dir / "manifest.txt"
            mf_lines = [
                f"{uid} {need_payload_ids[uid][0]} {need_payload_ids[uid][1]}"
                for uid in range(start, end)
            ]
            mf_path.write_text("\n".join(mf_lines) + "\n", encoding="utf-8")

            proc = subprocess.run(
                [str(probe_bin), "dump", str(diff_pack), str(mf_path), str(batch_dir), "0"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"batch_probe dump failed (rc={proc.returncode}): {err}")

            ok_uids = []
            for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
                parts = line.split("|")
                if parts[0] == "OK":
                    ok_uids.append(int(parts[1]))
                elif parts[0] == "ERR":
                    raise RuntimeError(f"Failed decoding diffuse payload uid={parts[1]}: {parts[2]}")

            def _gen_and_encode(uid: int):
                raw_path = batch_dir / f"{uid}.raw"
                raw = raw_path.read_bytes()
                raw_path.unlink(missing_ok=True)
                w, h = struct.unpack_from("<II", raw, 0)
                rgb = np.frombuffer(raw, dtype=np.uint8, offset=8).reshape((h, w, 3)).copy()

                # Deblock on native level-0 4x4 ETC1S block boundaries FIRST, then downsample to decode_max.
                # Downsampling 1024px -> 512px AFTER deblocking mathematically wipes out the 4x4 block grid!
                will_downscale = decode_max > 0 and max(w, h) > decode_max
                if not args.no_deblock:
                    rgb = deblock_etc1s_4x4(
                        rgb,
                        edge_thresh=0.20,
                        smooth_blend=0.35 if will_downscale else 0.55,
                    )

                if will_downscale:
                    scale = decode_max / float(max(w, h))
                    nw = max(4, (int(round(w * scale)) + 3) & ~3)
                    nh = max(4, (int(round(h * scale)) + 3) & ~3)
                    rgb = np.asarray(Image.fromarray(rgb, mode="RGB").resize((nw, nh), Image.Resampling.LANCZOS), dtype=np.uint8)

                nrm_u8, orm_u8 = generate_pbr_maps(
                    rgb,
                    strength=args.strength,
                    macro_weight=args.macro_weight,
                    denoise=args.denoise,
                    flip_y=args.flip_y,
                    preset="auto",
                )
                has_metal = float(np.mean(orm_u8[..., 2] >= 64)) >= 0.05
                nrm_res = None
                orm_res = None
                if do_nrm:
                    nrm_res = encode_rgb_png_to_ktx2(
                        nrm_u8, batch_dir, f"n_{uid}",
                        args.nrm_mode, args.nrm_max_side, args.nrm_quality, rdo_l=args.nrm_rdo,
                    )
                if do_orm:
                    orm_res = encode_rgb_png_to_ktx2(
                        orm_u8, batch_dir, f"o_{uid}",
                        args.orm_mode, args.orm_max_side, args.orm_quality, rdo_l=args.orm_rdo,
                    )
                return uid, nrm_res, orm_res, has_metal

            with ThreadPoolExecutor(max_workers=workers) as pool:
                for uid, nrm_res, orm_res, has_metal in pool.map(_gen_and_encode, ok_uids):
                    if nrm_res is not None:
                        uid_nrm[uid] = nrm_res
                    if orm_res is not None:
                        uid_orm[uid] = orm_res
                    if has_metal:
                        metal_hits += 1
                    done += 1

            shutil.rmtree(batch_dir, ignore_errors=True)
            elapsed = time.time() - t0
            rate = done / max(0.1, elapsed)
            eta = (total_u - done) / max(0.1, rate)
            print(
                f"    processed {done}/{total_u} unique ({rate:.1f}/s, ETA {eta:.0f}s, metallic={metal_hits})...",
                end="\r",
                flush=True,
            )
        if total_u > 0:
            print()

    # Scatter unique payloads back across all 5,916 entries
    for i, uid in enumerate(entry_uids):
        if uid >= 0:
            if do_nrm:
                nrm_payloads[i] = uid_nrm[uid]
            if do_orm:
                orm_payloads[i] = uid_orm[uid]

    today = time.strftime("%Y-%m-%d")
    if do_nrm:
        if any(x is None for x in nrm_payloads):
            raise RuntimeError("Internal error: missing normal payload for one or more entries.")
        info_nrm = (
            f"name=CubeEvil4-pbr-nrm\n"
            f"tool=CubeEvil4 PBR Rebuilder (fix_pbr_coverage.py)\n"
            f"created={today}\n"
            f"size={args.nrm_max_side}\n"
            f"codec={args.nrm_mode}\n"
            f"images={len(d_entries)}\n"
        )
        out_sz, dedup = write_c4tex_v3(nrm_pack, d_entries, nrm_payloads, info_nrm, backup=args.backup)
        print(f"    [ok] {nrm_pack.name}: {len(d_entries)}/{len(d_entries)} entries | {fmt_size(out_sz)} | deduped={dedup}")

    if do_orm:
        if any(x is None for x in orm_payloads):
            raise RuntimeError("Internal error: missing ORM payload for one or more entries.")
        info_orm = (
            f"name=CubeEvil4-pbr-orm\n"
            f"tool=CubeEvil4 PBR Rebuilder (fix_pbr_coverage.py)\n"
            f"created={today}\n"
            f"size={args.orm_max_side}\n"
            f"codec={args.orm_mode}\n"
            f"images={len(d_entries)}\n"
        )
        out_sz, dedup = write_c4tex_v3(orm_pack, d_entries, orm_payloads, info_orm, backup=args.backup)
        print(f"    [ok] {orm_pack.name}: {len(d_entries)}/{len(d_entries)} entries | {fmt_size(out_sz)} | deduped={dedup}")

    print(f"\n==> COMPLETE in {time.time() - t0:.1f}s! 100% ({len(d_entries)}/{len(d_entries)}) PBR coverage ready.")


def main() -> None:
    parser = argparse.ArgumentParser(description="CubeEvil4 PBR Coverage Auditor & Full-Pack Rebuilder.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_aud = sub.add_parser("audit", help="Audit 1:1 coverage, KTX2 alpha, BC7 mips, and engine shader checks.")
    p_aud.add_argument("--diffuse-pack", default=str(DEFAULT_DIFF_PACK))
    p_aud.add_argument("--samples", type=int, default=80, help="Entries to decode & validate per pack (default: 80)")
    p_aud.set_defaults(func=cmd_audit)

    p_reb = sub.add_parser("rebuild", help="Rebuild 100%-matched _nrm and _orm packs directly from re4_hd.c4tex.")
    p_reb.add_argument("--diffuse-pack", default=str(DEFAULT_DIFF_PACK))
    p_reb.add_argument("--strength", type=float, default=3.2, help="Normal relief strength (default: 3.2)")
    p_reb.add_argument("--macro-weight", type=float, default=0.50, help="Macro/medium blend weight (default: 0.50)")
    p_reb.add_argument("--denoise", type=float, default=0.008, help="Flat-area noise gate (default: 0.008)")
    p_reb.add_argument("--no-deblock", action="store_true", help="Disable 4x4 ETC1S pre-deblocking before Scharr filtering")
    p_reb.add_argument("--flip-y", action="store_true", help="Flip normal green channel (DirectX Y-down)")
    p_reb.add_argument("--nrm-mode", choices=("etc1s", "uastc"), default="uastc", help="Normal codec (default: uastc)")
    p_reb.add_argument("--orm-mode", choices=("etc1s", "uastc"), default="uastc", help="ORM codec (default: uastc)")
    p_reb.add_argument("--nrm-max-side", type=int, default=384, help="Max normal dimension (default: 384, crisp NO-RDO)")
    p_reb.add_argument("--orm-max-side", type=int, default=192, help="Max ORM dimension (default: 192, crisp NO-RDO)")
    p_reb.add_argument("--nrm-quality", type=int, default=224, help="ETC1S quality for _nrm (if --nrm-mode etc1s)")
    p_reb.add_argument("--orm-quality", type=int, default=192, help="ETC1S quality for _orm (if --orm-mode etc1s)")
    p_reb.add_argument("--nrm-rdo", type=float, default=0.0, help="UASTC RDO lambda for _nrm (0.0 = NO-RDO, zero 4x4 blocks)")
    p_reb.add_argument("--orm-rdo", type=float, default=0.0, help="UASTC RDO lambda for _orm (0.0 = NO-RDO, zero 4x4 blocks)")
    p_reb.add_argument("--workers", type=int, default=0, help="Parallel worker threads (0 = auto)")
    p_reb.add_argument("--backup", action="store_true", help="Keep .c4tex.bak copies before replacing")
    p_reb.add_argument("--only-missing", action="store_true", help="Keep existing entries and only generate missing ones")
    p_reb.add_argument("--nrm-only", action="store_true")
    p_reb.add_argument("--orm-only", action="store_true")
    p_reb.set_defaults(func=cmd_rebuild)

    args = parser.parse_args()
    try:
        args.func(args)
    except subprocess.CalledProcessError as exc:
        sys.exit(f"Command failed with exit code {exc.returncode}.")
    except Exception as exc:
        sys.exit(f"Error: {exc}")


if __name__ == "__main__":
    main()