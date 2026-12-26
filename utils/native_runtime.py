"""Self-contained native runtime used by generated Shenron artifacts.

This module is embedded verbatim in generated programs.  It must not import
anything from the Shenron package.

It provides two things:

* A ``Shim`` that binds the compiled ``shenron_native`` C library when its
  bytes are available, and otherwise falls back to an equivalent pure-Python
  implementation.  The C library only performs two-layer ChaCha20 page
  encryption and guarded-memory operations; it never touches Python objects.
* C-API helpers that resolve and invoke builtins through ``ctypes.pythonapi``
  (``PyEval_GetBuiltins`` / ``PyObject_GetItem`` / ``PyObject_Call``) so the
  generated program performs no Python-level ``builtins`` attribute lookups.
  Every helper degrades to the ordinary Python implementation when the C API
  is unavailable (for example on non-CPython interpreters).
"""

import ctypes
import os
import struct
import sys
import tempfile

_MASK32 = 0xFFFFFFFF
_CHACHA_CONSTANTS = (0x61707865, 0x3320646E, 0x79622D32, 0x6B206574)


def _rotl(value, count):
    return ((value << count) & _MASK32) | (value >> (32 - count))


def _quarter(state, a, b, c, d):
    state[a] = (state[a] + state[b]) & _MASK32
    state[d] = _rotl(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & _MASK32
    state[b] = _rotl(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b]) & _MASK32
    state[d] = _rotl(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & _MASK32
    state[b] = _rotl(state[b] ^ state[c], 7)


def _chacha_block(key, nonce, counter):
    state = list(_CHACHA_CONSTANTS)
    state.extend(struct.unpack("<8I", key))
    state.append(counter & _MASK32)
    state.extend(struct.unpack("<3I", nonce))
    working = list(state)
    for _ in range(10):
        _quarter(working, 0, 4, 8, 12)
        _quarter(working, 1, 5, 9, 13)
        _quarter(working, 2, 6, 10, 14)
        _quarter(working, 3, 7, 11, 15)
        _quarter(working, 0, 5, 10, 15)
        _quarter(working, 1, 6, 11, 12)
        _quarter(working, 2, 7, 8, 13)
        _quarter(working, 3, 4, 9, 14)
    return struct.pack(
        "<16I", *[(working[i] + state[i]) & _MASK32 for i in range(16)]
    )


def _chacha_xor(data, key, nonce):
    for offset in range(0, len(data), 64):
        block = _chacha_block(key, nonce, offset // 64)
        chunk = data[offset : offset + 64]
        data[offset : offset + len(chunk)] = bytes(
            value ^ block[index] for index, value in enumerate(chunk)
        )


def _crypt_bytes(data, key1, key2, nonce, decrypt):
    """Apply the two ChaCha20 layers in place to a bytearray."""
    if len(key1) != 32 or len(key2) != 32:
        raise ValueError("ChaCha20 keys must be 32 bytes")
    if len(nonce) != 12:
        raise ValueError("ChaCha20 nonce must be 12 bytes")
    if decrypt:
        _chacha_xor(data, key2, nonce)
        _chacha_xor(data, key1, nonce)
    else:
        _chacha_xor(data, key1, nonce)
        _chacha_xor(data, key2, nonce)


def _zero_bytes(data):
    for index in range(len(data)):
        data[index] = 0


def _xor_bytes(left, right):
    return bytes(a ^ b for a, b in zip(left, right))


def unpack_key_material(packed):
    """Recover ``(key1, key2, nonce)`` from interleaved masked fragments."""
    if len(packed) != 6:
        raise ValueError("invalid key material")
    mask1, key1, maskn, nonce, mask2, key2 = packed
    return (
        _xor_bytes(key1, mask1),
        _xor_bytes(key2, mask2),
        _xor_bytes(nonce, maskn),
    )


class Shim:
    """Uniform facade over the compiled shim and its Python fallback."""

    def __init__(self, library_data=None):
        self.library_data = library_data
        self._library = None
        self._pages = []
        self._memfd = None
        self.native = False
        if library_data:
            self._library = _load_library(library_data)
            self.native = self._library is not None
        if self._library is not None:
            self._bind()

    def _bind(self):
        library = self._library
        library.shenron_crypt.argtypes = [
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        library.shenron_crypt.restype = None
        library.shenron_secure_zero.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        library.shenron_secure_zero.restype = None
        library.shenron_page_alloc.argtypes = [ctypes.c_size_t]
        library.shenron_page_alloc.restype = ctypes.c_void_p
        library.shenron_page_protect.argtypes = [
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_int,
        ]
        library.shenron_page_protect.restype = ctypes.c_int
        library.shenron_page_free.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        library.shenron_page_free.restype = None

    @staticmethod
    def _pointer(data):
        return ctypes.cast(
            (ctypes.c_char * len(data)).from_buffer(data), ctypes.c_void_p
        )

    @staticmethod
    def _read_pointer(pointer, length):
        return ctypes.string_at(pointer, length)

    def crypt(self, data, key1, key2, nonce, decrypt):
        """Encrypt or decrypt ``data`` (a bytearray) in place."""
        if not isinstance(data, bytearray):
            raise TypeError("crypt() requires a bytearray")
        if not data:
            return
        if self.native:
            self._library.shenron_crypt(
                self._pointer(data),
                len(data),
                self._pointer(bytearray(key1)),
                self._pointer(bytearray(key2)),
                self._pointer(bytearray(nonce)),
                1 if decrypt else 0,
            )
            return
        _crypt_bytes(data, bytes(key1), bytes(key2), bytes(nonce), decrypt)

    def crypt_copy(self, data, key1, key2, nonce, decrypt):
        buffer = bytearray(data)
        self.crypt(buffer, key1, key2, nonce, decrypt)
        return bytes(buffer)

    def secure_zero(self, data):
        if isinstance(data, bytearray):
            if not data:
                return
            if self.native:
                self._library.shenron_secure_zero(self._pointer(data), len(data))
                return
            _zero_bytes(data)
            return
        raise TypeError("secure_zero() requires a bytearray")

    def page_alloc(self, length):
        """Return an opaque guarded page handle, or None when unsupported."""
        if not self.native:
            return None
        pointer = self._library.shenron_page_alloc(length)
        if not pointer:
            return None
        handle = _GuardedPage(self, pointer, length)
        self._pages.append(handle)
        return handle

    def page_protect(self, handle, mode):
        if handle is None:
            return False
        return handle.protect(mode)

    def page_free(self, handle):
        if handle is None:
            return
        handle.free()
        if handle in self._pages:
            self._pages.remove(handle)

    def close(self):
        for handle in list(self._pages):
            try:
                handle.free()
            except Exception:
                pass
        self._pages = []
        if self._memfd is not None:
            try:
                os.close(self._memfd)
            except OSError:
                pass
            self._memfd = None
        self._library = None
        self.native = False


class _GuardedPage:
    """A native mmap/VirtualAlloc page with switchable protection."""

    __slots__ = ("_shim", "_pointer", "_length", "_freed")

    def __init__(self, shim, pointer, length):
        self._shim = shim
        self._pointer = pointer
        self._length = length
        self._freed = False

    @property
    def pointer(self):
        return self._pointer

    @property
    def length(self):
        return self._length

    def read(self):
        self.protect(0)
        return self._shim._read_pointer(self._pointer, self._length)

    def write(self, data):
        self.protect(1)
        ctypes.memmove(self._pointer, bytes(data), min(len(data), self._length))

    def protect(self, mode):
        if self._freed:
            raise RuntimeError("guarded page is already freed")
        return self._shim._library.shenron_page_protect(
            self._pointer, self._length, mode
        ) == 0

    def free(self):
        if self._freed:
            return
        self._freed = True
        self._shim._library.shenron_page_free(self._pointer, self._length)


def _materialize(library_data):
    """Write embedded library bytes to a loadable path or memfd."""
    if hasattr(os, "memfd_create"):
        try:
            descriptor = os.memfd_create("shenron-native", 0)
            os.write(descriptor, library_data)
            return descriptor, "/proc/self/fd/%d" % descriptor
        except (OSError, AttributeError):
            pass
    handle = tempfile.NamedTemporaryFile(prefix="shenron-native-", delete=False)
    try:
        handle.write(library_data)
        handle.flush()
    finally:
        handle.close()
    return None, handle.name


def _load_library(library_data):
    if not library_data:
        return None
    descriptor, path = _materialize(library_data)
    try:
        library = ctypes.CDLL(path)
    except OSError:
        library = None
    # dlopen keeps the mapping, so the descriptor/file is no longer needed.
    if descriptor is not None:
        try:
            os.close(descriptor)
        except OSError:
            pass
    else:
        try:
            os.unlink(path)
        except OSError:
            pass
    return library


# ---- CPython C-API helpers -----------------------------------------------

_API = None
_API_FAILED = False


def _api():
    global _API, _API_FAILED
    if _API is not None:
        return _API
    if _API_FAILED:
        return None
    try:
        api = ctypes.pythonapi
        api.PyObject_Call.restype = ctypes.py_object
        api.PyObject_Call.argtypes = [
            ctypes.py_object,
            ctypes.py_object,
            ctypes.py_object,
        ]
        api.PyObject_GetItem.restype = ctypes.py_object
        api.PyObject_GetItem.argtypes = [ctypes.py_object, ctypes.py_object]
        api.PyObject_GetAttr.restype = ctypes.py_object
        api.PyObject_GetAttr.argtypes = [ctypes.py_object, ctypes.py_object]
        api.PyObject_HasAttr.restype = ctypes.c_int
        api.PyObject_HasAttr.argtypes = [ctypes.py_object, ctypes.py_object]
        api.PyEval_GetBuiltins.restype = ctypes.py_object
        api.PyEval_GetBuiltins.argtypes = []
        _API = api
    except (AttributeError, OSError, ValueError):
        _API_FAILED = True
        _API = None
    return _API


def c_builtins():
    """Return the current frame's builtins mapping through the C API."""
    api = _api()
    if api is None:
        return vars(__builtins__) if not isinstance(__builtins__, dict) else __builtins__
    try:
        return api.PyEval_GetBuiltins()
    except Exception:
        return vars(__builtins__) if not isinstance(__builtins__, dict) else __builtins__


def c_get(mapping, key):
    api = _api()
    if api is None:
        return mapping[key]
    return api.PyObject_GetItem(mapping, key)


def c_getattr(obj, name):
    api = _api()
    if api is None:
        return getattr(obj, name)
    return api.PyObject_GetAttr(obj, name)


def c_hasattr(obj, name):
    api = _api()
    if api is None:
        return hasattr(obj, name)
    return bool(api.PyObject_HasAttr(obj, name))


def c_call(function, args, kwargs=None):
    """Invoke ``function`` through ``PyObject_Call`` (or the Python fallback)."""
    api = _api()
    if api is None:
        return function(*args, **kwargs or {})
    return api.PyObject_Call(function, tuple(args), kwargs or {})


def c_builtin(name):
    """Resolve a builtin without a Python-level ``builtins`` lookup."""
    return c_get(c_builtins(), name)
