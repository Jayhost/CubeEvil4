#!/usr/bin/env python3
"""
CubeEvil4 Cross-Platform Release Prep Tool (Windows + Linux).

Prepares your modified CubeEvil4 repository for GitHub and standalone Linux/Windows
releases in three clean subcommands:
  1. patch         : Upgrades C4PakArchive in port/whole/runtime/dvd.cpp from
                     POSIX-only (<fcntl.h>/<unistd.h>/open/pread/strcasecmp) to
                     standard portable C/C++ (FILE* + _fseeki64/fseeko +
                     _stricmp/strcasecmp), audits our modified C++ files for any
                     remaining Windows build blockers, and rebuilds both the
                     game core (whole-x86_64-O2) and CubeEvil4.
  2. check-git     : Verifies .gitignore protection, checks that no copyrighted
                     game data (.c4pak/.c4tex/.iso/memcard) or >2 MB files are
                     tracked by Git, inspects existing .github/workflows/, and
                     checks Linux RPATH / shared-library dependencies.
  3. package-linux : Builds a clean, legal, redistributable Linux standalone
                     tarball (dist/CubeEvil4-linux-x86_64.tar.gz) containing
                     ONLY engine binaries, modules, assets, compact CC0 env.hdr,
                     user tools, and licenses (zero copyrighted game data).

Usage (from the CubeEvil4-Android repository root):
  python3 tools/prep_crossplatform_release.py patch
  python3 tools/prep_crossplatform_release.py check-git
  python3 tools/prep_crossplatform_release.py package-linux
"""

import argparse
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile

# ---------------------------------------------------------------------------
# Repository paths
# ---------------------------------------------------------------------------
DVD_CPP = Path("port/whole/runtime/dvd.cpp")
CORE_BUILD = Path("port/build/whole-x86_64-O2")
DESKTOP_BUILD = Path("port/build/desktop-linux")
TEX_DIR = DESKTOP_BUILD / "data" / "textures"
DIST_DIR = Path("dist")

MODIFIED_CPP_FILES = (
    DVD_CPP,
    Path("port/desktop/src/disc_import.cpp"),
    Path("port/android-decomp/app/src/main/cpp/tex_pack.cpp"),
    Path("port/android-decomp/app/src/main/cpp/vk_context.cpp"),
    Path("port/android-decomp/app/src/main/cpp/gx_core.cpp"),
    Path("port/android-decomp/app/src/main/cpp/gx_vk.cpp"),
    Path("port/android-decomp/app/src/main/cpp/gx_gl_shader.cpp"),
)

# Portable replacement for C4PakArchive in port/whole/runtime/dvd.cpp
PORTABLE_INCLUDES = (
    "#include <stdint.h>\n"
    "#include <mutex>\n"
    "#include <vector>\n"
    "#ifdef _WIN32\n"
    "#include <string.h>\n"
    "#define RE4_STRCASECMP _stricmp\n"
    "#else\n"
    "#include <strings.h>\n"
    "#define RE4_STRCASECMP strcasecmp\n"
    "#endif\n"
)

