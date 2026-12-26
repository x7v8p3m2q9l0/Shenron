"""Build-time support for the Shenron native shim and paged VM bundle.

The generated artifact is standalone, so everything produced here is embedded
as bytes/source.  Compiling the C library is best-effort: when no compiler is
available the artifact transparently falls back to the pure-Python implementation
in :mod:`utils.native_runtime`.
"""

import marshal
import os
import random
import shutil
import subprocess
import sys
import tempfile

import utils.native_runtime as native_runtime

_CACHE = {}
_LIBRARY_SOURCE = os.path.join(os.path.dirname(__file__), "shenron_native.c")

_COMPILE_COMMANDS = (
    ("cc", ["cc", "-O2", "-shared", "-fPIC"]),
    ("gcc", ["gcc", "-O2", "-shared", "-fPIC"]),
    ("clang", ["clang", "-O2", "-shared", "-fPIC"]),
)


def compile_native_library(source_path=None):
    """Compile ``shenron_native.c`` and return the shared-library bytes."""
    key = os.path.abspath(source_path or _LIBRARY_SOURCE)
    cached = _CACHE.get(key)
    if cached is not None:
        return cached or None
    if not os.path.exists(key):
        _CACHE[key] = None
        return None
    binary = None
    for _name, base in _COMPILE_COMMANDS:
        if shutil.which(base[0]) is None:
            continue
        directory = tempfile.mkdtemp(prefix="shenron-native-")
        try:
            output = os.path.join(directory, "shenron_native.so")
            command = list(base) + ["-o", output, key]
            result = subprocess.run(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=120,
            )
            if result.returncode != 0 or not os.path.exists(output):
                continue
            with open(output, "rb") as handle:
                binary = handle.read()
            break
        except (OSError, subprocess.SubprocessError):
            continue
        finally:
            shutil.rmtree(directory, ignore_errors=True)
    _CACHE[key] = binary
    return binary


def runtime_source():
    """Return the standalone native runtime source embedded in artifacts."""
    path = os.path.join(os.path.dirname(__file__), "native_runtime.py")
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def _xor_bytes(left, right):
    return bytes(a ^ b for a, b in zip(left, right))


def generate_key_material(rng):
    """Return two ChaCha20 keys and a 12-byte nonce."""
    key1 = bytes(rng.randrange(256) for _ in range(32))
    key2 = bytes(rng.randrange(256) for _ in range(32))
    nonce = bytes(rng.randrange(256) for _ in range(12))
    return key1, key2, nonce


def pack_key_material(key1, key2, nonce, rng):
    """Split masked key material so no plaintext key appears in the artifact."""
    mask1 = bytes(rng.randrange(256) for _ in range(len(key1)))
    mask2 = bytes(rng.randrange(256) for _ in range(len(key2)))
    maskn = bytes(rng.randrange(256) for _ in range(len(nonce)))
    # Interleave the fragments so the three values are not adjacent.
    return [
        mask1,
        _xor_bytes(key1, mask1),
        maskn,
        _xor_bytes(nonce, maskn),
        mask2,
        _xor_bytes(key2, mask2),
    ]


def page_nonce(nonce, index):
    """Derive the 12-byte nonce for a page (or metadata with 0xFFFFFFFF)."""
    return nonce[:8] + index.to_bytes(4, "little")


def _encrypt_bytes(crypt, data, key1, key2, nonce):
    buffer = bytearray(data)
    crypt(buffer, key1, key2, nonce, False)
    return bytes(buffer)


def encrypt_bundle(bundle, crypt, key1, key2, nonce, page_size=256):
    """Encrypt a build bundle into lazily decryptable pages.

    Returns a dict mapping each code-object path to ``(meta, pages)`` where
    ``meta`` holds the exception table, end offset and page boundaries, and
    ``pages`` is the list of encrypted instruction pages.
    """
    encrypted = {}
    meta_index = 0xFFFFFFFF
    for entry in bundle:
        path, instructions, exceptions, end_offset = entry
        starts = []
        ends = []
        sizes = []
        pages = []
        for offset in range(0, len(instructions), page_size):
            chunk = instructions[offset : offset + page_size]
            starts.append(chunk[0][3])
            ends.append(chunk[-1][3])
            sizes.append(len(chunk))
            payload = marshal.dumps(chunk)
            pages.append(
                _encrypt_bytes(
                    crypt,
                    payload,
                    key1,
                    key2,
                    page_nonce(nonce, len(pages)),
                )
            )
        if not instructions:
            starts.append(end_offset)
            ends.append(end_offset)
            sizes.append(0)
            pages.append(
                _encrypt_bytes(
                    crypt, marshal.dumps([]), key1, key2, page_nonce(nonce, 0)
                )
            )
        meta = marshal.dumps((exceptions, end_offset, starts, ends, sizes))
        encrypted[tuple(path)] = (
            _encrypt_bytes(crypt, meta, key1, key2, page_nonce(nonce, meta_index)),
            pages,
        )
    return encrypted
