#!/usr/bin/env python3
"""
CubeEvil4 Minimal Data Stager & Safe Repository Cleanup Tool.

Defaults to --dry-run (read-only preview) on EVERY subcommand so nothing is
copied, moved, or deleted until you explicitly pass --apply.

Subcommands:
  stage : Copies ONLY the exact runtime files needed to run CubeEvil4
          (CubeEvil4, libCubeEvil4_shell.so, assets/, dereferenced modules/,
          settings.ini, data/re4_discs.c4pak, active re4_hd*.c4tex packs,
          env.hdr, data/memcard/, and optionally data/shader-cache/) into a
          clean standalone directory (e.g. ~/CubeEvil4-Game).
  clean : Tidies the repository while keeping ALL tool scripts:
          - Moves root-level helper/patch .py scripts into tools/legacy/
          - Deletes stray root clutter (27 MB backup_hdr, logs, temp.txt, etc.)
          - Deletes *.c4tex.bak / *.tmp and /tmp/re4_* diagnostic dumps
          - Optionally shrinks env.hdr (8K 99 MB -> 1024x512 ~1-2 MB)
          - Slims port/third_party/basis_universal (453 MB -> ~3 MB)
          - Appends safe ignore rules to .gitignore (preserving upstream rules)

Usage (from the CubeEvil4-Android repository root):
  python3 tools/stage_and_clean.py stage --dest ~/CubeEvil4-Game
  python3 tools/stage_and_clean.py stage --dest ~/CubeEvil4-Game --apply
  python3 tools/stage_and_clean.py clean
  python3 tools/stage_and_clean.py clean --apply
"""

import argparse
from pathlib import Path
import shutil
import subprocess
import sys

try:
    import numpy as np
    from PIL import Image
except ImportError:
    np = None
    Image = None

# ---------------------------------------------------------------------------
# Paths matching the CubeEvil4-Android desktop-linux layout
# ---------------------------------------------------------------------------
BUILD_DIR = Path("port/build/desktop-linux")
CORE_BUILD = Path("port/build/whole-x86_64-O2")
DATA_DIR = BUILD_DIR / "data"
TEX_DIR = DATA_DIR / "textures"
BASIS_DIR = Path("port/third_party/basis_universal")
GITIGNORE = Path(".gitignore")

REQUIRED_PACKS = (
    "re4_hd.c4tex",
    "re4_hd_nrm.c4tex",
    "re4_hd_orm.c4tex",
)

# Root-level patch/utility scripts preserved by moving into tools/legacy/
ROOT_SCRIPTS_TO_ARCHIVE = (
    "apply_bsdf_patch_and_run.py",
    "apply_principled_bsdf_v2_blurred_gtao.py",
    "apply_tier_1_modern_remaster_and_run.py",
    "apply_tier_2_5_depth_ssao_dynamic_flashlight_tier_1.py",
    "c4tex_unpacker_and_pbr_normal_orm_generator.py",
    "enable_ingame_pbr.py",
    "enable_live_bsdf_pbr.py",
    "enable_live_bsdf_pbr.py2",
    "enable_live_gtao.py",
)

# Stray temporary/backup files in the repo root safe to delete
ROOT_JUNK_FILES = (
    "backup_hdr",
    "CubeEvil4.log",
    "imgui.ini",
    "temp.txt",
    "re4_hd.txt",
    "help.txt",
    "settings.ini",
)

TMP_DIAG_DIRS = (
    Path("/tmp/re4_black_check"),
    Path("/tmp/re4_blue_check"),
    Path("/tmp/re4_gc_dump"),
)

GITIGNORE_BLOCK_MARKER = "# --- CubeEvil4 local data, packs & build outputs ---"
GITIGNORE_RULES = [
    "",
    GITIGNORE_BLOCK_MARKER,
    "port/build/",
    "build/",
    "dist/",
    "*.o",
    "*.a",
    "*.so",
    "*.dll",
    "*.exe",
    "*.iso",
    "*.rvz",
    "*.gcm",
    "*.c4pak",
    "*.c4tex",
    "*.c4tex.bak",
    "*.c4tex.tmp",
    "*.gci",
    "*.hdr",
    "*.sfd",
    "backup_hdr",
    "CubeEvil4*.log*",
    "imgui.ini",
    "/data/",
    "memcard/",
    "pbr_output/",
    "unpacked/",
    "__pycache__/",
    "*.pyc",
    "!assets/env.hdr",
    "",
]


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------
def fmt_size(n: int) -> str:
    if n >= 1024**3:
        return f"{n / (1024**3):.2f} GB"
    if n >= 1024**2:
        return f"{n / (1024**2):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