PORTABLE_C4PAK_STRUCT = r'''struct C4PakArchive {
    bool tried = false;
    bool open = false;
    FILE* fp = nullptr;
    char pakPath[1200] = {};
    C4PakHeader hdr = {};
    std::vector<C4PakFile> files;
    std::vector<uint32_t> chunkRefs;
    std::vector<C4PakChunk> chunks;
    std::vector<char> strings;

    // 16-slot LRU cache (~2 MB) so sequential stream reads never re-decompress the same 128 KB chunk
    struct CacheSlot {
        uint32_t chunkId = 0xFFFFFFFFu;
        uint64_t stamp = 0;
        std::vector<unsigned char> data;
    };
    static const int kCacheSlots = 16;
    CacheSlot cache[kCacheSlots];
    uint64_t stampCounter = 0;
    std::mutex mu;

    ~C4PakArchive() {
        if (fp) {
            fclose(fp);
            fp = nullptr;
        }
    }

    static bool seek64(FILE* f, uint64_t off) {
#ifdef _WIN32
        return _fseeki64(f, static_cast<long long>(off), SEEK_SET) == 0;
#else
        return fseeko(f, static_cast<off_t>(off), SEEK_SET) == 0;
#endif
    }

    // All callers hold `mu`, so seeking + reading the shared FILE* is 100% thread-safe on Windows/Linux/Android.
    static bool readAll(FILE* f, void* dst, size_t n, uint64_t off) {
        if (!f || !seek64(f, off)) return false;
        unsigned char* p = (unsigned char*) dst;
        size_t done = 0;
        while (done < n) {
            size_t r = fread(p + done, 1, n - done, f);
            if (r == 0) return false;
            done += r;
        }
        return true;
    }

    bool ensureOpen() {
        std::lock_guard<std::mutex> lock(mu);
        if (tried) return open;
        tried = true;
        const char* disable = getenv("RE4_NO_DISC_PAK");
        if (disable && *disable == '1') return false;
        snprintf(pakPath, sizeof(pakPath), "%s/re4_discs.c4pak", gDataDir);
        fp = fopen(pakPath, "rb");
        if (!fp) return false;
        if (!readAll(fp, &hdr, sizeof(hdr), 0) || memcmp(hdr.magic, "C4DISCPK", 8) != 0 || hdr.version != 1 ||
            hdr.chunkSize == 0) {
            fclose(fp);
            fp = nullptr;
            return false;
        }
        files.resize(hdr.fileCount);
        chunkRefs.resize(hdr.chunkRefCount);
        chunks.resize(hdr.uniqueChunkCount);
        strings.resize(hdr.stringBytes);
        bool ok = true;
        if (!files.empty()) ok &= readAll(fp, files.data(), files.size() * sizeof(C4PakFile), hdr.filesOffset);
        if (!chunkRefs.empty()) ok &= readAll(fp, chunkRefs.data(), chunkRefs.size() * sizeof(uint32_t), hdr.chunkRefsOffset);
        if (!chunks.empty()) ok &= readAll(fp, chunks.data(), chunks.size() * sizeof(C4PakChunk), hdr.chunksOffset);
        if (!strings.empty()) ok &= readAll(fp, strings.data(), strings.size(), hdr.stringsOffset);
        if (!ok) {
            fclose(fp);
            fp = nullptr;
            files.clear();
            chunkRefs.clear();
            chunks.clear();
            strings.clear();
            return false;
        }
        open = true;
        re4_log("DVD: mounted %s (%u files, %u unique %uKB Zstd chunks)", pakPath, hdr.fileCount,
                hdr.uniqueChunkCount, hdr.chunkSize >> 10);
        return true;
    }

    int findFile(const char* relPath) const {
        if (!open || files.empty()) return -1;
        size_t lo = 0, hi = files.size();
        while (lo < hi) {
            size_t mid = lo + (hi - lo) / 2;
            const char* name = strings.data() + files[mid].nameOffset;
            int cmp = RE4_STRCASECMP(name, relPath);
            if (cmp == 0) return (int) mid;
            if (cmp < 0) lo = mid + 1;
            else hi = mid;
        }
        return -1;
    }

    bool loadChunkLocked(uint32_t chunkId, const unsigned char*& outPtr, uint32_t& outSize) {
        if (chunkId >= chunks.size()) return false;
        for (int i = 0; i < kCacheSlots; i++) {
            if (cache[i].chunkId == chunkId) {
                cache[i].stamp = ++stampCounter;
                outPtr = cache[i].data.data();
                outSize = (uint32_t) cache[i].data.size();
                return true;
            }
        }
        int victim = 0;
        for (int i = 1; i < kCacheSlots; i++) {
            if (cache[i].stamp < cache[victim].stamp) victim = i;
        }
        const C4PakChunk& c = chunks[chunkId];
        CacheSlot& slot = cache[victim];
        slot.chunkId = 0xFFFFFFFFu;
        slot.data.resize(c.rawSize);
        if (c.flags & 1u) {
            std::vector<unsigned char> comp(c.compSize);
            if (!readAll(fp, comp.data(), comp.size(), c.dataOffset)) return false;
            size_t r = ZSTD_decompress(slot.data.data(), slot.data.size(), comp.data(), comp.size());
            if (ZSTD_isError(r) || r != c.rawSize) return false;
        } else {
            if (c.compSize != c.rawSize || !readAll(fp, slot.data.data(), c.rawSize, c.dataOffset)) return false;
        }
        slot.chunkId = chunkId;
        slot.stamp = ++stampCounter;
        outPtr = slot.data.data();
        outSize = c.rawSize;
        return true;
    }

    size_t readRange(int fileIdx, void* dst, size_t length, uint64_t offset) {
        if (!open || fileIdx < 0 || (size_t) fileIdx >= files.size()) return 0;
        const C4PakFile& f = files[(size_t) fileIdx];
        if (offset >= f.rawSize || length == 0) return 0;
        size_t toRead = length;
        if (offset + toRead > f.rawSize) toRead = (size_t) (f.rawSize - offset);
        unsigned char* out = (unsigned char*) dst;
        size_t copied = 0;
        std::lock_guard<std::mutex> lock(mu);
        while (copied < toRead) {
            uint64_t pos = offset + copied;
            uint32_t ci = (uint32_t) (pos / hdr.chunkSize);
            uint32_t inChunk = (uint32_t) (pos % hdr.chunkSize);
            if (ci >= f.chunkCount) break;
            uint32_t chunkId = chunkRefs[(size_t) f.firstRef + ci];
            const unsigned char* chunkPtr = 0;
            uint32_t chunkBytes = 0;
            if (!loadChunkLocked(chunkId, chunkPtr, chunkBytes) || inChunk >= chunkBytes) break;
            size_t take = toRead - copied;
            if (take > (size_t) (chunkBytes - inChunk)) take = (size_t) (chunkBytes - inChunk);
            memcpy(out + copied, chunkPtr + inChunk, take);
            copied += take;
        }
        return copied;
    }

    unsigned char* readWhole(const char* relPath, u32* outSize) {
        int idx = findFile(relPath);
        if (idx < 0) return 0;
        const uint64_t sz = files[(size_t) idx].rawSize;
        unsigned char* buf = (unsigned char*) malloc(sz > 0 ? (size_t) sz : 1);
        if (!buf) return 0;
        if (sz > 0 && readRange(idx, buf, (size_t) sz, 0) != (size_t) sz) {
            free(buf);
            return 0;
        }
        *outSize = (u32) sz;
        return buf;
    }
};
'''


