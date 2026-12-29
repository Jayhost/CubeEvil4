/* Tiny Linux x86_64 loader for CubeEvil4.
 *
 * The GameCube core stores pointers in 32 bits with bit 31 set, so libre4_main.so,
 * libre4_platform.so, and every REL module must load in 0x83000000..0x100000000.
 * Like port/whole/host/loader.c, this executable links no heavy libraries: it
 * reserves the address space above 4 GB and below 0x83000000 first, then dlopens
 * libCubeEvil4_shell.so so the core and all modules land in the 32-bit window. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <libgen.h>
#include <limits.h>
#include <malloc.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

#include "low_memory.h"

#if INTPTR_MAX == INT64_MAX
#define HIGH_START 0x100000000UL

static unsigned long gSplitBudget = 1UL << 16;

/* Recursively reserve a free range above 4 GB, splitting around hidden mappings if needed. */
static unsigned long reserveSplit(unsigned long from, unsigned long to, int depth)
{
    if (to <= from || reserve(from, to)) {
        return 0;
    }
    unsigned long page = (unsigned long) sysconf(_SC_PAGESIZE);
    if (to - from <= page || depth > 40 || !gSplitBudget) {
        return (to - from) / page;
    }
    gSplitBudget--;
    unsigned long mid = from + (((to - from) / 2) & ~(page - 1));
    if (mid <= from) {
        mid = from + page;
    }
    return reserveSplit(from, mid, depth + 1) + reserveSplit(mid, to, depth + 1);
}

/* Probe the top of user virtual address space (TASK_SIZE). */
static unsigned long userTop(unsigned long used[][2], int n)
{
    static const int bits[] = {48, 47, 42, 39};
    unsigned long page = (unsigned long) sysconf(_SC_PAGESIZE);
    unsigned long top = 1UL << 39;
    for (unsigned t = 0; t < sizeof(bits) / sizeof(bits[0]); t++) {
        unsigned long end = (1UL << bits[t]) - page;
        void *want = (void *) (end - page);
        void *p = mmap(want, page, PROT_NONE,
                       MAP_PRIVATE | MAP_ANONYMOUS | MAP_NORESERVE | MAP_FIXED_NOREPLACE, -1, 0);
        if (p == want || (p == MAP_FAILED && errno == EEXIST)) {
            if (p == want) {
                munmap(p, page);
            }
            top = end;
            break;
        }
        if (p != MAP_FAILED) {
            munmap(p, page);
        }
    }
    for (int i = 0; i < n; i++) {
        if (used[i][1] > top && used[i][1] < (1UL << 56)) {
            top = used[i][1];
        }
    }
    return top;
}

/* Reserve all free virtual memory above 4 GB, leaving 64 MB below the main stack to grow. */
static void reserveHighMemory(void)
{
    static unsigned long used[1024][2];
    unsigned long stack = 0;
    int n = readMaps(used, 1024, &stack);
    if (!stack) {
        fprintf(stderr, "CubeEvil4: no [stack] in /proc/self/maps\n");
        return;
    }
    unsigned long top = userTop(used, n);
    unsigned long keep_from = stack - (64UL << 20);
    unsigned long keep_to = stack;
    if (top - stack > (1UL << 32)) {
        keep_from = 0;
        keep_to = 0;
    }
    unsigned long cursor = HIGH_START;
    unsigned long left = 0;
    for (int i = 0; i <= n && cursor < top; i++) {
        unsigned long next = top;
        if (i < n) {
            if (used[i][1] <= cursor) {
                continue;
            }
            if (used[i][0] < top) {
                next = used[i][0];
            }
        }
        if (next > cursor) {
            if (cursor < keep_to && next > keep_from) {
                left += reserveSplit(cursor, keep_from > cursor ? keep_from : cursor, 0);
                if (next > keep_to) {
                    left += reserveSplit(keep_to, next, 0);
                }
            } else {
                left += reserveSplit(cursor, next, 0);
            }
        }
        if (i < n) {
            cursor = used[i][1];
        }
    }
    if (left) {
        fprintf(stderr, "CubeEvil4: %lu pages above 4 GB not reserved\n", left);
    }
    /* Limit glibc malloc to one arena so extra arenas do not consume the 2 GB window. */
    mallopt(M_ARENA_MAX, 1);
}
#endif

typedef int (*ShellMainFn)(int, char *[]);

int main(int argc, char *argv[])
{
    char exe[PATH_MAX];
    ssize_t len = readlink("/proc/self/exe", exe, sizeof(exe) - 1);
    if (len <= 0) {
        fprintf(stderr, "CubeEvil4: cannot find its own path\n");
        return 1;
    }
    exe[len] = '\0';

#if INTPTR_MAX == INT64_MAX
    /* Must run before reserveLowMemory(), which calls setenv() / malloc(). */
    reserveHighMemory();
#endif
    reserveLowMemory();

    char lib[PATH_MAX + 64];
    snprintf(lib, sizeof(lib), "%s/libCubeEvil4_shell.so", dirname(exe));
    void *handle = dlopen(lib, RTLD_NOW | RTLD_GLOBAL);
    if (!handle) {
        fprintf(stderr, "CubeEvil4: %s\n", dlerror());
        return 1;
    }
    ShellMainFn shellMain = (ShellMainFn) dlsym(handle, "re4_desktop_main");
    if (!shellMain) {
        fprintf(stderr, "CubeEvil4: re4_desktop_main missing in %s\n", lib);
        return 1;
    }
    return shellMain(argc, argv);
}