def path_size(p: Path, follow_symlinks: bool = False) -> int:
    """Return total byte size of a file or directory."""
    if not p.exists() and not p.is_symlink():
        return 0
    if p.is_symlink() and not follow_symlinks:
        return 0
    if p.is_file():
        return p.stat().st_size
    total = 0
    for item in p.rglob("*"):
        if item.is_file() and (follow_symlinks or not item.is_symlink()):
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return total


def shrink_radiance_hdr(src: Path, dst: Path, out_w: int = 1024, out_h: int = 512) -> tuple[int, int]:
    """Box-downsample a Radiance .hdr file to 1024x512 in linear float and write RLE RGBE."""
    if np is None or Image is None:
        raise RuntimeError("numpy and pillow are required to shrink env.hdr (pip install numpy pillow).")

    orig_sz = src.stat().st_size
    with src.open("rb") as f:
        magic = f.readline()
        if not magic.startswith((b"#?RADIANCE", b"#?RGBE")):
            raise RuntimeError(f"{src} does not appear to be a valid Radiance .hdr file.")
        while True:
            ln = f.readline()
            if not ln or ln in (b"\n", b"\r\n"):
                break
        res = f.readline().decode("ascii").strip().split()
        if len(res) < 4:
            raise RuntimeError(f"Unrecognized HDR resolution line in {src}: {res!r}")
        flip_y = res[0].startswith("+Y")
        h, w = int(res[1]), int(res[3])
        img = np.zeros((h, w, 3), dtype=np.float32)
        scan = np.zeros((w, 4), dtype=np.uint8)
        for y in range(h):
            hdr4 = f.read(4)
            if len(hdr4) < 4:
                raise RuntimeError(f"Unexpected EOF reading HDR scanline {y}/{h}.")
            if 8 <= w <= 0x7FFF and hdr4[0] == 2 and hdr4[1] == 2 and ((hdr4[2] << 8) | hdr4[3]) == w:
                for c in range(4):
                    x = 0
                    while x < w:
                        cnt = f.read(1)[0]
                        if cnt > 128:
                            run = cnt - 128
                            scan[x : x + run, c] = f.read(1)[0]
                            x += run
                        else:
                            scan[x : x + cnt, c] = np.frombuffer(f.read(cnt), dtype=np.uint8)
                            x += cnt
            else:
                scan[0] = np.frombuffer(hdr4, dtype=np.uint8)
                if w > 1:
                    scan[1:] = np.frombuffer(f.read((w - 1) * 4), dtype=np.uint8).reshape((w - 1, 4))
            dy = (h - 1 - y) if flip_y else y
            nz = scan[:, 3] > 0
            scale = np.zeros(w, dtype=np.float32)
            scale[nz] = np.ldexp(1.0, scan[nz, 3].astype(np.int32) - 136)
            img[dy] = (scan[:, :3].astype(np.float32) + 0.5) * scale[:, None]

    ch = [
        np.asarray(Image.fromarray(img[..., c], mode="F").resize((out_w, out_h), Image.Resampling.BOX), dtype=np.float32)
        for c in range(3)
    ]
    small = np.maximum(np.stack(ch, axis=-1), 0.0)

    mx = np.max(small, axis=-1)
    rgbe = np.zeros((out_h, out_w, 4), dtype=np.uint8)
    nz = mx >= 1e-32
    mant, exp = np.frexp(mx[nz])
    sc = (mant * 256.0 / mx[nz])[:, None]
    rgbe[nz, :3] = np.clip(small[nz] * sc, 0, 255).astype(np.uint8)
    rgbe[nz, 3] = np.clip(exp + 128, 0, 255).astype(np.uint8)

    tmp_dst = dst.with_suffix(".hdr.tmp")
    dst.parent.mkdir(parents=True, exist_ok=True)
    with tmp_dst.open("wb") as out:
        out.write(f"#?RADIANCE\nFORMAT=32-bit_rle_rgbe\n\n-Y {out_h} +X {out_w}\n".encode("ascii"))
        row_hdr = bytes([2, 2, (out_w >> 8) & 0xFF, out_w & 0xFF])
        for y in range(out_h):
            out.write(row_hdr)
            for c in range(4):
                col = rgbe[y, :, c].tobytes()
                for x in range(0, out_w, 128):
                    chunk = col[x : x + 128]
                    out.write(bytes([len(chunk)]) + chunk)
    tmp_dst.replace(dst)
    return orig_sz, dst.stat().st_size