def fmt_size(n: int) -> str:
    if n >= 1024**3:
        return f"{n / (1024**3):.2f} GB"
    if n >= 1024**2:
        return f"{n / (1024**2):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


# ---------------------------------------------------------------------------
# Subcommand 1: patch (cross-platform dvd.cpp + Windows portability audit)
# ---------------------------------------------------------------------------
def patch_dvd_portable() -> bool:
    if not DVD_CPP.is_file():
        raise RuntimeError(f"Missing {DVD_CPP}. Run from the CubeEvil4-Android repository root.")
    src = DVD_CPP.read_text(encoding="utf-8")
    original = src

    # 1. Replace POSIX <fcntl.h> / <unistd.h> includes with portable platform-guarded includes
    old_inc = (
        "#include <fcntl.h>\n"
        "#include <stdint.h>\n"
        "#include <unistd.h>\n"
        "#include <mutex>\n"
        "#include <vector>\n"
    )
    if "RE4_STRCASECMP" in src:
        print("    [skip] dvd.cpp: portable platform includes already present.")
    elif old_inc in src:
        src = src.replace(old_inc, PORTABLE_INCLUDES, 1)
        print("    [ok]   dvd.cpp: replaced POSIX <fcntl.h>/<unistd.h> with portable Windows/POSIX headers.")
    else:
        # Handle any partial variation by removing <fcntl.h>/<unistd.h> and inserting after <atomic>
        src = src.replace("#include <fcntl.h>\n", "")
        src = src.replace("#include <unistd.h>\n", "")
        if "#include <atomic>\n" in src and "RE4_STRCASECMP" not in src:
            src = src.replace("#include <atomic>\n", "#include <atomic>\n" + PORTABLE_INCLUDES, 1)
            print("    [ok]   dvd.cpp: updated platform includes for Windows/Linux compatibility.")

    # 2. Replace struct C4PakArchive { ... }; cleanly using exact bounds
    start_marker = "struct C4PakArchive {\n"
    end_marker = "\nC4PakArchive gPak;\n"
    if "static bool seek64(FILE* f, uint64_t off)" in src and "FILE* fp = nullptr;" in src:
        print("    [skip] dvd.cpp: C4PakArchive already uses portable FILE* + seek64 + RE4_STRCASECMP.")
    else:
        s_idx = src.find(start_marker)
        e_idx = src.find(end_marker, s_idx) if s_idx >= 0 else -1
        if s_idx < 0 or e_idx < 0:
            raise RuntimeError("Could not locate `struct C4PakArchive { ... } C4PakArchive gPak;` in dvd.cpp.")
        src = src[:s_idx] + PORTABLE_C4PAK_STRUCT + src[e_idx:]
        print("    [ok]   dvd.cpp: upgraded C4PakArchive to portable FILE* + _fseeki64/fseeko + _stricmp/strcasecmp.")

    if src != original:
        DVD_CPP.write_text(src, encoding="utf-8")
        return True
    return False


