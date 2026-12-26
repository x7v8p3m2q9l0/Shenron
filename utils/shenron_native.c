/*
 * Shenron native shim.
 *
 * Self-contained C library compiled at obfuscation time and embedded in the
 * generated artifact.  It provides:
 *
 *   - two-layer ChaCha20 page encryption (shenron_crypt)
 *   - allocation-freeing secure wipe (shenron_secure_zero)
 *   - guarded memory pages (shenron_page_alloc / _protect / _free)
 *
 * It deliberately does not include Python.h or link against libpython: the
 * generated artifact stays buildable with a plain C compiler and works on
 * hosts without development headers.  Builtin resolution and invocation are
 * lowered to the CPython C API from Python through ctypes.pythonapi.
 */

#include <stddef.h>
#include <stdint.h>

#if defined(_WIN32)
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#else
#include <sys/mman.h>
#include <unistd.h>
#endif

#define SHENRON_ROTATE(value, count) \
    (((value) << (count)) | ((value) >> (32 - (count))))

static void chacha_quarter(uint32_t *state, int a, int b, int c, int d) {
    state[a] += state[b];
    state[d] ^= state[a];
    state[d] = SHENRON_ROTATE(state[d], 16);
    state[c] += state[d];
    state[b] ^= state[c];
    state[b] = SHENRON_ROTATE(state[b], 12);
    state[a] += state[b];
    state[d] ^= state[a];
    state[d] = SHENRON_ROTATE(state[d], 8);
    state[c] += state[d];
    state[b] ^= state[c];
    state[b] = SHENRON_ROTATE(state[b], 7);
}

static uint32_t load_le32(const unsigned char *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

static void store_le32(unsigned char *p, uint32_t value) {
    p[0] = (unsigned char)(value & 0xff);
    p[1] = (unsigned char)((value >> 8) & 0xff);
    p[2] = (unsigned char)((value >> 16) & 0xff);
    p[3] = (unsigned char)((value >> 24) & 0xff);
}

static void chacha20_block(const unsigned char *key, const unsigned char *nonce,
                           uint32_t counter, unsigned char *out) {
    uint32_t state[16];
    uint32_t working[16];
    int i;
    int round;

    state[0] = 0x61707865u;
    state[1] = 0x3320646eu;
    state[2] = 0x79622d32u;
    state[3] = 0x6b206574u;
    for (i = 0; i < 8; i++) {
        state[4 + i] = load_le32(key + i * 4);
    }
    state[12] = counter;
    for (i = 0; i < 3; i++) {
        state[13 + i] = load_le32(nonce + i * 4);
    }
    for (i = 0; i < 16; i++) {
        working[i] = state[i];
    }
    for (round = 0; round < 10; round++) {
        chacha_quarter(working, 0, 4, 8, 12);
        chacha_quarter(working, 1, 5, 9, 13);
        chacha_quarter(working, 2, 6, 10, 14);
        chacha_quarter(working, 3, 7, 11, 15);
        chacha_quarter(working, 0, 5, 10, 15);
        chacha_quarter(working, 1, 6, 11, 12);
        chacha_quarter(working, 2, 7, 8, 13);
        chacha_quarter(working, 3, 4, 9, 14);
    }
    for (i = 0; i < 16; i++) {
        store_le32(out + i * 4, working[i] + state[i]);
    }
}

static void chacha20_xor(unsigned char *data, size_t length, const unsigned char *key,
                         const unsigned char *nonce) {
    unsigned char block[64];
    size_t offset = 0;
    uint32_t counter = 0;
    while (offset < length) {
        size_t i;
        chacha20_block(key, nonce, counter, block);
        for (i = 0; i < 64 && offset + i < length; i++) {
            data[offset + i] ^= block[i];
        }
        offset += 64;
        counter++;
    }
}

void shenron_crypt(unsigned char *data, size_t length, const unsigned char *key1,
                   const unsigned char *key2, const unsigned char *nonce,
                   int decrypt) {
    /* Two independent ChaCha20 layers.  Encryption applies key1 then key2;
     * decryption reverses the order. */
    if (decrypt) {
        chacha20_xor(data, length, key2, nonce);
        chacha20_xor(data, length, key1, nonce);
    } else {
        chacha20_xor(data, length, key1, nonce);
        chacha20_xor(data, length, key2, nonce);
    }
}

void shenron_secure_zero(void *pointer, size_t length) {
    volatile unsigned char *bytes = (volatile unsigned char *)pointer;
    while (length--) {
        *bytes++ = 0;
    }
}

static size_t page_size(void) {
#if defined(_WIN32)
    SYSTEM_INFO info;
    GetSystemInfo(&info);
    return (size_t)info.dwPageSize;
#else
    long value = sysconf(_SC_PAGESIZE);
    if (value <= 0) {
        return 4096;
    }
    return (size_t)value;
#endif
}

static size_t align_up(size_t value, size_t alignment) {
    return ((value + alignment - 1) / alignment) * alignment;
}

void *shenron_page_alloc(size_t length) {
    size_t aligned = align_up(length ? length : 1, page_size());
#if defined(_WIN32)
    return VirtualAlloc(NULL, aligned, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
#else
    void *pointer = mmap(NULL, aligned, PROT_READ | PROT_WRITE,
                         MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (pointer == MAP_FAILED) {
        return NULL;
    }
    return pointer;
#endif
}

int shenron_page_protect(void *pointer, size_t length, int mode) {
    size_t aligned = align_up(length ? length : 1, page_size());
#if defined(_WIN32)
    DWORD protection = PAGE_NOACCESS;
    DWORD ignored;
    if (mode == 0) {
        protection = PAGE_READONLY;
    } else if (mode == 1) {
        protection = PAGE_READWRITE;
    }
    return VirtualProtect(pointer, aligned, protection, &ignored) ? 0 : 1;
#else
    int protection = PROT_NONE;
    if (mode == 0) {
        protection = PROT_READ;
    } else if (mode == 1) {
        protection = PROT_READ | PROT_WRITE;
    }
    return mprotect(pointer, aligned, protection);
#endif
}

void shenron_page_free(void *pointer, size_t length) {
    size_t aligned = align_up(length ? length : 1, page_size());
    if (pointer == NULL) {
        return;
    }
    shenron_secure_zero(pointer, aligned);
#if defined(_WIN32)
    VirtualFree(pointer, 0, MEM_RELEASE);
#else
    munmap(pointer, aligned);
#endif
}
