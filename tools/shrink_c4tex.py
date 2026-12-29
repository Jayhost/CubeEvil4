#!/usr/bin/env python3
"""
CubeEvil4 .c4tex v2 Zstd Supercompressor, Deduplicator & Engine Patcher (Phase 1).

Shrinks existing .c4tex packs (re4_hd.c4tex, re4_hd_nrm.c4tex, re4_hd_orm.c4tex)
without re-encoding ETC2 blocks, using three compounding optimizations:
  1. Content-Addressed Payload Deduplication: identical textures across rooms/TLUTs
     share a single dataOffset (zero duplicate bytes).
  2. Instant Mip-Drop Resolution Cap (--max-side / --orm-max-side): slices off top
     mip levels directly from the existing ETC2 chain (e.g. 512px -> 256px for _orm
     cuts _orm size by ~75% in seconds with zero re-encoding).
  3. Per-Entry Zstd Supercompression (kFlagZstd = 1 << 4): compresses each unique
     ETC2 payload with Zstd and decompresses it on-the-fly in TexPack::Read() using
     CubeEvil4's existing third_party/zstd/zstddeclib.c (100% backward compatible
     with v1 packs).

Usage (from the CubeEvil4-Android repository root):
  # Step 1: Patch c4tex.h, tex_pack.cpp, CMakeLists.txt and rebuild CubeEvil4
  python3 tools/shrink_c4tex.py patch

  # Step 2: Shrink all .c4tex packs in your textures directory (safe atomic replace)
  python3 tools/shrink_c4tex.py all port/build/desktop-linux/data/textures --level 12 --orm-max-side 256

  # Or shrink a single pack to a new file to test first:
  python3 tools/shrink_c4tex.py pack in.c4tex out.c4tex --level 15 --max-side 256
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import time
import zlib

try:
    import zstandard as zstd_mod
except ImportError:
    zstd_mod = None

# ---------------------------------------------------------------------------
# c4tex.h binary layout constants
# ---------------------------------------------------------------------------
C4TEX_MAGIC = b"C4TEXPAK"
C4TEX_HEADER_FMT = "<8sIIIIQQQIIIII60s"  # 128 bytes
C4TEX_ENTRY_FMT = "<QQHHBBBBHHIQII"      # 48 bytes
C4TEX_ALIGN = 16

FLAG_MIP_NAME = 1 << 0
FLAG_TLUT = 1 << 1
FLAG_TLUT_ANY = 1 << 2
FLAG_ARBITRARY = 1 << 3
FLAG_ZSTD = 1 << 4

C4TEX_H = Path("port/tools/texpack/c4tex.h")
TEX_PACK_CPP = Path("port/android-decomp/app/src/main/cpp/tex_pack.cpp")
DESKTOP_CMAKE = Path("port/desktop/CMakeLists.txt")
BUILD_DIR = Path("port/build/desktop-linux")


def align_up(n: int, align: int = C4TEX_ALIGN) -> int:
    return (n + align - 1) & ~(align - 1)


def block_bytes(encoding: int) -> int:
    return 16 if encoding == 3 else 8


def level_bytes(encoding: int, w: int, h: int) -> int:
    return ((w + 3) // 4) * ((h + 3) // 4) * block_bytes(encoding)


def image_bytes(encoding: int, w: int, h: int, levels: int) -> int:
    total = 0
    for _ in range(levels):
        total += level_bytes(encoding, w, h)
        w = max(1, w // 2)
        h = max(1, h // 2)
    return total


def fmt_mb(n_bytes: int) -> str:
    if n_bytes >= 1024 * 1024 * 1024:
        return f"{n_bytes / (1024**3):.2f} GB"
    return f"{n_bytes / (1024**2):.1f} MB"


# ---------------------------------------------------------------------------
# Engine patcher (c4tex.h + tex_pack.cpp + port/desktop/CMakeLists.txt)
# ---------------------------------------------------------------------------
def patch_c4tex_h() -> bool:
    src = C4TEX_H.read_text(encoding="utf-8")
    if "kFlagZstd" in src:
        print("    [skip] c4tex.h: kFlagZstd already present.")
        return False

    old_flag = '  kFlagArbitrary = 1u << 3,  // "_arb": the pack\'s own mip levels, kept as they were\n'
    new_flag = (
        '  kFlagArbitrary = 1u << 3,  // "_arb": the pack\'s own mip levels, kept as they were\n'
        '  kFlagZstd = 1u << 4,       // entry payload is Zstd-compressed (raw size = ImageBytes)\n'
    )
    if old_flag not in src:
        raise RuntimeError("Could not find kFlagArbitrary in c4tex.h.")
    src = src.replace(old_flag, new_flag, 1)

    old_valid = "  if (e.dataBytes != ImageBytes(e.encoding, e.width, e.height, e.levels)) return false;\n"
    new_valid = (
        "  const std::size_t rawBytes = ImageBytes(e.encoding, e.width, e.height, e.levels);\n"
        "  if (e.flags & kFlagZstd) {\n"
        "    if (e.dataBytes == 0 || e.dataBytes > rawBytes + 64) return false;\n"
        "  } else {\n"
        "    if (e.dataBytes != rawBytes) return false;\n"
        "  }\n"
    )
    if old_valid not in src:
        raise RuntimeError("Could not find `e.dataBytes != ImageBytes(...)` in c4tex.h.")
    src = src.replace(old_valid, new_valid, 1)

    C4TEX_H.write_text(src, encoding="utf-8")
    print("    [ok]   c4tex.h: added kFlagZstd and updated EntryValid().")
    return True


def patch_tex_pack_cpp() -> bool:
    src = TEX_PACK_CPP.read_text(encoding="utf-8")
    if "ZSTD_decompress" in src:
        print("    [skip] tex_pack.cpp: Zstd decompression already wired.")
        return False

    # 1. Declare minimal C ABI prototypes for third_party/zstd/zstddeclib.c
    old_inc = '#include "tex_pack.h"\n'
    new_inc = (
        '#include "tex_pack.h"\n'
        '\n'
        'extern "C" {\n'
        'std::size_t ZSTD_decompress(void *dst, std::size_t dstCapacity, const void *src, std::size_t compressedSize);\n'
        'unsigned ZSTD_isError(std::size_t code);\n'
        '}\n'
    )
    if old_inc not in src:
        raise RuntimeError("Could not find `#include \"tex_pack.h\"` in tex_pack.cpp.")
    src = src.replace(old_inc, new_inc, 1)

    # 2. Accept both v1 and v2 packs in TexPack::Open
    old_ver = '  if (header_.version != c4tex::kVersion) return fail("a pack of another version (" + std::to_string(header_.version) + ")");\n'
    new_ver = '  if (header_.version != c4tex::kVersion && header_.version != 2) return fail("a pack of another version (" + std::to_string(header_.version) + ")");\n'
    if old_ver not in src:
        raise RuntimeError("Could not find `header_.version != c4tex::kVersion` in tex_pack.cpp.")
    src = src.replace(old_ver, new_ver, 1)

    # 3. Fix LevelsBytes() to use uncompressed ImageBytes() when kFlagZstd is set
    old_lvl = "  return e.dataBytes - skip;\n}\n"
    new_lvl = (
        "  const std::size_t rawBytes = (e.flags & c4tex::kFlagZstd)\n"
        "                                   ? c4tex::ImageBytes(e.encoding, e.width, e.height, e.levels)\n"
        "                                   : static_cast<std::size_t>(e.dataBytes);\n"
        "  return rawBytes - skip;\n"
        "}\n"
    )
    if old_lvl not in src:
        raise RuntimeError("Could not find `return e.dataBytes - skip;` in tex_pack.cpp.")
    src = src.replace(old_lvl, new_lvl, 1)

    # 4. Decompress on the fly in TexPack::Read() when kFlagZstd is set
    old_read = (
        "bool TexPack::Read(const c4tex::Entry &e, unsigned firstLevel, std::vector<std::uint8_t> &out) const {\n"
        "  if (fd_ < 0) return false;\n"
        "  const std::size_t bytes = LevelsBytes(e, firstLevel);\n"
        "  out.resize(bytes);\n"
        "  return PreadAll(fd_, out.data(), bytes, e.dataOffset + (e.dataBytes - bytes));\n"
        "}\n"
    )
    new_read = (
        "bool TexPack::Read(const c4tex::Entry &e, unsigned firstLevel, std::vector<std::uint8_t> &out) const {\n"
        "  if (fd_ < 0) return false;\n"
        "  const std::size_t bytes = LevelsBytes(e, firstLevel);\n"
        "  if (e.flags & c4tex::kFlagZstd) {\n"
        "    const std::size_t fullBytes = c4tex::ImageBytes(e.encoding, e.width, e.height, e.levels);\n"
        "    std::vector<std::uint8_t> comp(e.dataBytes);\n"
        "    if (!PreadAll(fd_, comp.data(), comp.size(), e.dataOffset)) return false;\n"
        "    if (bytes == fullBytes) {\n"
        "      out.resize(fullBytes);\n"
        "      const std::size_t r = ZSTD_decompress(out.data(), out.size(), comp.data(), comp.size());\n"
        "      return !ZSTD_isError(r) && r == fullBytes;\n"
        "    }\n"
        "    std::vector<std::uint8_t> full(fullBytes);\n"
        "    const std::size_t r = ZSTD_decompress(full.data(), full.size(), comp.data(), comp.size());\n"
        "    if (ZSTD_isError(r) || r != fullBytes) return false;\n"
        "    out.assign(full.begin() + static_cast<std::ptrdiff_t>(fullBytes - bytes), full.end());\n"
        "    return true;\n"
        "  }\n"
        "  out.resize(bytes);\n"
        "  return PreadAll(fd_, out.data(), bytes, e.dataOffset + (e.dataBytes - bytes));\n"
        "}\n"
    )
    if old_read not in src:
        raise RuntimeError("Could not find TexPack::Read() body in tex_pack.cpp.")
    src = src.replace(old_read, new_read, 1)

    TEX_PACK_CPP.write_text(src, encoding="utf-8")
    print("    [ok]   tex_pack.cpp: added v2 Zstd on-the-fly decompression in TexPack::Read().")
    return True


def patch_desktop_cmake() -> bool:
    """Ensure re4_desktop_gx links zstddeclib.c cleanly via a shared static target (no duplicate symbols)."""
    src = DESKTOP_CMAKE.read_text(encoding="utf-8")
    if "add_library(re4_zstd STATIC" in src:
        print("    [skip] port/desktop/CMakeLists.txt: re4_zstd already configured.")
        return False

    zstd_src = '"${RE4_APP_CPP}/third_party/zstd/zstddeclib.c"'
    if zstd_src not in src:
        raise RuntimeError("Could not find zstddeclib.c in port/desktop/CMakeLists.txt.")

    # Define a single re4_zstd library right before re4_desktop_gx and link it to re4_desktop_gx
    anchor = "add_library(re4_desktop_gx STATIC\n"
    if anchor not in src:
        raise RuntimeError("Could not find `add_library(re4_desktop_gx STATIC` in port/desktop/CMakeLists.txt.")

    src = src.replace(
        anchor,
        'add_library(re4_zstd STATIC "${RE4_APP_CPP}/third_party/zstd/zstddeclib.c")\n'
        'set_target_properties(re4_zstd PROPERTIES POSITION_INDEPENDENT_CODE ON)\n\n'
        + anchor,
        1,
    )
    # Remove the duplicate zstddeclib.c source from the later target so lld never sees duplicate symbols
    src = src.replace(f"    {zstd_src} ", "    ", 1)
    if src.count(zstd_src) > 1:
        # Fallback if spacing differed
        idx = src.rfind(zstd_src)
        src = src[:idx] + src[idx + len(zstd_src):]

    # Link re4_zstd PUBLIC to re4_desktop_gx (propagates to CubeEvil4, CubeEvil4_shell, and gx_sandbox)
    gx_link_anchor = 'target_include_directories(re4_desktop_gx PUBLIC'
    if gx_link_anchor not in src:
        raise RuntimeError("Could not find target_include_directories(re4_desktop_gx ...) in CMakeLists.txt.")
    src = src.replace(
        gx_link_anchor,
        "target_link_libraries(re4_desktop_gx PUBLIC re4_zstd)\n" + gx_link_anchor,
        1,
    )

    DESKTOP_CMAKE.write_text(src, encoding="utf-8")
    print("    [ok]   port/desktop/CMakeLists.txt: created shared re4_zstd target and linked to re4_desktop_gx.")
    return True


def cmd_patch(_args: argparse.Namespace) -> None:
    for p in (C4TEX_H, TEX_PACK_CPP, DESKTOP_CMAKE):
        if not p.is_file():
            sys.exit(f"Error: missing {p}. Run from the CubeEvil4-Android repository root.")
    print("==> Patching CubeEvil4 for .c4tex v2 Zstd decompression...")
    patch_c4tex_h()
    patch_tex_pack_cpp()
    patch_desktop_cmake()
    print("==> Rebuilding CubeEvil4 and gx_sandbox...")
    subprocess.run(["ninja", "-C", str(BUILD_DIR), "CubeEvil4", "gx_sandbox"], check=True)
    print("==> Engine patched and rebuilt! You can now shrink your .c4tex packs.")


# ---------------------------------------------------------------------------
# Zstd compression backend (python zstandard package OR system zstd CLI)
# ---------------------------------------------------------------------------
def get_zstd_backend() -> str:
    if zstd_mod is not None:
        return "python"
    if shutil.which("zstd"):
        return "cli"
    sys.exit(
        "Error: neither Python 'zstandard' nor the 'zstd' CLI was found.\n"
        "Install one of them:\n"
        "  pip install zstandard      # fastest (recommended)\n"
        "  sudo apt install zstd      # or system CLI"
    )


def compress_one_payload(raw: bytes, level: int, backend: str) -> bytes:
    if backend == "python":
        cctx = zstd_mod.ZstdCompressor(level=level)
        return cctx.compress(raw)
    proc = subprocess.run(
        ["zstd", f"-{level}", "--no-check", "-q", "-c"],
        input=raw,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return proc.stdout


def decompress_one_payload(comp: bytes, raw_len: int, backend: str) -> bytes:
    if backend == "python":
        dctx = zstd_mod.ZstdDecompressor()
        return dctx.decompress(comp, max_output_size=raw_len)
    proc = subprocess.run(
        ["zstd", "-d", "-q", "-c"],
        input=comp,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return proc.stdout


# ---------------------------------------------------------------------------
# Repacker core
# ---------------------------------------------------------------------------
def shrink_one_pack(
    in_path: Path,
    out_path: Path,
    level: int = 12,
    max_side: int = 0,
    workers: int = 0,
    no_zstd: bool = False,
) -> tuple[int, int]:
    t0 = time.time()
    backend = get_zstd_backend()
    if workers <= 0:
        workers = min(16, max(1, os.cpu_count() or 4))

    orig_file_bytes = in_path.stat().st_size
    with in_path.open("rb") as f:
        hdr_raw = f.read(128)
        if len(hdr_raw) < 128:
            raise RuntimeError(f"{in_path}: shorter than 128-byte header")
        (
            magic, version, hdr_bytes, entry_count, entry_bytes,
            index_offset, data_offset, file_bytes, orig_max_side,
            index_crc, info_offset, info_bytes, header_crc, _
        ) = struct.unpack(C4TEX_HEADER_FMT, hdr_raw)
        if magic != C4TEX_MAGIC or version not in (1, 2) or entry_bytes != 48:
            raise RuntimeError(f"{in_path}: unsupported header (magic={magic!r}, v={version})")

        f.seek(info_offset)
        info_data = f.read(info_bytes) if info_bytes else b""

        f.seek(index_offset)
        idx_raw = f.read(entry_count * 48)

        print(
            f"\n==> Shrinking {in_path.name} ({fmt_mb(orig_file_bytes)}, {entry_count} entries, "
            f"maxSide={orig_max_side}{' -> ' + str(max_side) if max_side else ''}, "
            f"zstd={'off' if no_zstd else f'level {level} [{backend}]'}, workers={workers})"
        )

        # Read all entries, optionally drop top mip levels, and deduplicate by SHA-256
        entries = []
        unique_payloads: dict[bytes, bytes] = {}
        unique_order: list[bytes] = []
        dup_count = 0
        mip_dropped_count = 0
        total_raw_bytes = 0

        for i in range(entry_count):
            (
                tex_hash, tlut_hash, orig_w, orig_h, gx_fmt, flags,
                encoding, levels, w, h, data_crc, e_offset, e_bytes, _res
            ) = struct.unpack_from(C4TEX_ENTRY_FMT, idx_raw, i * 48)

            f.seek(e_offset)
            stored = f.read(e_bytes)
            if flags & FLAG_ZSTD:
                raw_len = image_bytes(encoding, w, h, levels)
                raw = decompress_one_payload(stored, raw_len, backend)
                flags &= ~FLAG_ZSTD
            else:
                raw = stored

            # Optional lossless mip-drop (zero re-encoding!)
            if max_side > 0 and levels > 1 and (w > max_side or h > max_side):
                skip = 0
                new_w, new_h, new_levels = w, h, levels
                while new_levels > 1 and (new_w > max_side or new_h > max_side):
                    skip += level_bytes(encoding, new_w, new_h)
                    new_w = max(1, new_w // 2)
                    new_h = max(1, new_h // 2)
                    new_levels -= 1
                if skip > 0:
                    raw = raw[skip:]
                    w, h, levels = new_w, new_h, new_levels
                    mip_dropped_count += 1

            total_raw_bytes += len(raw)
            digest = hashlib.sha256(raw).digest()
            if digest not in unique_payloads:
                unique_payloads[digest] = raw
                unique_order.append(digest)
            else:
                dup_count += 1

            entries.append({
                "tex_hash": tex_hash,
                "tlut_hash": tlut_hash,
                "orig_w": orig_w,
                "orig_h": orig_h,
                "gx_fmt": gx_fmt,
                "flags": flags,
                "encoding": encoding,
                "levels": levels,
                "w": w,
                "h": h,
                "digest": digest,
            })

    print(
        f"    unique payloads: {len(unique_order)}/{entry_count} "
        f"(deduplicated={dup_count}, mip-capped={mip_dropped_count}, raw={fmt_mb(total_raw_bytes)})"
    )

    # Compress all unique payloads in parallel
    compressed_map: dict[bytes, tuple[bytes, bool, int]] = {}  # digest -> (bytes, is_zstd, crc32)
    zstd_used = False

    def _job(dig: bytes) -> tuple[bytes, bytes, bool, int]:
        raw = unique_payloads[dig]
        if not no_zstd and len(raw) >= 64:
            comp = compress_one_payload(raw, level, backend)
            if len(comp) + 8 < len(raw):
                return dig, comp, True, zlib.crc32(comp) & 0xFFFFFFFF
        return dig, raw, False, zlib.crc32(raw) & 0xFFFFFFFF

    done = 0
    total_unique = len(unique_order)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for dig, blob, is_zstd, crc in pool.map(_job, unique_order):
            compressed_map[dig] = (blob, is_zstd, crc)
            if is_zstd:
                zstd_used = True
            done += 1
            if done == total_unique or (total_unique >= 200 and done % 500 == 0):
                print(f"    compressed {done}/{total_unique} unique textures...", end="\r", flush=True)
    print()

    # Lay out the new .c4tex file
    new_max_side = min(orig_max_side, max_side) if max_side > 0 else orig_max_side
    out_version = 2 if zstd_used else 1
    info_offset_out = 128
    data_offset_out = align_up(info_offset_out + len(info_data), C4TEX_ALIGN)

    # Assign offsets to unique blobs
    blob_offsets: dict[bytes, int] = {}
    cur_off = data_offset_out
    for dig in unique_order:
        blob, _, _ = compressed_map[dig]
        blob_offsets[dig] = cur_off
        cur_off = align_up(cur_off + len(blob), C4TEX_ALIGN)

    index_offset_out = cur_off
    index_buf = bytearray(entry_count * 48)
    for i, e in enumerate(entries):
        blob, is_zstd, crc = compressed_map[e["digest"]]
        e_flags = (e["flags"] | FLAG_ZSTD) if is_zstd else (e["flags"] & ~FLAG_ZSTD)
        struct.pack_into(
            C4TEX_ENTRY_FMT,
            index_buf,
            i * 48,
            e["tex_hash"],
            e["tlut_hash"],
            e["orig_w"],
            e["orig_h"],
            e["gx_fmt"],
            e_flags,
            e["encoding"],
            e["levels"],
            e["w"],
            e["h"],
            crc,
            blob_offsets[e["digest"]],
            len(blob),
            0,
        )

    index_crc_out = zlib.crc32(index_buf) & 0xFFFFFFFF
    file_bytes_out = index_offset_out + len(index_buf)

    hdr_first64 = struct.pack(
        "<8sIIIIQQQIIII",
        C4TEX_MAGIC,
        out_version,
        128,
        entry_count,
        48,
        index_offset_out,
        data_offset_out,
        file_bytes_out,
        new_max_side,
        index_crc_out,
        info_offset_out,
        len(info_data),
    )
    header_crc_out = zlib.crc32(hdr_first64) & 0xFFFFFFFF
    header_out = hdr_first64 + struct.pack("<I60s", header_crc_out, b"\x00" * 60)

    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tmp_path.open("wb") as out_f:
        out_f.write(header_out)
        if info_data:
            out_f.write(info_data)
        pad = data_offset_out - out_f.tell()
        if pad > 0:
            out_f.write(b"\x00" * pad)
        for dig in unique_order:
            blob, _, _ = compressed_map[dig]
            out_f.write(blob)
            rem = align_up(len(blob), C4TEX_ALIGN) - len(blob)
            if rem > 0:
                out_f.write(b"\x00" * rem)
        out_f.write(index_buf)

    tmp_path.replace(out_path)
    elapsed = time.time() - t0
    pct = 100.0 * (1.0 - file_bytes_out / max(1, orig_file_bytes))
    print(
        f"    DONE in {elapsed:.1f}s: {fmt_mb(orig_file_bytes)} -> {fmt_mb(file_bytes_out)} "
        f"({pct:.1f}% smaller, c4tex v{out_version})"
    )
    return orig_file_bytes, file_bytes_out


def cmd_pack(args: argparse.Namespace) -> None:
    shrink_one_pack(
        Path(args.input),
        Path(args.output),
        level=args.level,
        max_side=args.max_side,
        workers=args.workers,
        no_zstd=args.no_zstd,
    )


def cmd_all(args: argparse.Namespace) -> None:
    tex_dir = Path(args.textures_dir)
    if not tex_dir.is_dir():
        sys.exit(f"Error: directory not found: {tex_dir}")
    packs = sorted(tex_dir.glob("*.c4tex"))
    if not packs:
        sys.exit(f"No .c4tex files found in {tex_dir}")

    tot_before = 0
    tot_after = 0
    for p in packs:
        low = p.name.lower()
        cap = args.orm_max_side if "_orm" in low else (args.nrm_max_side if "_nrm" in low else args.diffuse_max_side)
        if args.backup:
            bak = p.with_suffix(".c4tex.bak")
            if not bak.exists():
                shutil.copy2(p, bak)
                print(f"    saved backup: {bak.name}")
        before, after = shrink_one_pack(
            p, p, level=args.level, max_side=cap, workers=args.workers, no_zstd=args.no_zstd
        )
        tot_before += before
        tot_after += after

    pct = 100.0 * (1.0 - tot_after / max(1, tot_before))
    print("\n============================================================")
    print(f"TOTAL: {fmt_mb(tot_before)} -> {fmt_mb(tot_after)} ({pct:.1f}% smaller, saved {fmt_mb(tot_before - tot_after)})")
    print("============================================================")


def main() -> None:
    parser = argparse.ArgumentParser(description="CubeEvil4 .c4tex v2 Zstd Supercompressor & Engine Patcher.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_patch = sub.add_parser("patch", help="Patch c4tex.h, tex_pack.cpp, CMakeLists.txt and rebuild CubeEvil4.")
    p_patch.set_defaults(func=cmd_patch)

    p_pack = sub.add_parser("pack", help="Shrink a single .c4tex pack.")
    p_pack.add_argument("input", help="Input .c4tex path")
    p_pack.add_argument("output", help="Output .c4tex path (can be same as input for atomic in-place replace)")
    p_pack.add_argument("--level", type=int, default=12, help="Zstd compression level 1..19 (default: 12)")
    p_pack.add_argument("--max-side", type=int, default=0, help="Optional max texture dimension via lossless mip drop (e.g. 256)")
    p_pack.add_argument("--workers", type=int, default=0, help="Parallel worker threads (0 = auto)")
    p_pack.add_argument("--no-zstd", action="store_true", help="Deduplicate / mip-cap only (keep v1 uncompressed)")
    p_pack.set_defaults(func=cmd_pack)

    p_all = sub.add_parser("all", help="Shrink all .c4tex packs in a directory (diffuse, _nrm, _orm).")
    p_all.add_argument("textures_dir", help="Directory containing .c4tex packs")
    p_all.add_argument("--level", type=int, default=12, help="Zstd compression level 1..19 (default: 12; 19 = smallest)")
    p_all.add_argument("--diffuse-max-side", type=int, default=0, help="Optional mip-drop cap for diffuse pack (0 = keep original)")
    p_all.add_argument("--nrm-max-side", type=int, default=0, help="Optional mip-drop cap for _nrm pack (0 = keep original)")
    p_all.add_argument("--orm-max-side", type=int, default=256, help="Mip-drop cap for _orm pack (default: 256 -> ~75% smaller)")
    p_all.add_argument("--workers", type=int, default=0, help="Parallel worker threads (0 = auto)")
    p_all.add_argument("--backup", action="store_true", help="Keep .c4tex.bak copies before replacing")
    p_all.add_argument("--no-zstd", action="store_true", help="Deduplicate / mip-cap only")
    p_all.set_defaults(func=cmd_all)

    args = parser.parse_args()
    try:
        args.func(args)
    except subprocess.CalledProcessError as exc:
        sys.exit(f"Command failed with exit code {exc.returncode}.")
    except Exception as exc:
        sys.exit(f"Error: {exc}")


if __name__ == "__main__":
    main()