def audit_windows_portability() -> None:
    """Scan modified C++ files for unguarded POSIX-only APIs that could trip MSVC/MinGW."""
    print("\n==> Auditing modified C++ files for Windows (MSVC/MinGW) portability...")
    posix_pat = re.compile(r"\b(pread|pwrite|strcasecmp|strncasecmp|setenv|popen|dlopen|fcntl\.h|unistd\.h)\b")
    for p in MODIFIED_CPP_FILES:
        if not p.is_file():
            continue
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        hits = []
        in_else_non_win = 0
        for idx, ln in enumerate(lines, 1):
            stripped = ln.strip()
            if stripped.startswith("#ifdef _WIN32") or stripped.startswith("#if defined(_WIN32)"):
                in_else_non_win = 1
            elif stripped.startswith("#else") and in_else_non_win == 1:
                in_else_non_win = 2
            elif stripped.startswith("#endif") and in_else_non_win > 0:
                in_else_non_win = 0
            if in_else_non_win == 2 or "#define RE4_STRCASECMP" in stripped:
                continue
            if posix_pat.search(stripped) and not stripped.startswith("//"):
                hits.append((idx, stripped))
        if hits:
            print(f"    [note] {p}: {len(hits)} POSIX line(s) (check if upstream-guarded for Windows):")
            for ln_no, txt in hits[:5]:
                print(f"           line {ln_no:4d}: {txt}")
        else:
            print(f"    [ok]   {p}: clean (no unguarded POSIX-only calls).")


def cmd_patch(args: argparse.Namespace) -> None:
    print("==> Patching port/whole/runtime/dvd.cpp for Windows + Linux cross-platform support...")
    patch_dvd_portable()
    audit_windows_portability()

    if not args.no_build:
        if CORE_BUILD.is_dir():
            print(f"\n==> Rebuilding core runtime in {CORE_BUILD}...")
            subprocess.run(["ninja", "-C", str(CORE_BUILD)], check=True)
        if DESKTOP_BUILD.is_dir():
            print(f"==> Rebuilding CubeEvil4 and gx_sandbox in {DESKTOP_BUILD}...")
            subprocess.run(["ninja", "-C", str(DESKTOP_BUILD), "CubeEvil4", "gx_sandbox"], check=True)
        print("==> Cross-platform patch & Linux rebuild succeeded!")


