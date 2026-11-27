import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from bs_api.crypto import (
    ApiError,
    CryptoError,
    decode_business_message,
    decrypt_response,
    encrypt_request,
    handle_voucher_binaries,
)


APP_ID = "DEMO_APP_001"
APP_KEY = "0123456789abcdef0123456789"


def legacy_encrypt(app_id: str, app_key: str, data: dict, noise: str) -> dict:
    """按 Api-Tool-Plus 原始 api_client.py 算法构造参考信封。"""
    json_data = json.dumps(data, separators=(",", ":"))
    b64 = base64.b64encode(json_data.encode("utf-8")).decode("utf-8")
    cipher = AES.new(app_key[2:18].encode("utf-8"), AES.MODE_ECB)
    enc = cipher.encrypt(pad(b64.encode("utf-8"), AES.block_size)).hex()
    sign = hashlib.sha512(f"{app_id}{enc}{noise}2.0{app_key}".encode("utf-8")).hexdigest()
    return {"appid": app_id, "data": enc, "noise": noise, "sign": sign, "version": "2.0"}


class TestCrypto(unittest.TestCase):
    def test_encrypt_matches_legacy_protocol_and_roundtrips(self):
        payload = {"busNo": "202611270001", "name": "张三", "amount": 100}
        noise = "00112233445566778899aabbccddeeff"

        expected = legacy_encrypt(APP_ID, APP_KEY, payload, noise)
        actual = encrypt_request(APP_ID, APP_KEY, payload, noise=noise)
        self.assertEqual(actual, expected)

        decrypted = decrypt_response(APP_ID, APP_KEY, actual)
        self.assertEqual(decrypted, payload)

    def test_reject_short_key_and_unsupported_version(self):
        with self.assertRaises(CryptoError):
            encrypt_request(APP_ID, "short_key", {"a": 1})
        with self.assertRaises(CryptoError):
            encrypt_request(APP_ID, APP_KEY, {"a": 1}, version="3.0")
        with self.assertRaises(CryptoError):
            decrypt_response(APP_ID, APP_KEY, {"data": "00", "noise": "1", "sign": "2"}, version="1.0")

    def test_reject_tampered_sign_and_plaintext_response(self):
        env = encrypt_request(APP_ID, APP_KEY, {"result": "S0000"}, noise="a" * 32)
        env["sign"] = "0" * 128
        with self.assertRaises(CryptoError):
            decrypt_response(APP_ID, APP_KEY, env)

        with self.assertRaises(CryptoError) as ctx:
            decrypt_response(APP_ID, APP_KEY, {"code": 500, "msg": "plaintext error"})
        self.assertIn("明文错误响应", str(ctx.exception))

    def test_decode_business_message_variants(self):
        inner = {"voucherCode": "VCH001", "voucherId": "VID001"}
        b64_json = base64.b64encode(json.dumps(inner).encode("utf-8")).decode("ascii")
        decoded, changed = decode_business_message({"result": "S0000", "message": b64_json})
        self.assertTrue(changed)
        self.assertEqual(decoded["message"], inner)

        b64_text = base64.b64encode("业务流水号重复".encode("utf-8")).decode("ascii")
        decoded2, changed2 = decode_business_message({"result": "E0001", "message": b64_text})
        self.assertTrue(changed2)
        self.assertEqual(decoded2["message"], "业务流水号重复")

        decoded3, changed3 = decode_business_message({"result": "S0000", "message": '{"k": 1}'})
        self.assertTrue(changed3)
        self.assertEqual(decoded3["message"], {"k": 1})

        decoded4, changed4 = decode_business_message({"result": "E0002", "message": "plain message"})
        self.assertFalse(changed4)
        self.assertEqual(decoded4["message"], "plain message")

    def test_handle_voucher_binaries_save_and_omit(self):
        pdf_bytes = b"%PDF-1.4\n%test\n"
        xml_bytes = b"<voucher><id>1</id></voucher>"
        msg = {
            "voucherFile": base64.b64encode(pdf_bytes).decode("ascii"),
            "voucherXml": base64.b64encode(xml_bytes).decode("ascii"),
        }

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            processed, saved = handle_voucher_binaries(msg, save_dir=out_dir, file_prefix="../VCH/001")
            self.assertEqual(len(saved), 2)
            self.assertEqual((out_dir / "VCH_001.pdf").read_bytes(), pdf_bytes)
            self.assertEqual((out_dir / "VCH_001.xml").read_bytes(), xml_bytes)
            self.assertIn("saved_to", processed["voucherFile"])

        large_b64 = "A" * 600
        omitted, saved_none = handle_voucher_binaries({"voucherFile": large_b64})
        self.assertEqual(saved_none, [])
        self.assertTrue(omitted["voucherFile"]["omitted_base64"])

        with self.assertRaises(ApiError):
            handle_voucher_binaries({"voucherFile": "not_valid_base64!"}, save_dir=Path("/tmp"))


if __name__ == "__main__":
    unittest.main()
