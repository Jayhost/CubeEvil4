#!/usr/bin/env python3
"""
CubeEvil4 Texture Pack (.c4tex) Unpacker & PBR Map Generator (_nrm + _orm).

Features:
  1. unpack   : Parses CubeEvil4 .c4tex archives (c4tex.h v1 format), lists/extracts
                Dolphin-named ETC2/EAC entries as standard .ktx files, and optionally
                decodes them to .png (via ffmpeg / magick / etcpack if installed).
  2. generate : Batch-generates tangent-space Normal maps (_nrm.png) and packed
                Occlusion/Roughness/Metallic maps (_orm.png) from diffuse textures
                using multi-scale Scharr filtering + flat-area noise suppression.
  3. demo     : Creates procedural brick/wood/metal diffuse + _nrm + _orm test assets.

Dependencies:
  pip install numpy pillow

Examples:
  # Inspect or unpack a sample of textures from a .c4tex pack:
  python3 tools/pbr_texgen.py unpack mypack.c4tex unpacked/ --limit 50 --png

  # Generate _nrm.png and _orm.png from a folder of diffuse PNGs:
  python3 tools/pbr_texgen.py generate unpacked/ pbr_out/ --strength 2.2    

  # Generate procedural test textures to verify normal + ORM quality:
  python3 tools/pbr_texgen.py demo pbr_demo/
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

try:
    import numpy as np
    from PIL import Image
except ImportError as exc:
    sys.exit(
        f"Missing dependency ({exc}). Install with:\n"
        "  pip install numpy pillow"
    )

# ---------------------------------------------------------------------------
# c4tex.h binary layout constants (port/tools/texpack/c4tex.h)
# ---------------------------------------------------------------------------
C4TEX_MAGIC = b"C4TEXPAK"
C4TEX_HEADER_FMT = "<8sIIIIQQQIIIII60s"  # 128 bytes
C4TEX_ENTRY_FMT = "<QQHHBBBBHHIQII"      # 48 bytes

FLAG_MIP_NAME = 1 << 0
FLAG_TLUT = 1 << 1
FLAG_TLUT_ANY = 1 << 2
FLAG_ARBITRARY = 1 << 3

# OpenGL internal formats for KTX1 headers
ENC_TO_GL_INTERNAL = {
    1: 0x9274,  # GL_COMPRESSED_RGB8_ETC2
    2: 0x9276,  # GL_COMPRESSED_RGB8_PUNCHTHROUGH_ALPHA1_ETC2
    3: 0x9278,  # GL_COMPRESSED_RGBA8_ETC2_EAC
}
ENC_TO_GL_BASE = {
    1: 0x1907,  # GL_RGB
    2: 0x1908,  # GL_RGBA
    3: 0x1908,  # GL_RGBA
}


def c4tex_block_bytes(encoding: int) -> int:
    return 16 if encoding == 3 else 8


def c4tex_level_bytes(encoding: int, w: int, h: int) -> int:
    return ((w + 3) // 4) * ((h + 3) // 4) * c4tex_block_bytes(encoding)


def dolphin_name(entry: dict) -> str:
    """Reconstruct Dolphin's canonical texture filename stem from a c4tex Entry."""
    w, h = entry["origWidth"], entry["origHeight"]
    tex_hash = f"{entry['texHash']:016x}"
    fmt = entry["gxFormat"]
    flags = entry["flags"]
    mip_suffix = "_m" if (flags & FLAG_MIP_NAME) else ""
    if flags & FLAG_TLUT:
        tlut_part = f"_{entry['tlutHash']:016x}"
    elif flags & FLAG_TLUT_ANY:
        tlut_part = "_$"
    else:
        tlut_part = ""
    return f"tex1_{w}x{h}_{tex_hash}{tlut_part}_{fmt}{mip_suffix}"