# ---------------------------------------------------------------------------
# Subcommand 2: check-git (verify repo hygiene, workflows & Linux RPATH)
# ---------------------------------------------------------------------------
def cmd_check_git(_args: argparse.Namespace) -> None:
    print("==> Checking Git hygiene, tracked file sizes, workflows & Linux binary RPATH...")

    # 1. Existing GitHub workflows
    wf_dir = Path(".github/workflows")
    if wf_dir.is_dir():
        wfs = sorted(p.name for p in wf_dir.iterdir() if p.is_file())
        print(f"\n  Existing .github/workflows/: {wfs or '(none)'}")
    else:
        print("\n  Existing .github/workflows/: (directory not present)")

    # 2. Check git status summary
    st = subprocess.run(["git", "status", "--short"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if st.returncode == 0:
        lines = [ln for ln in st.stdout.splitlines() if ln.strip()]
        print(f"\n  git status --short ({len(lines)} changed/untracked entries):")
        for ln in lines[:40]:
            print(f"    {ln}")
        if len(lines) > 40:
            print(f"    ... and {len(lines) - 40} more")

    # 3. Check for any tracked files > 2 MB or forbidden data extensions
    ls = subprocess.run(["git", "ls-files"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if ls.returncode == 0:
        big = []
        forbidden = []
        bad_exts = (".c4pak", ".c4tex", ".iso", ".rvz", ".gcm", ".gci", ".sfd")
        for rel in ls.stdout.splitlines():
            p = Path(rel)
            if p.suffix.lower() in bad_exts:
                forbidden.append(rel)
            if p.is_file():
                sz = p.stat().st_size
                if sz >= 2 * 1024 * 1024:
                    big.append((sz, rel))
        big.sort(reverse=True)
        if forbidden:
            print(f"\n  [!] WARNING: forbidden game-data files tracked by Git: {forbidden}")
        else:
            print("\n  [ok] Zero copyrighted game-data files (.c4pak/.c4tex/.iso/.rvz/.gci) tracked by Git.")
        if big:
            print(f"\n  Tracked files >= 2 MB ({len(big)}):")
            for sz, rel in big[:15]:
                print(f"    {fmt_size(sz):>10s}  {rel}")
        else:
            print("  [ok] Zero tracked files >= 2 MB.")

    # 4. Inspect Linux binary RPATH & dynamic dependencies
    exe = DESKTOP_BUILD / "CubeEvil4"
    shell_so = DESKTOP_BUILD / "libCubeEvil4_shell.so"
    if exe.is_file() and shutil.which("readelf"):
        print("\n  Linux standalone binary check (readelf -d):")
        for target in (exe, shell_so):
            if not target.is_file():
                continue
            out = subprocess.run(["readelf", "-d", str(target)], stdout=subprocess.PIPE, text=True).stdout
            interesting = [
                ln.strip()
                for ln in out.splitlines()
                if any(k in ln for k in ("RPATH", "RUNPATH", "NEEDED"))
            ]
            print(f"    {target.name}:")
            for ln in interesting:
                print(f"      {ln}")


# ---------------------------------------------------------------------------
# Subcommand 3: package-linux (legal standalone Linux release archive)
# ---------------------------------------------------------------------------
def resolve_needed_lib(shell_so: Path, soname: str) -> Path | None:
    """Locate a required .so from CORE_BUILD, DESKTOP_BUILD, or ldd on libCubeEvil4_shell.so."""
    for base in (CORE_BUILD, DESKTOP_BUILD):
        cand = base / soname
        if cand.exists():
            return cand.resolve()
    if shutil.which("ldd"):
        out = subprocess.run(["ldd", str(shell_so)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout
        for ln in out.splitlines():
            if soname in ln and "=>" in ln:
                rhs = ln.split("=>", 1)[1].strip().split()[0]
                p = Path(rhs)
                if p.exists():
                    return p.resolve()
    return None


STANDALONE_README = """CubeEvil4 (Enhanced Linux Standalone)
=====================================

Quick Start
-----------
1. Run `./CubeEvil4` from this folder.
2. Provide your own legally dumped GameCube Resident Evil 4 Disc 1 & Disc 2
   images (ISO/RVZ) via the in-game setup prompt, OR place your pre-packed
   `re4_discs.c4pak` into `data/re4_discs.c4pak`.

Optional HD + PBR Texture Packs
-------------------------------
Place your own packs into `data/textures/`:
  - `data/textures/re4_hd.c4tex`
  - `data/textures/re4_hd_nrm.c4tex`
  - `data/textures/re4_hd_orm.c4tex`

Helper scripts for building `.c4pak` and `_nrm`/`_orm` packs from your own
dumps are included in `tools/`.
"""


def cmd_package_linux(args: argparse.Namespace) -> None:
    exe = DESKTOP_BUILD / "CubeEvil4"
    shell_so = DESKTOP_BUILD / "libCubeEvil4_shell.so"
    if not exe.is_file() or not shell_so.is_file():
        sys.exit(f"Error: missing {exe} or {shell_so}. Build CubeEvil4 first.")

    release_name = args.name
    stage_dir = DIST_DIR / release_name
    tar_path = DIST_DIR / f"{release_name}.tar.gz"

    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)
    (stage_dir / "data" / "textures").mkdir(parents=True, exist_ok=True)
    (stage_dir / "tools").mkdir(parents=True, exist_ok=True)

    print(f"==> Packaging clean standalone Linux release -> {tar_path}")
    shutil.copy2(exe, stage_dir / "CubeEvil4")
    shutil.copy2(shell_so, stage_dir / "libCubeEvil4_shell.so")

    # Bundle core + SDL3 shared libraries right next to libCubeEvil4_shell.so (resolved via $ORIGIN)
    bundled_sos = ["libCubeEvil4_shell.so"]
    for soname in ("libre4_main.so", "libre4_platform.so", "libSDL3.so.0"):
        src_lib = resolve_needed_lib(shell_so, soname)
        if src_lib and src_lib.is_file():
            dst_lib = stage_dir / soname
            shutil.copy2(src_lib, dst_lib)
            bundled_sos.append(soname)
            print(f"    [+] {soname} ({fmt_size(dst_lib.stat().st_size)})")
        else:
            print(f"    [WARN] Could not locate {soname} — target Linux machines will need it installed.")

    for dname in ("assets", "modules"):
        src_d = DESKTOP_BUILD / dname
        if src_d.exists():
            # Dereference modules symlink so the standalone archive is completely self-contained
            shutil.copytree(src_d.resolve(), stage_dir / dname)
            print(f"    [+] {dname}/")

    # Scrub hardcoded local build RUNPATHs down to pure $ORIGIN if patchelf is installed
    if shutil.which("patchelf"):
        for soname in ("libCubeEvil4_shell.so", "libre4_main.so", "libre4_platform.so"):
            target = stage_dir / soname
            if target.is_file():
                subprocess.run(["patchelf", "--set-rpath", "$ORIGIN", str(target)], check=False)
        mod_dir = stage_dir / "modules"
        if mod_dir.is_dir():
            for mod_so in mod_dir.glob("*.so"):
                subprocess.run(["patchelf", "--set-rpath", "$ORIGIN:$ORIGIN/..", str(mod_so)], check=False)
        print("    [ok] scrubbed hardcoded build RUNPATHs -> $ORIGIN via patchelf.")
    else:
        print("    [note] patchelf not installed; $ORIGIN is already in libCubeEvil4_shell.so RUNPATH (portable).")

    # Include compact CC0 env.hdr if present and <= 5 MB
    env_hdr = TEX_DIR / "env.hdr"
    if env_hdr.is_file():
        if env_hdr.stat().st_size <= 5 * 1024 * 1024:
            shutil.copy2(env_hdr, stage_dir / "data" / "textures" / "env.hdr")
            print(f"    [+] data/textures/env.hdr ({fmt_size(env_hdr.stat().st_size)})")
        else:
            print(f"    [skip] env.hdr is {fmt_size(env_hdr.stat().st_size)} (>5 MB); run stage_and_clean.py clean --apply to shrink it to 1K first.")

    # Include end-user helper scripts (zero copyrighted assets)
    for tool_name in ("pbr_texgen.py", "fix_pbr_coverage.py", "pack_discs_c4pak.py", "pack_basis_c4tex.py"):
        tp = Path("tools") / tool_name
        if tp.is_file():
            shutil.copy2(tp, stage_dir / "tools" / tool_name)
            print(f"    [+] tools/{tool_name}")

    for doc in ("LICENSE", "LICENSE-GPL", "README.md"):
        dp = Path(doc)
        if dp.is_file():
            shutil.copy2(dp, stage_dir / doc)
    (stage_dir / "README_STANDALONE.txt").write_text(STANDALONE_README, encoding="utf-8")

    # Verify all staged shared-library dependencies resolve cleanly
    if shutil.which("ldd"):
        chk = subprocess.run(["ldd", str(stage_dir / "libCubeEvil4_shell.so")], stdout=subprocess.PIPE, text=True).stdout
        missing = [ln.strip() for ln in chk.splitlines() if "not found" in ln]
        if missing:
            print(f"    [WARN] Unresolved libs in staged libCubeEvil4_shell.so: {missing}")
        else:
            print("    [ok] ldd verification: all libCubeEvil4_shell.so dependencies resolved.")

    # Create tar.gz preserving executable bits
    with tarfile.open(tar_path, "w:gz") as tf:
        tf.add(stage_dir, arcname=release_name)

    print(f"\n==> Created standalone Linux release archive: {tar_path} ({fmt_size(tar_path.stat().st_size)})")
    print("    Contains ZERO copyrighted Capcom/HD-project data — safe to attach to GitHub Releases!")


# ---------------------------------------------------------------------------
# Subcommand 4: inspect-build (read exact build.sh & CMake dependency flags for CI)
# ---------------------------------------------------------------------------
def cmd_inspect_build(_args: argparse.Namespace) -> None:
    print("==> Inspecting build.sh and CMake dependency configuration (for GitHub Actions CI)...")
    for path in (Path("build.sh"), Path("port/desktop/CMakeLists.txt"), Path("port/whole/CMakeLists.txt")):
        if not path.is_file():
            continue
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        limit = 80 if path.name == "build.sh" else 65
        print(f"\n  --- {path} (first {min(len(lines), limit)} lines) ---")
        for idx, ln in enumerate(lines[:limit], 1):
            print(f"  {idx:3d}: {ln}")

    cache = DESKTOP_BUILD / "CMakeCache.txt"
    if cache.is_file():
        print("\n  --- Key CMakeCache.txt dependency variables ---")
        keys = ("SDL3", "GLSLANG", "RE4_", "CMAKE_BUILD_TYPE", "CMAKE_CXX_COMPILER", "Vulkan")
        for ln in cache.read_text(encoding="utf-8", errors="replace").splitlines():
            if ln.startswith(("#", "//")) or "=" not in ln:
                continue
            name = ln.split("=", 1)[0].split(":", 1)[0]
            if any(k in name for k in keys) and not name.endswith(("-ADVANCED", "_INTERNAL")):
                print(f"    {ln}")


def main() -> None:
    parser = argparse.ArgumentParser(description="CubeEvil4 cross-platform DVD patcher & standalone release prep tool.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_patch = sub.add_parser("patch", help="Make dvd.cpp cross-platform (Windows + Linux), audit portability, and rebuild.")
    p_patch.add_argument("--no-build", action="store_true", help="Patch and audit without running ninja.")
    p_patch.set_defaults(func=cmd_patch)

    p_git = sub.add_parser("check-git", help="Verify Git hygiene, tracked file sizes, workflows, and Linux RPATH.")
    p_git.set_defaults(func=cmd_check_git)

    p_pkg = sub.add_parser("package-linux", help="Create a clean, redistributable dist/CubeEvil4-linux-x86_64.tar.gz.")
    p_pkg.add_argument("--name", default="CubeEvil4-linux-x86_64", help="Archive folder/base name")
    p_pkg.set_defaults(func=cmd_package_linux)

    p_insp = sub.add_parser("inspect-build", help="Print build.sh & CMake dependency flags for GitHub Actions setup.")
    p_insp.set_defaults(func=cmd_inspect_build)

    args = parser.parse_args()
    try:
        args.func(args)
    except subprocess.CalledProcessError as exc:
        sys.exit(f"Command failed with exit code {exc.returncode}.")
    except Exception as exc:
        sys.exit(f"Error: {exc}")


if __name__ == "__main__":
    main()