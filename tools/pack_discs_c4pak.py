#!/usr/bin/env python3
"""
CubeEvil4 Base Game Disc Archive (.c4pak) Packer, Verifier & DVD Runtime Patcher (Phase 3).

Merges Disc 1 + Disc 2 into a single deduplicated, random-access Zstd archive
(<data>/re4_discs.c4pak) read directly by port/whole/runtime/dvd.cpp:
  1. 128 KB Content-Addressed Chunk Deduplication: eliminates all ~962 MB of
     duplicate files across Disc 1 & Disc 2 PLUS any identical 128 KB blocks
     inside partially-shared archives.
  2. Independent Zstd Compression per 128 KB Chunk: supports instant O(1) random
     seeking for audio streams (.sbb/.das), FMVs (.sfd), and room part tables
     (.dat/.drs), paired with a 16-chunk (2 MB) LRU RAM cache in dvd.cpp.
  3. 100% Transparent & Reversible: if <data>/re4_discs.c4pak exists (and
     RE4_NO_DISC_PAK!=1), dvd.cpp mounts it automatically—even after loose
     disc1/disc2 folders are removed. Language packs continue to work normally.

Usage (from the CubeEvil4-Android repository root):
  # Step 1: Patch port/whole/runtime/dvd.cpp + CMakeLists.txt and rebuild core + CubeEvil4
  python3 tools/pack_discs_c4pak.py patch

  # Step 2: Pack data/disc1 + data/disc2 -> data/re4_discs.c4pak
  python3 tools/pack_discs_c4pak.py pack port/build/desktop-linux/data --level 12

  # Step 3: Verify every single file byte-for-byte against disc1/disc2
  python3 tools/pack_discs_c4pak.py verify port/build/desktop-linux/data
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

try:
    import zstandard as zstd_mod
except ImportError:
    zstd_mod = None

# ---------------------------------------------------------------------------
# .c4pak v1 binary format constants (shared with port/whole/runtime/dvd.cpp)
# ---------------------------------------------------------------------------
PAK_MAGIC = b"C4DISCPK"
PAK_VERSION = 1
PAK_HEADER_FMT = "<8sIIIIIIQQQQ"  # 64 bytes
PAK_FILE_FMT = "<IIIIQ"           # 24 bytes: nameOffset, firstRef, chunkCount, reserved, rawSize
PAK_CHUNK_FMT = "<QIIII"          # 24 bytes: dataOffset, compSize, rawSize, flags, reserved
PAK_FLAG_ZSTD = 1 << 0
PAK_ALIGN = 16

DVD_CPP = Path("port/whole/runtime/dvd.cpp")
WHOLE_CMAKE = Path("port/whole/CMakeLists.txt")
DISC_IMPORT_CPP = Path("port/desktop/src/disc_import.cpp")
CORE_BUILD = Path("port/build/whole-x86_64-O2")
DESKTOP_BUILD = Path("port/build/desktop-linux")


def align_up(n: int, align: int = PAK_ALIGN) -> int:
    return (n + align - 1) & ~(align - 1)


def fmt_size(n: int) -> str:
    if n >= 1024**3:
        return f"{n / (1024**3):.2f} GB"
    return f"{n / (1024**2):.1f} MB"


def get_zstd_backend() -> str:
    if zstd_mod is not None:
        return "python"
    if shutil.which("zstd"):
        return "cli"
    sys.exit(
        "Error: neither Python 'zstandard' nor 'zstd' CLI was found.\n"
        "Install with: pip install zstandard   (or: sudo apt install zstd)"
    )


def zstd_compress(raw: bytes, level: int, backend: str) -> bytes:
    if backend == "python":
        return zstd_mod.ZstdCompressor(level=level).compress(raw)
    proc = subprocess.run(
        ["zstd", f"-{level}", "--no-check", "-q", "-c"],
        input=raw,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return proc.stdout


def zstd_decompress(comp: bytes, raw_len: int, backend: str) -> bytes:
    if backend == "python":
        return zstd_mod.ZstdDecompressor().decompress(comp, max_output_size=raw_len)
    proc = subprocess.run(
        ["zstd", "-d", "-q", "-c"],
        input=comp,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return proc.stdout


# ---------------------------------------------------------------------------
# Engine patcher (port/whole/CMakeLists.txt + port/whole/runtime/dvd.cpp)
# ---------------------------------------------------------------------------
C4PAK_TOP_INCLUDES = (
    "#include <fcntl.h>\n"
    "#include <stdint.h>\n"
    "#include <unistd.h>\n"
    "#include <mutex>\n"
    "#include <vector>\n"
)

C4PAK_CPP_BLOCK = r'''
// ---- Deduplicated Chunked Zstd Disc Archive (.c4pak) reader ----
extern "C" {
size_t ZSTD_decompress(void* dst, size_t dstCapacity, const void* src, size_t compressedSize);
unsigned ZSTD_isError(size_t code);
}

struct C4PakHeader {
    char magic[8];
    uint32_t version;
    uint32_t chunkSize;
    uint32_t fileCount;
    uint32_t chunkRefCount;
    uint32_t uniqueChunkCount;
    uint32_t stringBytes;
    uint64_t filesOffset;
    uint64_t chunkRefsOffset;
    uint64_t chunksOffset;
    uint64_t stringsOffset;
};
static_assert(sizeof(C4PakHeader) == 64, "C4PakHeader layout");

struct C4PakFile {
    uint32_t nameOffset;
    uint32_t firstRef;
    uint32_t chunkCount;
    uint32_t reserved;
    uint64_t rawSize;
};
static_assert(sizeof(C4PakFile) == 24, "C4PakFile layout");

struct C4PakChunk {
    uint64_t dataOffset;
    uint32_t compSize;
    uint32_t rawSize;
    uint32_t flags;
    uint32_t reserved;
};
static_assert(sizeof(C4PakChunk) == 24, "C4PakChunk layout");

struct C4PakArchive {
    bool tried = false;
    bool open = false;
    int fd = -1;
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

    static bool preadAll(int fd, void* dst, size_t n, uint64_t off) {
        unsigned char* p = (unsigned char*) dst;
        size_t done = 0;
        while (done < n) {
            ssize_t r = pread(fd, p + done, n - done, (off_t) (off + done));
            if (r <= 0) return false;
            done += (size_t) r;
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
        fd = ::open(pakPath, O_RDONLY);
        if (fd < 0) return false;
        if (!preadAll(fd, &hdr, sizeof(hdr), 0) || memcmp(hdr.magic, "C4DISCPK", 8) != 0 || hdr.version != 1 ||
            hdr.chunkSize == 0) {
            ::close(fd);
            fd = -1;
            return false;
        }
        files.resize(hdr.fileCount);
        chunkRefs.resize(hdr.chunkRefCount);
        chunks.resize(hdr.uniqueChunkCount);
        strings.resize(hdr.stringBytes);
        bool ok = true;
        if (!files.empty()) ok &= preadAll(fd, files.data(), files.size() * sizeof(C4PakFile), hdr.filesOffset);
        if (!chunkRefs.empty()) ok &= preadAll(fd, chunkRefs.data(), chunkRefs.size() * sizeof(uint32_t), hdr.chunkRefsOffset);
        if (!chunks.empty()) ok &= preadAll(fd, chunks.data(), chunks.size() * sizeof(C4PakChunk), hdr.chunksOffset);
        if (!strings.empty()) ok &= preadAll(fd, strings.data(), strings.size(), hdr.stringsOffset);
        if (!ok) {
            ::close(fd);
            fd = -1;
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
            int cmp = strcasecmp(name, relPath);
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
            if (!preadAll(fd, comp.data(), comp.size(), c.dataOffset)) return false;
            size_t r = ZSTD_decompress(slot.data.data(), slot.data.size(), comp.data(), comp.size());
            if (ZSTD_isError(r) || r != c.rawSize) return false;
        } else {
            if (c.compSize != c.rawSize || !preadAll(fd, slot.data.data(), c.rawSize, c.dataOffset)) return false;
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

C4PakArchive gPak;
'''


def patch_whole_cmake() -> bool:
    src = WHOLE_CMAKE.read_text(encoding="utf-8")
    zstd_line = '    "${RE4_ROOT}/port/android-decomp/app/src/main/cpp/third_party/zstd/zstddeclib.c"\n'
    if "third_party/zstd/zstddeclib.c" in src:
        print("    [skip] port/whole/CMakeLists.txt: zstddeclib.c already in re4_platform_obj.")
        return False
    anchor = "    runtime/dvd.cpp\n"
    if anchor not in src:
        raise RuntimeError("Could not find `runtime/dvd.cpp` in port/whole/CMakeLists.txt.")
    src = src.replace(anchor, anchor + zstd_line, 1)
    WHOLE_CMAKE.write_text(src, encoding="utf-8")
    print("    [ok]   port/whole/CMakeLists.txt: added zstddeclib.c to re4_platform_obj.")
    return True


def patch_dvd_cpp() -> bool:
    src = DVD_CPP.read_text(encoding="utf-8")

    # Ensure system/STL headers are always at file scope (never inside `namespace {`)
    top_anchor = "#include <atomic>\n"
    if top_anchor not in src:
        raise RuntimeError("Could not find `#include <atomic>` in dvd.cpp.")
    repaired = False
    if "#include <fcntl.h>\n" not in src[: src.find("namespace {")]:
        src = src.replace(top_anchor, top_anchor + C4PAK_TOP_INCLUDES, 1)
        repaired = True

    bad_inner = (
        "// ---- Deduplicated Chunked Zstd Disc Archive (.c4pak) reader ----\n"
        "#include <fcntl.h>\n"
        "#include <unistd.h>\n"
        "#include <mutex>\n"
        "#include <vector>\n\n"
    )
    if bad_inner in src:
        src = src.replace(
            bad_inner,
            "// ---- Deduplicated Chunked Zstd Disc Archive (.c4pak) reader ----\n",
            1,
        )
        repaired = True

    if "struct C4PakArchive" in src:
        if repaired:
            DVD_CPP.write_text(src, encoding="utf-8")
            print("    [ok]   port/whole/runtime/dvd.cpp: moved #include <mutex>/<vector> out of anonymous namespace.")
            return True
        print("    [skip] port/whole/runtime/dvd.cpp: .c4pak reader already present.")
        return False

    # 1. Add pak fields to struct Disc
    old_disc = "    bool packJapanese;        // the pack applied is for the Japanese slot (SS/jpn from it, lookup)\n};\n"
    new_disc = (
        "    bool packJapanese;        // the pack applied is for the Japanese slot (SS/jpn from it, lookup)\n"
        "    bool fromPak;             // disc loaded from <data>/re4_discs.c4pak\n"
        "    int pakDiscNo;            // 0 or 1 inside re4_discs.c4pak\n"
        "    int* pakFileIdx;          // cached C4PakArchive file index per FST entry (-2 = uncached, -1 = missing)\n"
        "};\n"
    )
    if old_disc not in src:
        raise RuntimeError("Could not find `packJapanese` in struct Disc (dvd.cpp).")
    src = src.replace(old_disc, new_disc, 1)

    # 2. Insert C4PakArchive right after `std::atomic<int> gProblemSet(0);`
    old_anchor = "std::atomic<int> gProblemSet(0);\n"
    if old_anchor not in src:
        raise RuntimeError("Could not find `gProblemSet(0)` in dvd.cpp.")
    src = src.replace(old_anchor, old_anchor + C4PAK_CPP_BLOCK, 1)

    # 3. Free d.pakFileIdx in unloadDisc()
    old_unload = "    free(d.parent);\n    memset(&d, 0, sizeof(d));\n"
    new_unload = "    free(d.parent);\n    free(d.pakFileIdx);\n    memset(&d, 0, sizeof(d));\n"
    if old_unload not in src:
        raise RuntimeError("Could not find `unloadDisc` body in dvd.cpp.")
    src = src.replace(old_unload, new_unload, 1)

    # 4. Try mounting <data>/re4_discs.c4pak in loadDisc() before falling back to loose folders
    old_load = (
        "bool loadDisc(int no)\n"
        "{\n"
        "    Disc& d = gDiscs[no];\n"
        "    if (d.loaded) {\n"
        "        return true;\n"
        "    }\n"
        "    char path[1200];\n"
    )
    new_load = (
        "bool loadDisc(int no)\n"
        "{\n"
        "    Disc& d = gDiscs[no];\n"
        "    if (d.loaded) {\n"
        "        return true;\n"
        "    }\n"
        "    char path[1200];\n"
        "    if (gPak.ensureOpen()) {\n"
        "        char pakFst[128], pakBoot[128];\n"
        "        snprintf(pakFst, sizeof(pakFst), \"disc%d/sys/fst.bin\", no);\n"
        "        d.fst = gPak.readWhole(pakFst, &d.fstSize);\n"
        "        if (d.fst) {\n"
        "            if (!parseFst(d)) {\n"
        "                re4_log(\"DVD: %s in c4pak is not a valid file system table\", pakFst);\n"
        "                free(d.fst); free(d.parent); d.fst = 0; d.parent = 0;\n"
        "                return false;\n"
        "            }\n"
        "            snprintf(d.root, sizeof(d.root), \"%s/re4_discs.c4pak#disc%d\", gDataDir, no);\n"
        "            d.fromPak = true;\n"
        "            d.pakDiscNo = no;\n"
        "            d.pakFileIdx = (int*) malloc(d.count * sizeof(int));\n"
        "            for (u32 i = 0; i < d.count; i++) d.pakFileIdx[i] = -2;\n"
        "            u32 bootSize = 0;\n"
        "            snprintf(pakBoot, sizeof(pakBoot), \"disc%d/sys/boot.bin\", no);\n"
        "            unsigned char* boot = gPak.readWhole(pakBoot, &bootSize);\n"
        "            memset(d.id, 0, sizeof(d.id));\n"
        "            if (boot && bootSize >= sizeof(d.id)) {\n"
        "                memcpy(d.id, boot, sizeof(d.id));\n"
        "                d.release = releaseOf(boot, bootSize);\n"
        "            } else {\n"
        "                memcpy(d.id, \"G4BE08\", 6);\n"
        "                d.id[6] = (unsigned char) no;\n"
        "                d.release = RE4_DISC_DEBUG;\n"
        "            }\n"
        "            free(boot);\n"
        "            d.korean = false;\n"
        "            applyPack(d, no);\n"
        "            d.loaded = true;\n"
        "            re4_log(\"DVD: disc %d: %s, %u FST entries, %s\", no, d.root, d.count, releaseName(d.release));\n"
        "            return true;\n"
        "        }\n"
        "    }\n"
    )
    if old_load not in src:
        raise RuntimeError("Could not find `loadDisc(int no)` header in dvd.cpp.")
    src = src.replace(old_load, new_load, 1)

    # 5. Serve reads from gPak in readFile() when d->fromPak is true (and not overridden by language pack)
    old_read = (
        "    char path[2048];\n"
        "    entryPath(*d, (u32) entry, path, sizeof(path));\n"
        "    FILE* f = fopen(path, \"rb\");\n"
    )
    new_read = (
        "    if (d->fromPak && !(d->pack && (u32) entry < d->count && d->pack[entry])) {\n"
        "        int pIdx = d->pakFileIdx ? d->pakFileIdx[entry] : -2;\n"
        "        if (pIdx == -2) {\n"
        "            u32 chain[64];\n"
        "            int n = 0;\n"
        "            for (u32 e = (u32) entry; e != 0 && n < 64; e = d->parent[e]) chain[n++] = e;\n"
        "            char rel[1024];\n"
        "            size_t rlen = (size_t) snprintf(rel, sizeof(rel), \"disc%d/files\", d->pakDiscNo);\n"
        "            while (n > 0 && rlen < sizeof(rel))\n"
        "                rlen += (size_t) snprintf(rel + rlen, sizeof(rel) - rlen, \"/%s\", entryName(*d, chain[--n]));\n"
        "            pIdx = gPak.findFile(rel);\n"
        "            if (d->pakFileIdx) d->pakFileIdx[entry] = pIdx;\n"
        "        }\n"
        "        if (pIdx < 0) {\n"
        "            char path[2048];\n"
        "            entryPath(*d, (u32) entry, path, sizeof(path));\n"
        "            re4_log(\"DVD: missing in c4pak: %s\", path);\n"
        "            noteProblem(*d, path, \"missing in re4_discs.c4pak\");\n"
        "            return -1;\n"
        "        }\n"
        "        size_t got = gPak.readRange(pIdx, dst, (size_t) length, (uint64_t) offset);\n"
        "        if (got < (size_t) length) {\n"
        "            memset((char*) dst + got, 0, (size_t) length - got);\n"
        "        }\n"
        "        return length;\n"
        "    }\n"
        "    char path[2048];\n"
        "    entryPath(*d, (u32) entry, path, sizeof(path));\n"
        "    FILE* f = fopen(path, \"rb\");\n"
    )
    if old_read not in src:
        raise RuntimeError("Could not find `fopen(path, \"rb\")` in readFile() (dvd.cpp).")
    src = src.replace(old_read, new_read, 1)

    DVD_CPP.write_text(src, encoding="utf-8")
    print("    [ok]   port/whole/runtime/dvd.cpp: added .c4pak Zstd archive reader + 2 MB LRU chunk cache.")
    return True


def patch_disc_import_cpp() -> bool:
    """Allow the desktop shell's DiscsReady() to accept <data>/re4_discs.c4pak without loose disc1/disc2."""
    if not DISC_IMPORT_CPP.is_file():
        return False
    src = DISC_IMPORT_CPP.read_text(encoding="utf-8")
    if "re4_discs.c4pak" in src:
        print("    [skip] port/desktop/src/disc_import.cpp: .c4pak check already present.")
        return False
    old = (
        "bool DiscsReady(const std::string &dataRoot, std::string *release) {\n"
        "  const fs::path root = pathOf(dataRoot);\n"
        "  std::string one, two;\n"
        "  if (!discReady(root / \"disc1\", 1, &one) || !discReady(root / \"disc2\", 2, &two) || one != two)\n"
        "    return false;\n"
        "  if (release)\n"
        "    *release = one;\n"
        "  return true;\n"
        "}\n"
    )
    new = (
        "bool DiscsReady(const std::string &dataRoot, std::string *release) {\n"
        "  const fs::path root = pathOf(dataRoot);\n"
        "  std::string one, two;\n"
        "  if (discReady(root / \"disc1\", 1, &one) && discReady(root / \"disc2\", 2, &two) && one == two) {\n"
        "    if (release)\n"
        "      *release = one;\n"
        "    return true;\n"
        "  }\n"
        "  std::error_code ec;\n"
        "  const fs::path pak = root / \"re4_discs.c4pak\";\n"
        "  if (fs::is_regular_file(pak, ec) && fs::file_size(pak, ec) >= 64) {\n"
        "    if (std::FILE *f = std::fopen(pak.string().c_str(), \"rb\")) {\n"
        "      char magic[8] = {};\n"
        "      const bool ok = std::fread(magic, 1, 8, f) == 8 && std::memcmp(magic, \"C4DISCPK\", 8) == 0;\n"
        "      std::fclose(f);\n"
        "      if (ok) {\n"
        "        if (release)\n"
        "          *release = kDebug;\n"
        "        return true;\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "  return false;\n"
        "}\n"
    )
    if old not in src:
        raise RuntimeError("Could not find DiscsReady() in port/desktop/src/disc_import.cpp.")
    DISC_IMPORT_CPP.write_text(src.replace(old, new, 1), encoding="utf-8")
    print("    [ok]   port/desktop/src/disc_import.cpp: DiscsReady() now accepts re4_discs.c4pak.")
    return True