# ---------------------------------------------------------------------------
# Subcommand 1: stage (copy ONLY required runtime files to standalone folder)
# ---------------------------------------------------------------------------
def resolve_runtime_so(soname: str) -> Path | None:
    """Find a needed .so in CORE_BUILD, BUILD_DIR, or via ldd on libCubeEvil4_shell.so."""
    for base in (CORE_BUILD, BUILD_DIR):
        cand = base / soname
        if cand.exists():
            return cand.resolve()
    shell_so = BUILD_DIR / "libCubeEvil4_shell.so"
    if shell_so.is_file() and shutil.which("ldd"):
        out = subprocess.run(["ldd", str(shell_so)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout
        for ln in out.splitlines():
            if soname in ln and "=>" in ln:
                p = Path(ln.split("=>", 1)[1].strip().split()[0])
                if p.exists():
                    return p.resolve()
    return None


def cmd_stage(args: argparse.Namespace) -> None:
    if not BUILD_DIR.is_dir():
        sys.exit(f"Error: missing {BUILD_DIR}. Run this script from the CubeEvil4-Android repository root.")

    dest = Path(args.dest).expanduser().resolve()
    dry = not args.apply
    tag = "[DRY-RUN]" if dry else "[COPY]"

    print(f"==> Staging minimal CubeEvil4 runtime -> {dest}  ({'DRY RUN' if dry else 'APPLYING'})")

    # Show what is currently inside data/textures so backups vs active packs are obvious
    if TEX_DIR.is_dir():
        print("\n  Current contents of port/build/desktop-linux/data/textures/:")
        for item in sorted(TEX_DIR.iterdir()):
            if item.is_file():
                keep = item.name in REQUIRED_PACKS or item.name == "env.hdr"
                mark = "KEEP" if keep else "skip"
                print(f"    [{mark}] {item.name:32s} {fmt_size(item.stat().st_size)}")

    # Build explicit copy plan: list of (src, dst, kind, note)
    plan: list[tuple[Path, Path, str, str]] = []

    for fname in ("CubeEvil4", "libCubeEvil4_shell.so", "settings.ini"):
        p = BUILD_DIR / fname
        if p.is_file():
            plan.append((p, dest / fname, "file", "runtime binary/config"))
        elif fname != "settings.ini":
            print(f"  [WARN] Required binary missing: {p}")

    # Core + SDL3 shared libraries required by libCubeEvil4_shell.so ($ORIGIN)
    for soname in ("libre4_main.so", "libre4_platform.so", "libSDL3.so.0"):
        so_path = resolve_runtime_so(soname)
        if so_path and so_path.is_file():
            plan.append((so_path, dest / soname, "file", "shared runtime library"))
        else:
            print(f"  [WARN] Could not find required shared library: {soname}")

    # Critical runtime directories: assets/ and dereferenced modules/ symlink!
    for dname, note in (("assets", "UI/shell assets"), ("modules", "compiled game core modules (dereferenced)")):
        p = BUILD_DIR / dname
        if p.exists():
            plan.append((p, dest / dname, "dir_deref", note))
        else:
            print(f"  [WARN] Runtime directory missing: {p}")

    # Base game archive
    pak = DATA_DIR / "re4_discs.c4pak"
    if pak.is_file():
        plan.append((pak, dest / "data" / "re4_discs.c4pak", "file", "deduplicated Disc 1+2 archive"))
    else:
        print(f"  [WARN] Missing {pak}!")

    # Required active texture packs
    for pack_name in REQUIRED_PACKS:
        p = TEX_DIR / pack_name
        if p.is_file():
            plan.append((p, dest / "data" / "textures" / pack_name, "file", "active HD/PBR texture pack"))
        else:
            print(f"  [WARN] Missing texture pack: {p}")

    # Environment HDRI (optionally downscale to 1024x512 when copying if > 5 MB)
    env_hdr = TEX_DIR / "env.hdr"
    if env_hdr.is_file():
        if args.shrink_hdr and env_hdr.stat().st_size > 5 * 1024 * 1024:
            plan.append((env_hdr, dest / "data" / "textures" / "env.hdr", "hdr_shrink", "HDRI (shrink 8K -> 1024x512)"))
        else:
            plan.append((env_hdr, dest / "data" / "textures" / "env.hdr", "file", "environment HDRI"))

    # Saves, language packs, and optional shader cache
    if (DATA_DIR / "memcard").is_dir():
        plan.append((DATA_DIR / "memcard", dest / "data" / "memcard", "dir", "saved games"))
    if (DATA_DIR / "packs").is_dir():
        plan.append((DATA_DIR / "packs", dest / "data" / "packs", "dir", "language packs"))
    if not args.no_shader_cache and (DATA_DIR / "shader-cache").is_dir():
        plan.append((DATA_DIR / "shader-cache", dest / "data" / "shader-cache", "dir", "Vulkan pipeline cache"))

    print("\n  Planned copies:")
    total_bytes = 0
    for src, dst, kind, note in plan:
        sz = path_size(src, follow_symlinks=(kind == "dir_deref"))
        est_sz = (2 * 1024 * 1024) if kind == "hdr_shrink" else sz
        total_bytes += est_sz
        print(f"    {tag} {str(src):58s} -> {dst.relative_to(dest)} ({fmt_size(sz)})  # {note}")

    print(f"\n  Estimated total standalone size: ~{fmt_size(total_bytes)}")

    if dry:
        print("\n==> Dry run complete (no files copied). Run again with --apply to copy.")
        return

    dest.mkdir(parents=True, exist_ok=True)
    for src, dst, kind, _ in plan:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if kind == "file":
            shutil.copy2(src, dst)
        elif kind == "hdr_shrink":
            b, a = shrink_radiance_hdr(src, dst, 1024, 512)
            print(f"    [hdr] downscaled {src.name}: {fmt_size(b)} -> {fmt_size(a)}")
        elif kind in ("dir", "dir_deref"):
            if dst.exists() or dst.is_symlink():
                if dst.is_symlink() or dst.is_file():
                    dst.unlink()
                else:
                    shutil.rmtree(dst)
            shutil.copytree(src.resolve() if kind == "dir_deref" else src, dst, symlinks=(kind == "dir"))

    final_sz = path_size(dest, follow_symlinks=True)
    print(f"\n==> Staged cleanly into {dest} (actual size: {fmt_size(final_sz)})!")
    print("    Verify it boots & loads your save BEFORE running repo cleanup:")
    print(f"      (cd \"{dest}\" && ./CubeEvil4)")


# ---------------------------------------------------------------------------
# Subcommand 2: clean (tidy repo root, remove backups/temp, slim basis_universal)
# ---------------------------------------------------------------------------
def update_gitignore(dry: bool) -> None:
    existing = GITIGNORE.read_text(encoding="utf-8") if GITIGNORE.is_file() else ""
    if GITIGNORE_BLOCK_MARKER in existing:
        print("    [skip] .gitignore already contains CubeEvil4 local ignore rules.")
        return
    tag = "[DRY-RUN]" if dry else "[EDIT]"
    print(f"    {tag} Append CubeEvil4 local data/build ignore rules to .gitignore (preserves upstream rules).")
    if not dry:
        sep = "" if (not existing or existing.endswith("\n")) else "\n"
        GITIGNORE.write_text(existing + sep + "\n".join(GITIGNORE_RULES), encoding="utf-8")


def cmd_clean(args: argparse.Namespace) -> None:
    if not Path("port").is_dir() or not Path("tools").is_dir():
        sys.exit("Error: run this script from the CubeEvil4-Android repository root.")

    dry = not args.apply
    tag_rm = "[DRY-RUN RM]" if dry else "[RM]"
    tag_mv = "[DRY-RUN MV]" if dry else "[MV]"
    reclaimed = 0

    print(f"==> Repository Cleanup ({'DRY RUN - no changes made' if dry else 'APPLYING CHANGES'})")

    # 1. Archive root-level helper/patch scripts into tools/legacy/ (keeps ALL tool scripts!)
    legacy_dir = Path("tools/legacy")
    print("\n  1. Organize root-level tool/patch scripts into tools/legacy/ (all preserved):")
    moved_any = False
    for name in ROOT_SCRIPTS_TO_ARCHIVE:
        p = Path(name)
        if p.is_file():
            moved_any = True
            dst = legacy_dir / name
            print(f"    {tag_mv} {p} -> {dst}")
            if not dry:
                legacy_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(p), str(dst))
    if not moved_any:
        print("    [skip] No root-level patch scripts left to move.")

    # 2. Remove stray root temp/log/backup files
    print("\n  2. Remove stray root temp/log/backup clutter:")
    removed_any = False
    for name in ROOT_JUNK_FILES:
        p = Path(name)
        if p.is_file():
            sz = p.stat().st_size
            reclaimed += sz
            removed_any = True
            print(f"    {tag_rm} {p} ({fmt_size(sz)})")
            if not dry:
                p.unlink()

    pycache = Path("__pycache__")
    if pycache.is_dir():
        sz = path_size(pycache)
        reclaimed += sz
        removed_any = True
        print(f"    {tag_rm} {pycache}/ ({fmt_size(sz)})")
        if not dry:
            shutil.rmtree(pycache)

    # Check root-level `data/` directory carefully — only remove if empty!
    root_data = Path("data")
    if root_data.is_dir():
        contents = list(root_data.iterdir())
        if not contents:
            removed_any = True
            print(f"    {tag_rm} {root_data}/ (empty directory)")
            if not dry:
                root_data.rmdir()
        else:
            print(f"    [KEEP] {root_data}/ is NOT empty ({len(contents)} item(s)) — left untouched for safety.")

    if not removed_any:
        print("    [skip] Repo root already clean.")

    # 3. Remove .c4tex.bak / .tmp backups and /tmp/re4_* diagnostic dumps
    print("\n  3. Remove old texture pack backups & /tmp diagnostic dumps:")
    bak_any = False
    if TEX_DIR.is_dir():
        for pat in ("*.bak", "*.tmp"):
            for p in sorted(TEX_DIR.glob(pat)):
                if p.is_file():
                    sz = p.stat().st_size
                    reclaimed += sz
                    bak_any = True
                    print(f"    {tag_rm} {p} ({fmt_size(sz)})")
                    if not dry:
                        p.unlink()
    for td in TMP_DIAG_DIRS:
        if td.is_dir():
            sz = path_size(td)
            reclaimed += sz
            bak_any = True
            print(f"    {tag_rm} {td} ({fmt_size(sz)})")
            if not dry:
                shutil.rmtree(td)
    if not bak_any:
        print("    [skip] No .bak/.tmp packs or /tmp dumps found.")

    # 4. Shrink env.hdr in build textures dir if still > 5 MB
    env_hdr = TEX_DIR / "env.hdr"
    print("\n  4. Check env.hdr size:")
    if env_hdr.is_file() and env_hdr.stat().st_size > 5 * 1024 * 1024:
        sz = env_hdr.stat().st_size
        reclaimed += max(0, sz - 2 * 1024 * 1024)
        print(f"    {'[DRY-RUN SHRINK]' if dry else '[SHRINK]'} {env_hdr} ({fmt_size(sz)} -> ~1.5 MB 1024x512)")
        if not dry:
            b, a = shrink_radiance_hdr(env_hdr, env_hdr, 1024, 512)
            print(f"    [ok] Shrunk env.hdr: {fmt_size(b)} -> {fmt_size(a)}")
    elif env_hdr.is_file():
        print(f"    [skip] {env_hdr} is already compact ({fmt_size(env_hdr.stat().st_size)}).")
    else:
        print(f"    [skip] {env_hdr} not present.")

    # 5. Slim port/third_party/basis_universal (453 MB -> ~3 MB)
    print("\n  5. Slim port/third_party/basis_universal (keep transcoder/, zstd/, LICENSE only):")
    if BASIS_DIR.is_dir() and not args.keep_basis_full:
        cur_sz = path_size(BASIS_DIR)
        has_bloat = any((BASIS_DIR / x).exists() for x in (".git", "webgl", "test_files", "encoder"))
        if has_bloat and (BASIS_DIR / "transcoder").is_dir() and (BASIS_DIR / "zstd").is_dir():
            keep_sz = (
                path_size(BASIS_DIR / "transcoder")
                + path_size(BASIS_DIR / "zstd")
                + ((BASIS_DIR / "LICENSE").stat().st_size if (BASIS_DIR / "LICENSE").is_file() else 0)
            )
            reclaimed += max(0, cur_sz - keep_sz)
            print(f"    {'[DRY-RUN SLIM]' if dry else '[SLIM]'} {BASIS_DIR}: {fmt_size(cur_sz)} -> {fmt_size(keep_sz)}")
            if not dry:
                tmp_min = BASIS_DIR.parent / "_basis_min_tmp"
                if tmp_min.exists():
                    shutil.rmtree(tmp_min)
                tmp_min.mkdir(parents=True)
                shutil.copytree(BASIS_DIR / "transcoder", tmp_min / "transcoder")
                shutil.copytree(BASIS_DIR / "zstd", tmp_min / "zstd")
                if (BASIS_DIR / "LICENSE").is_file():
                    shutil.copy2(BASIS_DIR / "LICENSE", tmp_min / "LICENSE")
                shutil.rmtree(BASIS_DIR)
                tmp_min.rename(BASIS_DIR)
                print(f"    [ok] Slimmed {BASIS_DIR} to {fmt_size(path_size(BASIS_DIR))}.")
                if BUILD_DIR.is_dir() and shutil.which("ninja"):
                    print("    [verify] Confirming CubeEvil4 still builds cleanly against slimmed basis_universal...")
                    subprocess.run(["ninja", "-C", str(BUILD_DIR), "CubeEvil4"], check=True)
        else:
            print(f"    [skip] {BASIS_DIR} is already slim ({fmt_size(cur_sz)}).")
    else:
        print("    [skip] Skipped basis_universal slimming.")

    # 6. Append safe rules to .gitignore
    print("\n  6. Protect Git from tracking large game/build files:")
    update_gitignore(dry)

    print(f"\n==> Estimated space reclaimed: ~{fmt_size(reclaimed)}")
    if dry:
        print("    Dry run complete (nothing changed). Pass --apply when ready to execute.")
    else:
        print("    Cleanup complete! Run `git status` to verify your working tree is spotless.")


def main() -> None:
    parser = argparse.ArgumentParser(description="CubeEvil4 minimal data stager & safe repo cleanup tool.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_stage = sub.add_parser("stage", help="Copy only the required runtime files into a clean standalone folder.")
    p_stage.add_argument("--dest", default=str(Path.home() / "CubeEvil4-Game"), help="Destination folder (default: ~/CubeEvil4-Game)")
    p_stage.add_argument("--no-shader-cache", action="store_true", help="Skip copying data/shader-cache (127 MB)")
    p_stage.add_argument("--no-shrink-hdr", dest="shrink_hdr", action="store_false", help="Do not downscale >5 MB env.hdr while staging")
    p_stage.add_argument("--apply", action="store_true", help="Actually copy files (default is dry-run preview)")
    p_stage.set_defaults(func=cmd_stage)

    p_clean = sub.add_parser("clean", help="Tidy repo root (keep all tools), remove backups/clutter, slim basis_universal, update .gitignore.")
    p_clean.add_argument("--keep-basis-full", action="store_true", help="Do not slim port/third_party/basis_universal")
    p_clean.add_argument("--apply", action="store_true", help="Actually perform cleanup (default is dry-run preview)")
    p_clean.set_defaults(func=cmd_clean)

    args = parser.parse_args()
    try:
        args.func(args)
    except subprocess.CalledProcessError as exc:
        sys.exit(f"Command failed with exit code {exc.returncode}.")
    except Exception as exc:
        sys.exit(f"Error: {exc}")


if __name__ == "__main__":
    main()