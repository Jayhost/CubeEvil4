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
        # Conservative auto preset: keeps dielectrics non-metallic and avoids plastic gloss
        roughness = np.clip(0.68 - 0.34 * height + local_var * 2.2 + cavity * 0.22, 0.16, 0.94)
        neutral = np.clip((0.18 - sat) / 0.14, 0.0, 1.0)
        bright_metal = np.clip((luma - 0.28) / 0.35, 0.0, 1.0)
        metallic = np.clip(neutral * bright_metal * (1.0 - cavity) * 0.80, 0.0, 0.92)

    orm_u8 = np.stack([
        np.clip(ao * 255.0, 0.0, 255.0),
        np.clip(roughness * 255.0, 0.0, 255.0),
        np.clip(metallic * 255.0, 0.0, 255.0),
    ], axis=-1).astype(np.uint8)

    return nrm_u8, orm_u8


def cmd_generate(args: argparse.Namespace) -> None:
    in_dir = Path(args.input)
    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)

    exts = {".png", ".jpg", ".jpeg", ".tga", ".bmp", ".webp"}
    files = sorted(
        p for p in in_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in exts
        and not p.stem.endswith(("_nrm", "_orm", "_normal", "_rough", "_metal"))
    )
    if not files:
        sys.exit(f"No diffuse image files found in {in_dir}")

    print(f"Generating PBR _nrm + _orm maps for {len(files)} texture(s) (preset={args.preset}, strength={args.strength})...")
    for idx, path in enumerate(files, 1):
        rel = path.relative_to(in_dir)
        dst_parent = out_dir / rel.parent
        dst_parent.mkdir(parents=True, exist_ok=True)

        img = Image.open(path).convert("RGB")
        rgb = np.asarray(img, dtype=np.uint8)
        nrm, orm = generate_pbr_maps(
            rgb,
            strength=args.strength,
            macro_weight=args.macro,
            denoise=args.denoise,
            flip_y=args.dx,
            preset=args.preset,
        )
        Image.fromarray(nrm, mode="RGB").save(dst_parent / f"{path.stem}_nrm.png", optimize=True)
        Image.fromarray(orm, mode="RGB").save(dst_parent / f"{path.stem}_orm.png", optimize=True)
        if idx % 25 == 0 or idx == len(files):
            print(f"  [{idx}/{len(files)}] {rel}")


def cmd_demo(args: argparse.Namespace) -> None:
    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    sz = 256
    y, x = np.mgrid[0:sz, 0:sz].astype(np.float32)

    # 1. Weathered Stone Brick
    row = (y // 32).astype(np.int32)
    bx = (x + (row % 2) * 32) % 64
    by = y % 32
    mortar = (bx < 4) | (by < 4)
    grain = np.sin(x * 0.37) * np.cos(y * 0.41) * 14.0 + np.sin((x + y) * 0.19) * 10.0
    brick_r = np.where(mortar, 64, 152 + grain)
    brick_g = np.where(mortar, 60, 122 + grain * 0.85)
    brick_b = np.where(mortar, 56, 102 + grain * 0.75)
    brick_rgb = np.clip(np.stack([brick_r, brick_g, brick_b], axis=-1), 0, 255).astype(np.uint8)

    # 2. Brushed Steel Panel with Rivets
    brush = np.sin(y * 1.9 + np.sin(x * 0.08) * 2.0) * 12.0 + np.sin(y * 0.45) * 6.0
    seam = (x < 3) | (y < 3) | (np.abs(x - 128) < 2)
    metal_v = np.where(seam, 58, 178 + brush)
    metal_rgb = np.clip(np.stack([metal_v * 0.96, metal_v * 0.99, metal_v * 1.04], axis=-1), 0, 255).astype(np.uint8)

    for name, rgb, preset in (("brick", brick_rgb, "stone"), ("metal", metal_rgb, "metal")):
        nrm, orm = generate_pbr_maps(rgb, strength=2.6, preset=preset)
        Image.fromarray(rgb, mode="RGB").save(out_dir / f"{name}_albedo.png")
        Image.fromarray(nrm, mode="RGB").save(out_dir / f"{name}_nrm.png")
        Image.fromarray(orm, mode="RGB").save(out_dir / f"{name}_orm.png")
    print(f"Wrote demo albedo / _nrm / _orm textures into {out_dir}")


def main() -> None:
    p = argparse.ArgumentParser(description="CubeEvil4 .c4tex unpacker & PBR Normal/ORM generator")
    sub = p.add_subparsers(dest="cmd", required=True)

    pu = sub.add_parser("unpack", help="Unpack a .c4tex texture pack to .ktx (and optionally .png)")
    pu.add_argument("pack", help="Path to .c4tex file")
    pu.add_argument("output", help="Output directory")
    pu.add_argument("--png", action="store_true", help="Decode .ktx to .png if magick/convert/ffmpeg is installed")
    pu.add_argument("--keep-ktx", action="store_true", help="Keep .ktx files alongside decoded .png")
    pu.add_argument("--filter", default="", help="Only extract textures whose Dolphin name contains this substring")
    pu.add_argument("--limit", type=int, default=0, help="Maximum number of entries to extract (0 = all)")
    pu.set_defaults(func=cmd_unpack)

    pg = sub.add_parser("generate", help="Generate tangent-space _nrm.png and _orm.png maps from diffuse textures")
    pg.add_argument("input", help="Input directory of diffuse textures")
    pg.add_argument("output", help="Output directory for _nrm.png and _orm.png")
    pg.add_argument("--strength", type=float, default=8.0, help="Normal map slope strength (default: 8.0)")
    pg.add_argument("--macro", type=float, default=0.55, help="Macro-to-micro relief blend 0..1 (default: 0.55)")
    pg.add_argument("--denoise", type=float, default=0.006, help="Flat-area noise gate threshold (default: 0.006)")
    pg.add_argument("--dx", action="store_true", help="Flip green channel for DirectX -Y normal convention")
    pg.add_argument("--preset", choices=["auto", "stone", "wood", "metal", "leather", "cloth"], default="auto")
    pg.set_defaults(func=cmd_generate)

    pd = sub.add_parser("demo", help="Generate sample procedural albedo + _nrm + _orm textures")
    pd.add_argument("output", help="Output directory")
    pd.set_defaults(func=cmd_demo)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()