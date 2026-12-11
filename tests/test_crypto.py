import unittest

from bridge.crypto import (
    CryptoError,
    compute_signature,
    decrypt_payload,
    encrypt_payload,
    verify_signature,
)
from bridge.feishu import FeishuError


class EncryptDecryptTest(unittest.TestCase):
    def test_roundtrip(self):
        payload = {"type": "url_verification", "challenge": "abc", "token": "t"}
        encrypted = encrypt_payload(payload, "k" * 40)
        self.assertEqual(decrypt_payload(encrypted, "k" * 40), payload)

    def test_wrong_key_is_rejected(self):
        encrypted = encrypt_payload({"a": 1}, "right-key")
        with self.assertRaises(CryptoError):
            decrypt_payload(encrypted, "wrong-key")

    def test_garbage_is_rejected(self):
        with self.assertRaises(CryptoError):
            decrypt_payload("!!!not-base64!!!", "k")
        with self.assertRaises(CryptoError):
            decrypt_payload("YWJj", "k")


class SignatureTest(unittest.TestCase):
    def test_signature_matches_feishu_formula(self):
        body = b'{"encrypt":"x"}'
        signature = compute_signature("1700000000", "nonce", "key", body)
        self.assertTrue(verify_signature("1700000000", "nonce", signature, "key", body))

    def test_signature_rejects_tampered_body(self):
        body = b'{"encrypt":"x"}'
        signature = compute_signature("1700000000", "nonce", "key", body)
        self.assertFalse(verify_signature("1700000000", "nonce", signature, "key", b'{"encrypt":"y"}'))

    def test_signature_rejects_stale_timestamp(self):
        body = b"{}"
        signature = compute_signature("1000", "nonce", "key", body)
        self.assertFalse(
            verify_signature("1000", "nonce", signature, "key", body, max_skew_seconds=300, now=2000)
        )
        self.assertTrue(
            verify_signature("1000", "nonce", signature, "key", body, max_skew_seconds=300, now=1100)
        )

    def test_missing_parts_are_rejected(self):
        self.assertFalse(verify_signature("", "n", "s", "key", b"{}"))
        self.assertFalse(verify_signature("1", "n", "s", "", b"{}"))


class FeishuErrorContractTest(unittest.TestCase):
    def test_error_keeps_code_and_permission_flag(self):
        error = FeishuError("boom", code=99991663, permission_related=True)
        self.assertEqual(error.code, 99991663)
        self.assertTrue(error.permission_related)
        self.assertFalse(FeishuError("plain").permission_related)


if __name__ == "__main__":
    unittest.main()
