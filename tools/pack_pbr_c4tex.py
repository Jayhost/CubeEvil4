#!/usr/bin/env python3
"""
Packs generated *_nrm.png and *_orm.png maps into companion CubeEvil4 .c4tex archives
(<pack>_nrm.c4tex and <pack>_orm.c4tex) using the native port/build/texpack/texpack tool.

How it works:
  1. Scans your PBR output folder for *_nrm.png and *_orm.png files.
  2. Creates lightweight temporary symlink directories with the _nrm / _orm suffixes
     stripped so texpack indexes every map under its exact Dolphin texture hash.
  3. Runs native multi-threaded texpack to produce <pack>_nrm.c4tex and <pack>_orm.c4tex
     right next to your existing HD diffuse .c4tex pack.

Usage:
  python3 tools/pack_pbr_c4tex.py <pbr_out_dir> <path/to/your_diffuse_pack.c4tex> [--size 512] [--effort 1]
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def find_texpack(explicit: str | None) -> Path:
    """Locate the compiled CubeEvil4 texpack CLI executable."""
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p
        sys.exit(f"Error: texpack binary not found at {p}")

    candidates = [
        Path("port/build/texpack/texpack"),
        Path("port/build/desktop-linux/texpack"),
        Path("port/tools/texpack/build/texpack"),
    ]
    for c in candidates:
        if c.is_file():
            return c
    sys.exit(
        "Error: could not find compiled 'texpack' binary.\n"
        "Pass --texpack <path> or build port/tools/texpack first."
    )


def stage_symlinks(src_dir: Path, suffix: str, dst_dir: Path) -> int:
    """Symlink every *<suffix> file into dst_dir with <suffix> replaced by .png."""
    count = 0
    for path in src_dir.rglob(f"*{suffix}"):
        if not path.is_file():
            continue
        rel = path.relative_to(src_dir)
        stem_name = rel.name[: -len(suffix)] + ".png"
        target = dst_dir / rel.parent / stem_name
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(path.resolve(), target)
        except OSError:
            # Fallback to hardlink or copy if symlinks are restricted
            try:
                os.link(path.resolve(), target)
            except OSError:
                shutil.copy2(path, target)
        count += 1
    return count


def run_texpack(
    texpack_bin: Path,
    in_dir: Path,
    out_file: Path,
    size: int,
    effort: int,
    threads: int | None,
) -> None:
    """Invoke CubeEvil4's native texpack encoder."""
    cmd = [
        str(texpack_bin),
        "-in", str(in_dir),
        "-size", str(size),
        "-out", str(out_file),
        "-effort", str(effort),
    ]
    if threads and threads > 0:
        cmd += ["-threads", str(threads)]
    print(f"==> Running: {' '.join(cmd)}")
    subprocess.run(cmd, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Pack *_nrm.png and *_orm.png maps into companion CubeEvil4 .c4tex files."
    )
    parser.add_argument("pbr_dir", help="Folder containing generated *_nrm.png and *_orm.png files")
    parser.add_argument(
        "diffuse_pack",
        help="Path to your existing HD diffuse .c4tex pack (outputs will be placed next to it)",
    )
    parser.add_argument(
        "--size",
        type=int,
        choices=(256, 512, 1024),
        default=512,
        help="Max texture dimension for PBR maps (default: 512; 512 gives great relief & fast loads)",
    )
    parser.add_argument(
        "--effort",
        type=int,
        choices=(0, 1, 2),
        default=1,
        help="texpack ETC2 encoding effort 0=fast, 1=balanced, 2=best (default: 1)",
    )
    parser.add_argument("--threads", type=int, default=0, help="Worker threads (0 = texpack default)")
    parser.add_argument("--texpack", default=None, help="Explicit path to texpack binary")
    parser.add_argument("--skip-nrm", action="store_true", help="Skip packing _nrm.c4tex")
    parser.add_argument("--skip-orm", action="store_true", help="Skip packing _orm.c4tex")
    args = parser.parse_args()

    pbr_dir = Path(args.pbr_dir)
    if not pbr_dir.is_dir():
        sys.exit(f"Error: PBR directory does not exist: {pbr_dir}")

    diffuse_pack = Path(args.diffuse_pack)
    out_dir = diffuse_pack.parent if diffuse_pack.parent.exists() else Path(".")
    stem = diffuse_pack.stem if diffuse_pack.suffix.lower() == ".c4tex" else diffuse_pack.name
    nrm_out = out_dir / f"{stem}_nrm.c4tex"
    orm_out = out_dir / f"{stem}_orm.c4tex"

    texpack_bin = find_texpack(args.texpack)

    with tempfile.TemporaryDirectory(prefix="c4tex_pbr_") as tmp_root:
        tmp = Path(tmp_root)

        if not args.skip_nrm:
            nrm_stage = tmp / "nrm"
            nrm_stage.mkdir()
            n_nrm = stage_symlinks(pbr_dir, "_nrm.png", nrm_stage)
            print(f"==> Staged {n_nrm} normal map(s) -> {nrm_out}")
            if n_nrm > 0:
                run_texpack(texpack_bin, nrm_stage, nrm_out, args.size, args.effort, args.threads)
            else:
                print("    Warning: no *_nrm.png files found; skipping _nrm.c4tex")

        if not args.skip_orm:
            orm_stage = tmp / "orm"
            orm_stage.mkdir()
            n_orm = stage_symlinks(pbr_dir, "_orm.png", orm_stage)
            print(f"==> Staged {n_orm} ORM map(s) -> {orm_out}")
            if n_orm > 0:
                run_texpack(texpack_bin, orm_stage, orm_out, args.size, args.effort, args.threads)
            else:
                print("    Warning: no *_orm.png files found; skipping _orm.c4tex")

    print("\n==> Done! Companion PBR packs ready:")
    if nrm_out.is_file():
        print(f"    {nrm_out} ({nrm_out.stat().st_size / (1024*1024):.1f} MB)")
    if orm_out.is_file():
        print(f"    {orm_out} ({orm_out.stat().st_size / (1024*1024):.1f} MB)")


if __name__ == "__main__":
    main()