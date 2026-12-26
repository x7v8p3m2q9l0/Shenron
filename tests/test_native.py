"""Tests for the native shim, two-layer page encryption and lazy decryption."""

import contextlib
import io
import types
import unittest

import utils.native_runtime as native_runtime
import utils.native_shim as native_shim
from vm.vm import main


def run_generated(source, **kwargs):
    code = compile(source, "<native-test>", "exec")
    generated = main(types.FunctionType(code, {}), **kwargs)
    namespace = {"__name__": "__main__"}
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        exec(generated, namespace)
    return output.getvalue(), generated, namespace


def find_code_refs(namespace):
    for value in namespace.values():
        if isinstance(value, dict) and () in value:
            candidate = value[()]
            if hasattr(candidate, "instructions"):
                return value
    raise AssertionError("generated code refs not found")


class CryptoTests(unittest.TestCase):
    def setUp(self):
        self.library = native_shim.compile_native_library()

    def test_key_material_roundtrip(self):
        import random

        rng = random.Random(1234)
        key1, key2, nonce = native_shim.generate_key_material(rng)
        packed = native_shim.pack_key_material(key1, key2, nonce, rng)
        packed = [bytes(item) for item in packed]
        self.assertEqual(
            native_runtime.unpack_key_material(packed), (key1, key2, nonce)
        )

    def test_python_crypto_roundtrip(self):
        data = bytes(range(256)) * 5
        key1 = bytes(range(32))
        key2 = bytes(range(32, 64))
        nonce = bytes(range(12))
        shim = native_runtime.Shim(None)
        encrypted = shim.crypt_copy(data, key1, key2, nonce, False)
        self.assertNotEqual(encrypted, data)
        self.assertEqual(shim.crypt_copy(encrypted, key1, key2, nonce, True), data)

    def test_native_matches_python(self):
        if not self.library:
            self.skipTest("no C compiler available")
        import random

        rng = random.Random(99)
        shim = native_runtime.Shim(self.library)
        self.assertTrue(shim.native)
        for size in (0, 1, 63, 64, 65, 4096, 10000):
            data = bytes(rng.randrange(256) for _ in range(size))
            key1 = bytes(rng.randrange(256) for _ in range(32))
            key2 = bytes(rng.randrange(256) for _ in range(32))
            nonce = bytes(rng.randrange(256) for _ in range(12))
            native = shim.crypt_copy(data, key1, key2, nonce, False)
            fallback = native_runtime.Shim(None).crypt_copy(
                data, key1, key2, nonce, False
            )
            self.assertEqual(native, fallback)
            self.assertEqual(
                shim.crypt_copy(native, key1, key2, nonce, True), data
            )

    def test_native_memory_protection(self):
        if not self.library:
            self.skipTest("no C compiler available")
        shim = native_runtime.Shim(self.library)
        page = shim.page_alloc(4096)
        self.assertIsNotNone(page)
        page.write(b"guard")
        self.assertTrue(page.protect(0))
        self.assertTrue(page.protect(1))
        shim.page_free(page)
        shim.close()


class PageDecryptionTests(unittest.TestCase):
    def test_pages_decrypt_lazily_and_cache_is_bounded(self):
        source = "\n".join("v%d = %d" % (i, i) for i in range(40))
        source += "\nprint(v0 + v39)\n"
        output, generated, namespace = run_generated(
            source, random_seed=5, page_size=1, native=False, cache_pages=3
        )
        self.assertEqual(output.strip(), "39")
        refs = find_code_refs(namespace)
        pages = refs[()].pages
        self.assertIsNotNone(pages)
        self.assertEqual(pages.total, len(pages.page_sizes))
        self.assertLessEqual(len(pages._cache), 3)

    def test_wipe_zeroes_ciphertext_and_keys(self):
        output, generated, namespace = run_generated(
            "print('wipe')\n", random_seed=6, page_size=8, native=False
        )
        self.assertEqual(output.strip(), "wipe")
        refs = find_code_refs(namespace)
        pages = refs[()].pages
        self.assertTrue(any(any(blob) for blob in pages._page_blobs))
        pages.wipe()
        self.assertFalse(any(any(blob) for blob in pages._page_blobs))
        self.assertFalse(any(pages._key1))
        self.assertFalse(any(pages._key2))
        self.assertFalse(any(pages._nonce))
        self.assertEqual(len(pages._cache), 0)

    def test_plaintext_bundle_still_supported(self):
        output, generated, namespace = run_generated(
            "print('legacy', 3 * 3)\n", random_seed=7, page_size=0
        )
        self.assertEqual(output.strip(), "legacy 9")
        refs = find_code_refs(namespace)
        self.assertIsNone(refs[()].pages)


if __name__ == "__main__":
    unittest.main()
