/*
 * cpp-ide-launch: run a compiled user program with process execution disabled.
 *
 * Installs a seccomp filter, then execs the program. The filter permits exactly
 * one execve: the one whose path pointer equals a buffer we placed at a random,
 * secret address. That is the launcher's own exec of the target. After the exec
 * the address space is replaced, and the user program cannot guess that address
 * (~2^38 possibilities), so every later execve / execveat fails with EPERM.
 * system(), popen(), exec*() and posix_spawn() therefore cannot start /bin/sh or
 * any other binary. The filter is inherited by every thread and child process.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/random.h>
#include <sys/syscall.h>
#include <unistd.h>

#if defined(__aarch64__)
#define NATIVE_ARCH AUDIT_ARCH_AARCH64
#elif defined(__x86_64__)
#define NATIVE_ARCH AUDIT_ARCH_X86_64
#else
#error "unsupported architecture"
#endif

#ifndef MAP_FIXED_NOREPLACE
#define MAP_FIXED_NOREPLACE 0x100000
#endif

#define ARG0_LO offsetof(struct seccomp_data, args[0])
#define ARG0_HI (offsetof(struct seccomp_data, args[0]) + 4)
#define DENY (SECCOMP_RET_ERRNO | (EPERM & SECCOMP_RET_DATA))

static char *place_path_at_random_address(const char *path) {
    size_t len = strlen(path) + 1;
    long page = sysconf(_SC_PAGESIZE);
    for (int attempt = 0; attempt < 64; attempt++) {
        uint64_t r[2];
        if (getrandom(r, sizeof r, 0) != (ssize_t)sizeof r) return NULL;
        /* Page in [2^32, 2^38), random byte offset inside it. */
        uintptr_t base = (uintptr_t)(((r[0] % ((1ULL << 38) - (1ULL << 32))) + (1ULL << 32)) & ~(uint64_t)(page - 1));
        size_t offset = (size_t)(r[1] % (uint64_t)(page - (long)len));
        void *map = mmap((void *)base, (size_t)page, PROT_READ | PROT_WRITE,
                         MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE, -1, 0);
        if (map == MAP_FAILED) continue;
        if ((uintptr_t)map != base) { munmap(map, (size_t)page); continue; }
        char *dst = (char *)map + offset;
        memcpy(dst, path, len);
        return dst;
    }
    return NULL;
}

int main(int argc, char **argv) {
    if (argc != 2 || strlen(argv[1]) == 0 || strlen(argv[1]) > 1024) {
        fprintf(stderr, "usage: cpp-ide-launch /path/to/program\n");
        return 126;
    }
    char *path = place_path_at_random_address(argv[1]);
    if (!path) { perror("cpp-ide-launch: mmap"); return 126; }

    uint64_t addr = (uint64_t)(uintptr_t)path;
    struct sock_filter filter[] = {
        /* Kill any foreign-ABI syscall (e.g. 32-bit compat) outright. */
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, arch)),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, NATIVE_ARCH, 1, 0),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL_PROCESS),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, nr)),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_execveat, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, DENY),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_execve, 1, 0),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        /* execve: allow only if pathname pointer == our secret address. */
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, ARG0_LO),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)addr, 0, 3),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, ARG0_HI),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)(addr >> 32), 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        BPF_STMT(BPF_RET | BPF_K, DENY),
    };
    struct sock_fprog prog = { .len = sizeof filter / sizeof filter[0], .filter = filter };

    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) { perror("cpp-ide-launch: no_new_privs"); return 126; }
    if (syscall(__NR_seccomp, SECCOMP_SET_MODE_FILTER, 0, &prog) != 0) {
        perror("cpp-ide-launch: seccomp");
        return 126;
    }

    char *const child_argv[] = { "main", NULL };
    char *const child_env[] = { "PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/workspace", "LANG=C.UTF-8", NULL };
    execve(path, child_argv, child_env);
    perror("cpp-ide-launch: execve");
    return 126;
}