def cmd_patch(_args: argparse.Namespace) -> None:
    for p in (DVD_CPP, WHOLE_CMAKE):
        if not p.is_file():
            sys.exit(f"Error: missing {p}. Run from the CubeEvil4-Android repository root.")
    print("==> Patching CubeEvil4 core DVD runtime & shell for .c4pak support...")
    patch_whole_cmake()
    patch_dvd_cpp()
    patch_disc_import_cpp()
    print(f"==> Rebuilding core runtime in {CORE_BUILD}...")
    subprocess.run(["ninja", "-C", str(CORE_BUILD)], check=True)
    print(f"==> Rebuilding CubeEvil4 in {DESKTOP_BUILD}...")
    subprocess.run(["ninja", "-C", str(DESKTOP_BUILD), "CubeEvil4"], check=True)
    print("==> Core & CubeEvil4 rebuilt with .c4pak support!")


# ---------------------------------------------------------------------------
# Disc discovery & packing
# ---------------------------------------------------------------------------
def find_disc_dirs(data_dir: Path) -> list[tuple[int, Path]]:
    """Return [(0, disc0_dir), (1, disc1_dir)] supporting both disc0/disc1 and disc1/disc2 layouts."""
    if (data_dir / "disc0" / "sys" / "fst.bin").is_file():
        discs = [(0, data_dir / "disc0")]
        if (data_dir / "disc1" / "sys" / "fst.bin").is_file():
            discs.append((1, data_dir / "disc1"))
        return discs
    if (data_dir / "disc1" / "sys" / "fst.bin").is_file():
        discs = [(0, data_dir / "disc1")]
        if (data_dir / "disc2" / "sys" / "fst.bin").is_file():
            discs.append((1, data_dir / "disc2"))
        return discs
    sys.exit(f"Error: could not find disc0/sys/fst.bin or disc1/sys/fst.bin under {data_dir}")