def write_ktx1(path: Path, encoding: int, width: int, height: int, levels: int, data: bytes) -> None:
    """Wrap raw ETC2/EAC mipmap bytes from .c4tex into a standard KTX1 container."""
    ktx_id = bytes([0xAB, 0x4B, 0x54, 0x58, 0x20, 0x31, 0x31, 0xBB, 0x0D, 0x0A, 0x1A, 0x0A])
    gl_internal = ENC_TO_GL_INTERNAL[encoding]
    gl_base = ENC_TO_GL_BASE[encoding]
    header = struct.pack(
        "<12s13I",
        ktx_id,
        0x04030201,   # endianness
        0,            # glType (0 = compressed)
        1,            # glTypeSize
        0,            # glFormat (0 = compressed)
        gl_internal,  # glInternalFormat
        gl_base,      # glBaseInternalFormat
        width,
        height,
        0,            # pixelDepth
        0,            # numberOfArrayElements
        1,            # numberOfFaces
        levels,       # numberOfMipmapLevels
        0,            # bytesOfKeyValueData
    )
    out = bytearray(header)
    offset = 0
    mw, mh = width, height
    for _ in range(levels):
        sz = c4tex_level_bytes(encoding, mw, mh)
        chunk = data[offset : offset + sz]
        if len(chunk) < sz:
            break
        out += struct.pack("<I", sz)
        out += chunk
        pad = (3 - ((sz + 3) % 4))
        if pad:
            out += b"\x00" * pad
        offset += sz
        mw = max(1, mw // 2)
        mh = max(1, mh // 2)
    path.write_bytes(out)


def decode_ktx_to_png(ktx_path: Path, png_path: Path, decoder: str) -> bool:
    """Decode a KTX1 ETC2/EAC texture to PNG using an available system CLI decoder."""
    try:
        if decoder == "magick":
            subprocess.run(["magick", str(ktx_path), str(png_path)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        if decoder == "convert":
            subprocess.run(["convert", str(ktx_path), str(png_path)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        if decoder == "ffmpeg":
            subprocess.run(["ffmpeg", "-y", "-i", str(ktx_path), str(png_path)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
    except subprocess.CalledProcessError:
        return False
    return False


def cmd_unpack(args: argparse.Namespace) -> None:
    pack_path = Path(args.pack)
    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)

    with pack_path.open("rb") as f:
        hdr_bytes = f.read(128)
        if len(hdr_bytes) < 128:
            sys.exit("Invalid .c4tex file (shorter than 128-byte header).")
        (
            magic, version, hdr_size, entry_count, entry_bytes,
            index_offset, data_offset, file_bytes, max_side,
            index_crc, info_offset, info_bytes, header_crc, _
        ) = struct.unpack(C4TEX_HEADER_FMT, hdr_bytes)

        if magic != C4TEX_MAGIC or version != 1 or entry_bytes != 48:
            sys.exit(f"Unsupported .c4tex header: magic={magic!r}, version={version}, entry_bytes={entry_bytes}")

        f.seek(info_offset)
        info_txt = f.read(info_bytes).decode("utf-8", errors="replace").strip()
        print(f"Pack: {pack_path.name} | entries={entry_count} | maxSide={max_side} | size={file_bytes / (1024*1024):.1f} MB")
        if info_txt:
            for line in info_txt.splitlines():
                print(f"  info: {line}")

        f.seek(index_offset)
        idx_raw = f.read(entry_count * 48)

        decoder = None
        if args.png:
            for cand in ("magick", "convert", "ffmpeg"):
                if shutil.which(cand):
                    decoder = cand
                    break
            if not decoder:
                print("Warning: no PNG decoder (magick/convert/ffmpeg) found in PATH; writing .ktx only.")

        extracted = 0
        for i in range(entry_count):
            fields = struct.unpack_from(C4TEX_ENTRY_FMT, idx_raw, i * 48)
            entry = {
                "texHash": fields[0], "tlutHash": fields[1],
                "origWidth": fields[2], "origHeight": fields[3],
                "gxFormat": fields[4], "flags": fields[5],
                "encoding": fields[6], "levels": fields[7],
                "width": fields[8], "height": fields[9],
                "dataCrc": fields[10], "dataOffset": fields[11],
                "dataBytes": fields[12],
            }
            name = dolphin_name(entry)
            if args.filter and args.filter.lower() not in name.lower():
                continue

            f.seek(entry["dataOffset"])
            payload = f.read(entry["dataBytes"])
            ktx_path = out_dir / f"{name}.ktx"
            write_ktx1(ktx_path, entry["encoding"], entry["width"], entry["height"], entry["levels"], payload)

            if decoder:
                png_path = out_dir / f"{name}.png"
                if decode_ktx_to_png(ktx_path, png_path, decoder) and not args.keep_ktx:
                    ktx_path.unlink(missing_ok=True)

            extracted += 1
            if args.limit and extracted >= args.limit:
                break

        print(f"Extracted {extracted} texture(s) into {out_dir}")


# ---------------------------------------------------------------------------
# Multi-scale PBR Normal (_nrm) & ORM (_orm) generation
# ---------------------------------------------------------------------------
def box_blur(img: np.ndarray, radius: int) -> np.ndarray:
    """Fast separable wrapping box blur (tile-friendly) using cumulative sums."""
    if radius <= 0:
        return img
    k = 2 * radius + 1
    # Horizontal
    pad_x = np.pad(img, ((0, 0), (radius, radius)), mode="wrap")
    cs_x = np.cumsum(np.pad(pad_x, ((0, 0), (1, 0)), mode="constant"), axis=1)
    blur_x = (cs_x[:, k:] - cs_x[:, :-k]) / float(k)
    # Vertical
    pad_y = np.pad(blur_x, ((radius, radius), (0, 0)), mode="wrap")
    cs_y = np.cumsum(np.pad(pad_y, ((1, 0), (0, 0)), mode="constant"), axis=0)
    return (cs_y[k:, :] - cs_y[:-k, :]) / float(k)


def scharr_gradients(h: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Rotation-accurate 3x3 Scharr gradient with wrap padding."""
    p = np.pad(h, 1, mode="wrap")
    gx = (
        3.0 * p[:-2, 2:] + 10.0 * p[1:-1, 2:] + 3.0 * p[2:, 2:]
        - 3.0 * p[:-2, :-2] - 10.0 * p[1:-1, :-2] - 3.0 * p[2:, :-2]
    ) / 32.0
    gy = (
        3.0 * p[2:, :-2] + 10.0 * p[2:, 1:-1] + 3.0 * p[2:, 2:]
        - 3.0 * p[:-2, :-2] - 10.0 * p[:-2, 1:-1] - 3.0 * p[:-2, 2:]
    ) / 32.0
    return gx, gy


def generate_pbr_maps(
    rgb_u8: np.ndarray,
    strength: float = 8.0,
    macro_weight: float = 0.55,
    denoise: float = 0.006,
    flip_y: bool = False,
    preset: str = "auto",
) -> tuple[np.ndarray, np.ndarray]:
    """
    Generate tangent-space Normal (_nrm, RGB u8) and packed ORM (_orm, RGB u8: R=AO, G=Rough, B=Metal)
    from an sRGB uint8 diffuse image.
    """
    rgb = rgb_u8.astype(np.float32) / 255.0
    lin = np.power(np.clip(rgb, 0.0, 1.0), 2.2)

    # Perceptual height proxy (slightly compressed highlights so bright paint doesn't extrude unnaturally)
    luma = 0.2126 * lin[..., 0] + 0.7152 * lin[..., 1] + 0.0722 * lin[..., 2]
    height = np.sqrt(np.clip(luma, 0.0, 1.0))

    # Multi-scale height decomposition (micro grain + medium relief + macro forms)
    h_med = box_blur(height, 2)
    h_macro = box_blur(height, 6)

    gx_fine, gy_fine = scharr_gradients(height)
    gx_med, gy_med = scharr_gradients(h_med)
    gx_mac, gy_mac = scharr_gradients(h_macro)

    # Suppress tiny compression/dither noise on flat areas
    fine_mag = np.hypot(gx_fine, gy_fine)
    noise_gate = np.clip((fine_mag - denoise) / max(denoise * 2.0, 1e-4), 0.0, 1.0)
    gx_fine *= noise_gate
    gy_fine *= noise_gate

    w_fine = 1.0 - macro_weight
    # Scale by 2.5x because Scharr divides by 32; produces crisp 20-45 deg relief on bricks/wood/fabric
    slope = strength * 2.5
    gx = (gx_fine * w_fine + gx_med * (macro_weight * 0.6) + gx_mac * (macro_weight * 0.4)) * slope
    gy = (gy_fine * w_fine + gy_med * (macro_weight * 0.6) + gy_mac * (macro_weight * 0.4)) * slope
    nx = -gx
    ny = gy if flip_y else -gy
    nz = np.ones_like(nx)
    inv_len = 1.0 / np.sqrt(nx * nx + ny * ny + nz * nz + 1e-8)
    nx *= inv_len
    ny *= inv_len
    nz *= inv_len

    nrm_u8 = np.stack([
        np.clip((nx * 0.5 + 0.5) * 255.0, 0.0, 255.0),
        np.clip((ny * 0.5 + 0.5) * 255.0, 0.0, 255.0),
        np.clip((nz * 0.5 + 0.5) * 255.0, 0.0, 255.0),
    ], axis=-1).astype(np.uint8)

    # --- ORM Map (R = AO, G = Roughness, B = Metallic) ---
    # 1. Local micro-cavity AO: dark valleys below local macro height get darkened
    cavity = np.clip((h_macro - height) * 2.4, 0.0, 1.0)
    ao = np.clip(1.0 - cavity * 0.65, 0.25, 1.0)

    # 2. Local surface detail / high-frequency variance -> rougher in grainy/scratched areas
    detail = np.abs(height - h_med)
    local_var = box_blur(detail, 2)

    max_c = np.max(lin, axis=-1)
    min_c = np.min(lin, axis=-1)
    sat = np.where(max_c > 1e-4, (max_c - min_c) / np.maximum(max_c, 1e-4), 0.0)

    if preset == "metal":
        roughness = np.clip(0.28 + local_var * 2.2 - height * 0.12, 0.14, 0.65)
        metallic = np.clip(0.85 - sat * 0.35 - cavity * 0.3, 0.35, 1.0)
    elif preset == "wood":
        roughness = np.clip(0.68 + local_var * 1.8 - height * 0.15, 0.42, 0.92)
        metallic = np.zeros_like(roughness)
    elif preset == "stone":
        roughness = np.clip(0.76 + local_var * 1.6 - height * 0.12, 0.50, 0.95)
        metallic = np.zeros_like(roughness)
    elif preset == "leather":
        roughness = np.clip(0.44 + local_var * 2.0 - height * 0.10, 0.28, 0.72)
        metallic = np.zeros_like(roughness)
    elif preset == "cloth":
        roughness = np.clip(0.84 + local_var * 1.2, 0.68, 0.98)
        metallic = np.zeros_like(roughness)
    else:
        # Auto preset: keep flat/grainy grey walls, stone, paper, and menu backdrops dielectric
        # while catching gunmetal/steel AND smooth gold/brass hardware & treasures.
        tex_contrast = float(np.std(height))
        contrast_gate = float(np.clip((tex_contrast - 0.068) / 0.055, 0.0, 1.0))
        smooth_gate = np.clip((0.052 - local_var) / 0.034, 0.0, 1.0)

        # 1. Steel / blued gunmetal / iron: low saturation, neutral-to-cool, smooth finish
        cool_bias = np.clip((lin[..., 2] - lin[..., 0] + 0.008) / 0.042, 0.0, 1.0)
        steel = (
            np.clip((0.20 - sat) / 0.13, 0.0, 1.0)
            * cool_bias
            * np.clip((height - 0.22) / 0.26, 0.0, 1.0)
            * smooth_gate
        )

        # 2. Bright chrome / silver specular highlights
        chrome_spec = (
            np.clip((height - 0.68) / 0.20, 0.0, 1.0)
            * np.clip((0.14 - sat) / 0.09, 0.0, 1.0)
            * np.clip((lin[..., 2] - lin[..., 0] + 0.012) / 0.030, 0.0, 1.0)
            * smooth_gate
        )

        # 3. Smooth gold / brass / bronze treasures, buckles & fittings (warm yellow-gold tint, low grain)
        gold_tint = (
            np.clip((lin[..., 0] - lin[..., 2] - 0.06) / 0.14, 0.0, 1.0)
            * np.clip((lin[..., 1] - lin[..., 2] - 0.03) / 0.10, 0.0, 1.0)
            * np.clip((0.45 - np.abs(lin[..., 0] - lin[..., 1] * 1.28)) / 0.25, 0.0, 1.0)
        )
        brass_metal = (
            gold_tint
            * np.clip((sat - 0.38) / 0.22, 0.0, 1.0)
            * np.clip((height - 0.46) / 0.24, 0.0, 1.0)
            * np.clip((0.040 - local_var) / 0.025, 0.0, 1.0)
            * 0.85
        )

        metal_est = np.maximum(np.maximum(steel, chrome_spec), brass_metal) * (1.0 - cavity) * contrast_gate
        roughness = np.clip(
            0.80 - 0.26 * height + local_var * 2.0 + cavity * 0.16 - metal_est * 0.42,
            0.16,
            0.96,
        )
        metallic = np.where(metal_est > 0.10, np.clip(metal_est * 1.15, 0.0, 0.94), 0.0)

    orm_u8 = np.stack([
        np.clip(ao * 255.0, 0.0, 255.0),
        np.clip(roughness * 255.0, 0.0, 255.0),
        np.clip(metallic * 255.0, 0.0, 255.0),
    ], axis=-1).astype(np.uint8)

    return nrm_u8, orm_u8


# ---------------------------------------------------------------------------
# Batch generation & procedural demo commands
# ---------------------------------------------------------------------------
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tga", ".webp", ".bmp"}


def _is_generated_map(path: Path) -> bool:
    """Return True if path already looks like a generated _nrm or _orm map."""
    low = path.stem.lower()
    return low.endswith("_nrm") or low.endswith("_orm")


def _process_one_texture(
    src_path: Path,
    in_dir: Path,
    out_dir: Path,
    strength: float,
    macro_weight: float,
    denoise: float,
    flip_y: bool,
    preset: str,
    skip_nrm: bool,
    skip_orm: bool,
    skip_existing: bool,
) -> tuple[str, bool, float, str]:
    """Generate and save _nrm.png and/or _orm.png for a single diffuse texture."""
    rel = src_path.relative_to(in_dir)
    target_dir = out_dir / rel.parent
    nrm_path = target_dir / f"{rel.stem}_nrm.png"
    orm_path = target_dir / f"{rel.stem}_orm.png"

    need_nrm = not skip_nrm and not (skip_existing and nrm_path.is_file())
    need_orm = not skip_orm and not (skip_existing and orm_path.is_file())
    if not need_nrm and not need_orm:
        return "skipped", False, 0.0, str(rel)

    try:
        with Image.open(src_path) as im:
            rgb_u8 = np.asarray(im.convert("RGB"), dtype=np.uint8)

        nrm_u8, orm_u8 = generate_pbr_maps(
            rgb_u8,
            strength=strength,
            macro_weight=macro_weight,
            denoise=denoise,
            flip_y=flip_y,
            preset=preset,
        )

        target_dir.mkdir(parents=True, exist_ok=True)
        if need_nrm:
            Image.fromarray(nrm_u8).save(nrm_path, format="PNG")
        if need_orm:
            Image.fromarray(orm_u8).save(orm_path, format="PNG")

        # Track meaningful metallic pixels (ORM blue >= 64 / 255) for quick sanity reporting
        metal_frac = float(np.mean(orm_u8[..., 2] >= 64))
        has_metal = metal_frac >= 0.05
        return "ok", has_metal, metal_frac, str(rel)
    except Exception as exc:
        return "error", False, 0.0, f"{rel}: {exc}"


def cmd_generate(args: argparse.Namespace) -> None:
    """Batch-generate _nrm.png and _orm.png maps from a folder of diffuse images."""
    in_dir = Path(args.input)
    out_dir = Path(args.output)
    if not in_dir.is_dir():
        sys.exit(f"Error: input directory does not exist: {in_dir}")
    if args.skip_nrm and args.skip_orm:
        sys.exit("Error: both --skip-nrm and --skip-orm were set; nothing to generate.")

    out_dir.mkdir(parents=True, exist_ok=True)
    flt = args.filter.lower() if args.filter else None

    files: list[Path] = []
    for path in sorted(in_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in IMAGE_EXTS:
            continue
        if _is_generated_map(path):
            continue
        if flt and flt not in str(path.relative_to(in_dir)).lower():
            continue
        files.append(path)
        if args.limit and len(files) >= args.limit:
            break

    if not files:
        print(f"No matching diffuse textures found in {in_dir}")
        return

    workers = args.workers if args.workers > 0 else min(8, max(1, os.cpu_count() or 4))
    workers = min(workers, len(files))
    print(
        f"Generating PBR maps for {len(files)} texture(s) "
        f"[preset={args.preset}, strength={args.strength}, workers={workers}, "
        f"nrm={'off' if args.skip_nrm else 'on'}, orm={'off' if args.skip_orm else 'on'}]"
    )

    done = 0
    ok = 0
    skipped = 0
    errors = 0
    metal_textures = 0

    def record(status: str, has_metal: bool, detail: str) -> None:
        nonlocal done, ok, skipped, errors, metal_textures
        done += 1
        if status == "ok":
            ok += 1
            if has_metal:
                metal_textures += 1
        elif status == "skipped":
            skipped += 1
        else:
            errors += 1
            print(f"  [error] {detail}", file=sys.stderr)

        if done == len(files) or (len(files) >= 50 and done % 250 == 0):
            print(
                f"  progress: {done}/{len(files)} "
                f"(generated={ok}, skipped={skipped}, errors={errors}, metallic={metal_textures})"
            )

    if workers <= 1:
        for src in files:
            status, has_metal, _, detail = _process_one_texture(
                src, in_dir, out_dir,
                args.strength, args.macro_weight, args.denoise,
                args.flip_y, args.preset,
                args.skip_nrm, args.skip_orm, args.skip_existing,
            )
            record(status, has_metal, detail)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(
                    _process_one_texture,
                    src, in_dir, out_dir,
                    args.strength, args.macro_weight, args.denoise,
                    args.flip_y, args.preset,
                    args.skip_nrm, args.skip_orm, args.skip_existing,
                )
                for src in files
            ]
            for fut in as_completed(futures):
                try:
                    status, has_metal, _, detail = fut.result()
                    record(status, has_metal, detail)
                except Exception as exc:
                    record("error", False, str(exc))

    print(
        f"Done! Output: {out_dir} | generated={ok}, skipped={skipped}, "
        f"errors={errors}, textures with >=5% metallic area={metal_textures}"
    )


def _make_demo_brick(size: int) -> np.ndarray:
    """Create a procedural weathered brick diffuse texture."""
    y, x = np.mgrid[0:size, 0:size].astype(np.float32)
    bh = max(8, size // 8)
    bw = max(16, size // 4)
    row = (y // bh).astype(np.int32)
    bx = (x + (row & 1) * (bw // 2)) % bw
    by = y % bh
    edge_x = np.minimum(bx, (bw - 1) - bx)
    edge_y = np.minimum(by, (bh - 1) - by)
    bevel = np.clip(np.minimum(edge_x, edge_y) / max(2.0, size / 64.0), 0.0, 1.0)
    grain = 0.08 * np.sin(x * 0.42 + np.cos(y * 0.37)) + 0.05 * np.sin((x - y) * 0.85)
    mortar = bevel < 0.35
    r = np.where(mortar, 0.30, np.clip(0.58 + grain * 0.8, 0.20, 0.88))
    g = np.where(mortar, 0.28, np.clip(0.36 + grain * 0.5, 0.16, 0.72))
    b = np.where(mortar, 0.26, np.clip(0.28 + grain * 0.4, 0.14, 0.62))
    return (np.stack([r, g, b], axis=-1) * 255.0).astype(np.uint8)


def _make_demo_wood(size: int) -> np.ndarray:
    """Create a procedural planked wood diffuse texture."""
    y, x = np.mgrid[0:size, 0:size].astype(np.float32)
    plank_h = max(16, size // 4)
    py = y % plank_h
    seam = (py < 2) | (py > plank_h - 2)
    warp = np.sin(x * 0.05 + (y // plank_h) * 2.1) * 6.0
    rings = 0.5 + 0.5 * np.sin((py + warp) * 0.55)
    fine = 0.06 * np.sin(x * 0.35 + py * 0.9)
    tone = np.where(seam, 0.16, np.clip(0.36 + 0.30 * rings + fine, 0.15, 0.85))
    rgb = np.stack([tone * 1.05, tone * 0.74, tone * 0.46], axis=-1)
    return (np.clip(rgb, 0.0, 1.0) * 255.0).astype(np.uint8)


def _make_demo_metal(size: int) -> np.ndarray:
    """Create a procedural brushed steel panel with rivets and seams."""
    y, x = np.mgrid[0:size, 0:size].astype(np.float32)
    brush = 0.04 * np.sin(y * 1.9 + np.sin(x * 0.12) * 2.0) + 0.025 * np.sin(y * 0.65)
    half = size // 2
    seam = (x < 3) | (y < 3) | (np.abs(x - half) < 2) | (np.abs(y - half) < 2)
    cell = max(32.0, size / 4.0)
    rx = np.mod(x + cell * 0.5, cell) - cell * 0.5
    ry = np.mod(y + cell * 0.5, cell) - cell * 0.5
    r_dist = np.hypot(rx, ry)
    rivet = np.where(r_dist < size * 0.03, 0.18 * np.cos(r_dist / (size * 0.03) * 1.57), 0.0)
    val = np.where(seam, 0.20, np.clip(0.68 + brush * 1.6 + rivet, 0.12, 0.95))
    rgb = np.stack([val * 0.94, val * 0.98, val * 1.04], axis=-1)
    return (np.clip(rgb, 0.0, 1.0) * 255.0).astype(np.uint8)


def cmd_demo(args: argparse.Namespace) -> None:
    """Generate procedural brick, wood, and metal albedo + _nrm + _orm test textures."""
    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    size = max(32, args.size)

    assets = [
        ("brick", _make_demo_brick(size), "stone"),
        ("wood", _make_demo_wood(size), "wood"),
        ("metal", _make_demo_metal(size), "metal"),
    ]
    for name, albedo, preset in assets:
        nrm_u8, orm_u8 = generate_pbr_maps(
            albedo, strength=args.strength, flip_y=args.flip_y, preset=preset
        )
        Image.fromarray(albedo).save(out_dir / f"{name}_albedo.png", format="PNG")
        Image.fromarray(nrm_u8).save(out_dir / f"{name}_nrm.png", format="PNG")
        Image.fromarray(orm_u8).save(out_dir / f"{name}_orm.png", format="PNG")
        print(f"  wrote {name}_albedo.png, {name}_nrm.png, {name}_orm.png ({size}x{size}, preset={preset})")

    print(f"Demo PBR assets ready in {out_dir}. Preview in gx_sandbox with:")
    print(f"  ./port/build/desktop-linux/gx_sandbox --pbr-dir {out_dir}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="CubeEvil4 .c4tex unpacker and PBR (_nrm / _orm) map generator."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # unpack subcommand
    p_unpack = sub.add_parser("unpack", help="Extract ETC2/EAC textures from a .c4tex archive.")
    p_unpack.add_argument("pack", help="Path to source .c4tex texture pack")
    p_unpack.add_argument("output", help="Output folder for extracted .ktx / .png files")
    p_unpack.add_argument("--filter", default=None, help="Only extract names containing this substring")
    p_unpack.add_argument("--limit", type=int, default=0, help="Max textures to extract (0 = all)")
    p_unpack.add_argument("--png", action="store_true", help="Decode extracted .ktx files to .png")
    p_unpack.add_argument("--keep-ktx", action="store_true", help="Keep intermediate .ktx files after PNG decode")
    p_unpack.set_defaults(func=cmd_unpack)

    # generate subcommand
    p_gen = sub.add_parser("generate", help="Generate _nrm.png and _orm.png maps from diffuse textures.")
    p_gen.add_argument("input", help="Input folder containing diffuse textures")
    p_gen.add_argument("output", help="Output folder for *_nrm.png and *_orm.png maps")
    p_gen.add_argument("--strength", type=float, default=2.2, help="Normal relief strength (default: 2.2)")
    p_gen.add_argument("--macro-weight", type=float, default=0.55, help="Blend weight for medium/macro relief (0..1)")
    p_gen.add_argument("--denoise", type=float, default=0.006, help="Flat-area micro-noise gate threshold")
    p_gen.add_argument("--flip-y", action="store_true", help="Flip normal green channel (DirectX Y-down convention)")
    p_gen.add_argument(
        "--preset",
        choices=("auto", "metal", "wood", "stone", "leather", "cloth"),
        default="auto",
        help="Material heuristic preset (default: auto)",
    )
    p_gen.add_argument("--filter", default=None, help="Only process paths containing this substring")
    p_gen.add_argument("--limit", type=int, default=0, help="Max textures to process (0 = all)")
    p_gen.add_argument("--workers", type=int, default=0, help="Parallel worker threads (0 = auto)")
    p_gen.add_argument("--skip-nrm", action="store_true", help="Skip generating *_nrm.png files")
    p_gen.add_argument("--skip-orm", action="store_true", help="Skip generating *_orm.png files")
    p_gen.add_argument("--skip-existing", action="store_true", help="Do not overwrite existing output maps")
    p_gen.set_defaults(func=cmd_generate)

    # demo subcommand
    p_demo = sub.add_parser("demo", help="Generate procedural brick/wood/metal PBR test assets.")
    p_demo.add_argument("output", help="Output directory for demo textures")
    p_demo.add_argument("--size", type=int, default=256, help="Texture size in pixels (default: 256)")
    p_demo.add_argument("--strength", type=float, default=2.2, help="Normal relief strength (default: 2.2)")
    p_demo.add_argument("--flip-y", action="store_true", help="Flip normal green channel")
    p_demo.set_defaults(func=cmd_demo)

    args = parser.parse_args()
    try:
        args.func(args)
    except KeyboardInterrupt:
        sys.exit("\nInterrupted by user.")


if __name__ == "__main__":
    main()