def collect_disc_files(discs: list[tuple[int, Path]]) -> list[tuple[str, Path]]:
    """Collect all sys/ and files/ entries under each disc, sorted case-insensitively by archive path."""
    items: list[tuple[str, Path]] = []
    for disc_no, disc_dir in discs:
        for sub in ("sys", "files"):
            root = disc_dir / sub
            if not root.is_dir():
                continue
            for p in root.rglob("*"):
                if not p.is_file():
                    continue
                rel = p.relative_to(disc_dir).as_posix()
                arc_path = f"disc{disc_no}/{rel}"
                items.append((arc_path, p))
    # Match POSIX strcasecmp() byte ordering (ASCII lowercasing, raw bytes preserved for Shift-JIS names)
    items.sort(key=lambda kv: os.fsencode(kv[0]).lower())
    return items


def cmd_pack(args: argparse.Namespace) -> None:
    t0 = time.time()
    data_dir = Path(args.data_dir)
    out_path = Path(args.output) if args.output else (data_dir / "re4_discs.c4pak")
    chunk_size = args.chunk_kb * 1024
    backend = get_zstd_backend()
    workers = args.workers if args.workers > 0 else min(16, max(1, os.cpu_count() or 4))

    discs = find_disc_dirs(data_dir)
    items = collect_disc_files(discs)
    print(
        f"==> Packing {len(items)} files from {len(discs)} disc(s) -> {out_path}\n"
        f"    chunkSize={args.chunk_kb} KB, zstd level={args.level} [{backend}], workers={workers}"
    )

    # Pass 1: Read files in chunks, deduplicate by SHA-256, and stream compressed unique chunks to disk
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Reserve 64-byte header at start of file; write unique chunk payloads sequentially right after
    chunk_hash_to_id: dict[bytes, int] = {}
    unique_chunks: list[tuple[int, int, int, int]] = []  # (dataOffset, compSize, rawSize, flags)
    chunk_refs: list[int] = []
    file_records: list[tuple[str, int, int, int]] = []  # (arcPath, firstRef, chunkCount, rawSize)

    total_raw_bytes = 0
    total_unique_raw = 0
    total_dup_chunks = 0
    total_chunks = 0

    def _compress_batch(batch: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes, int, int]]:
        def _one(item: tuple[bytes, bytes]) -> tuple[bytes, bytes, int, int]:
            dig, raw = item
            if len(raw) >= 64:
                comp = zstd_compress(raw, args.level, backend)
                if len(comp) + 16 < len(raw):
                    return dig, comp, len(raw), PAK_FLAG_ZSTD
            return dig, raw, len(raw), 0

        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(_one, batch))

    with tmp_path.open("wb") as out_f:
        out_f.write(b"\x00" * 64)
        cur_off = 64

        pending_batch: list[tuple[bytes, bytes]] = []
        pending_ids: dict[bytes, int] = {}

        def flush_batch() -> None:
            nonlocal cur_off
            if not pending_batch:
                return
            results = _compress_batch(pending_batch)
            for dig, blob, raw_len, flags in results:
                cid = pending_ids[dig]
                pad = align_up(cur_off) - cur_off
                if pad:
                    out_f.write(b"\x00" * pad)
                    cur_off += pad
                unique_chunks[cid] = (cur_off, len(blob), raw_len, flags)
                out_f.write(blob)
                cur_off += len(blob)
            pending_batch.clear()
            pending_ids.clear()

        for idx, (arc_path, disk_path) in enumerate(items, 1):
            raw_size = disk_path.stat().st_size
            total_raw_bytes += raw_size
            first_ref = len(chunk_refs)
            n_chunks = 0
            if raw_size > 0:
                with disk_path.open("rb") as inf:
                    while True:
                        buf = inf.read(chunk_size)
                        if not buf:
                            break
                        total_chunks += 1
                        n_chunks += 1
                        dig = hashlib.sha256(buf).digest()
                        cid = chunk_hash_to_id.get(dig)
                        if cid is None:
                            cid = len(unique_chunks)
                            chunk_hash_to_id[dig] = cid
                            unique_chunks.append((0, 0, len(buf), 0))
                            pending_batch.append((dig, buf))
                            pending_ids[dig] = cid
                            total_unique_raw += len(buf)
                            if len(pending_batch) >= workers * 4:
                                flush_batch()
                        else:
                            total_dup_chunks += 1
                        chunk_refs.append(cid)
            file_records.append((arc_path, first_ref, n_chunks, raw_size))
            if idx == len(items) or idx % 200 == 0:
                print(
                    f"    processed {idx}/{len(items)} files | raw={fmt_size(total_raw_bytes)} "
                    f"| unique={fmt_size(total_unique_raw)} | packed={fmt_size(cur_off)}",
                    end="\r",
                    flush=True,
                )
        flush_batch()
        print()

        # Build string pool and file table
        strings = bytearray()
        file_table = bytearray()
        for arc_path, first_ref, n_chunks, raw_size in file_records:
            name_off = len(strings)
            strings += os.fsencode(arc_path) + b"\x00"
            file_table += struct.pack(PAK_FILE_FMT, name_off, first_ref, n_chunks, 0, raw_size)

        refs_table = struct.pack(f"<{len(chunk_refs)}I", *chunk_refs) if chunk_refs else b""
        chunks_table = bytearray()
        for data_off, comp_sz, raw_sz, flags in unique_chunks:
            chunks_table += struct.pack(PAK_CHUNK_FMT, data_off, comp_sz, raw_sz, flags, 0)

        # Write metadata tables at the end of the file (16-byte aligned)
        def write_aligned(blob: bytes | bytearray) -> int:
            nonlocal cur_off
            pad = align_up(cur_off) - cur_off
            if pad:
                out_f.write(b"\x00" * pad)
                cur_off += pad
            start = cur_off
            out_f.write(blob)
            cur_off += len(blob)
            return start

        files_off = write_aligned(file_table)
        refs_off = write_aligned(refs_table)
        chunks_off = write_aligned(chunks_table)
        strings_off = write_aligned(strings)

        # Patch 64-byte header at offset 0
        hdr = struct.pack(
            PAK_HEADER_FMT,
            PAK_MAGIC,
            PAK_VERSION,
            chunk_size,
            len(file_records),
            len(chunk_refs),
            len(unique_chunks),
            len(strings),
            files_off,
            refs_off,
            chunks_off,
            strings_off,
        )
        out_f.seek(0)
        out_f.write(hdr)

    tmp_path.replace(out_path)
    out_bytes = out_path.stat().st_size
    elapsed = time.time() - t0
    pct = 100.0 * (1.0 - out_bytes / max(1, total_raw_bytes))
    print("\n============================================================")
    print(f"DONE in {elapsed:.1f}s -> {out_path}")
    print(f"  Raw disc1+disc2 : {fmt_size(total_raw_bytes)} ({total_chunks} chunks)")
    print(f"  After dedup     : {fmt_size(total_unique_raw)} ({len(unique_chunks)} unique, {total_dup_chunks} deduped)")
    print(f"  Final .c4pak    : {fmt_size(out_bytes)} ({pct:.1f}% smaller, saved {fmt_size(total_raw_bytes - out_bytes)})")
    print("============================================================")


def cmd_verify(args: argparse.Namespace) -> None:
    data_dir = Path(args.data_dir)
    pak_path = Path(args.pak) if args.pak else (data_dir / "re4_discs.c4pak")
    if not pak_path.is_file():
        sys.exit(f"Error: archive not found: {pak_path}")

    backend = get_zstd_backend()
    discs = find_disc_dirs(data_dir)
    disk_map = {arc: p for arc, p in collect_disc_files(discs)}

    with pak_path.open("rb") as f:
        hdr = struct.unpack(PAK_HEADER_FMT, f.read(64))
        magic, ver, chunk_sz, f_cnt, ref_cnt, chk_cnt, str_sz, f_off, r_off, c_off, s_off = hdr
        if magic != PAK_MAGIC or ver != PAK_VERSION:
            sys.exit("Invalid .c4pak header")
        f.seek(f_off)
        files = [struct.unpack(PAK_FILE_FMT, f.read(24)) for _ in range(f_cnt)]
        f.seek(r_off)
        refs = struct.unpack(f"<{ref_cnt}I", f.read(ref_cnt * 4)) if ref_cnt else ()
        f.seek(c_off)
        chunks = [struct.unpack(PAK_CHUNK_FMT, f.read(24)) for _ in range(chk_cnt)]
        f.seek(s_off)
        strings = f.read(str_sz)

        print(f"==> Verifying {f_cnt} files in {pak_path.name} byte-for-byte...")
        for i, (name_off, first_ref, c_cnt, _, raw_sz) in enumerate(files, 1):
            end = strings.index(b"\x00", name_off)
            arc_path = os.fsdecode(strings[name_off:end])
            disk_p = disk_map.get(arc_path)
            if not disk_p:
                sys.exit(f"FAIL: {arc_path} missing on disk")
            h_pak = hashlib.sha256()
            got_sz = 0
            for k in range(c_cnt):
                cid = refs[first_ref + k]
                d_off, comp_sz, r_sz, flags, _ = chunks[cid]
                f.seek(d_off)
                blob = f.read(comp_sz)
                raw = zstd_decompress(blob, r_sz, backend) if (flags & PAK_FLAG_ZSTD) else blob
                h_pak.update(raw)
                got_sz += len(raw)
            if got_sz != raw_sz:
                sys.exit(f"FAIL: {arc_path} size mismatch ({got_sz} vs {raw_sz})")
            h_disk = hashlib.sha256(disk_p.read_bytes()).digest()
            if h_pak.digest() != h_disk:
                sys.exit(f"FAIL: {arc_path} SHA-256 mismatch!")
            if i == f_cnt or i % 250 == 0:
                print(f"    verified {i}/{f_cnt} files OK...", end="\r", flush=True)
    print(f"\n==> ALL {f_cnt} FILES VERIFIED 100% BYTE-IDENTICAL!")


def main() -> None:
    parser = argparse.ArgumentParser(description="CubeEvil4 .c4pak Deduplicated Zstd Disc Packer & DVD Patcher.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_patch = sub.add_parser("patch", help="Patch port/whole/runtime/dvd.cpp + CMakeLists.txt and rebuild.")
    p_patch.set_defaults(func=cmd_patch)

    p_pack = sub.add_parser("pack", help="Pack disc1+disc2 into <data>/re4_discs.c4pak.")
    p_pack.add_argument("data_dir", help="Data folder containing disc1/disc2 (or disc0/disc1)")
    p_pack.add_argument("--output", default=None, help="Output .c4pak path (default: <data_dir>/re4_discs.c4pak)")
    p_pack.add_argument("--level", type=int, default=12, help="Zstd compression level 1..19 (default: 12)")
    p_pack.add_argument("--chunk-kb", type=int, default=128, help="Chunk size in KB (default: 128)")
    p_pack.add_argument("--workers", type=int, default=0, help="Parallel worker threads (0 = auto)")
    p_pack.set_defaults(func=cmd_pack)

    p_ver = sub.add_parser("verify", help="Verify every file in re4_discs.c4pak byte-for-byte against disc1/disc2.")
    p_ver.add_argument("data_dir", help="Data folder containing disc1/disc2 and re4_discs.c4pak")
    p_ver.add_argument("--pak", default=None, help="Explicit .c4pak path")
    p_ver.set_defaults(func=cmd_verify)

    args = parser.parse_args()
    try:
        args.func(args)
    except subprocess.CalledProcessError as exc:
        sys.exit(f"Command failed with exit code {exc.returncode}.")
    except Exception as exc:
        sys.exit(f"Error: {exc}")


if __name__ == "__main__":
    main()