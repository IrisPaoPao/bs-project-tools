import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
import zipfile

from bs_api.config import (
    import_api_tool_plus,
    load_config,
    mask_profile,
    resolve_profile,
    save_config,
)
from bs_api.crypto import ApiError


SAMPLE_KEY = "0123456789abcdef0123456789"


class TestConfig(unittest.TestCase):
    def test_save_and_load_permissions_and_masking(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "nested" / "config.json"
            cfg = {
                "default_profile": "demo",
                "profiles": {
                    "demo": {
                        "url": "http://api.example.internal/demo/",
                        "app_id": "DEMO_APP_001",
                        "app_key": SAMPLE_KEY,
                        "default_branch": "VOUCHER",
                    },
                    "env_prof": {
                        "url": "https://api.example.internal",
                        "app_id": "DEMO_APP_002",
                        "app_key_env": "TEST_BS_API_KEY",
                    },
                },
            }
            save_config(cfg_file, cfg)
            self.assertEqual(stat.S_IMODE(cfg_file.stat().st_mode), 0o600)

            loaded = load_config(cfg_file)
            resolved = resolve_profile(loaded)
            self.assertEqual(resolved.url, "http://api.example.internal/demo")
            self.assertEqual(resolved.app_key, SAMPLE_KEY)
            self.assertEqual(resolved.default_branch, "VOUCHER")

            masked = mask_profile("demo", loaded["profiles"]["demo"], True)
            self.assertNotIn(SAMPLE_KEY, json.dumps(masked))
            self.assertIn("****6789", masked["app_key_source"])

            os.chmod(cfg_file, 0o644)
            with self.assertRaises(ApiError):
                load_config(cfg_file)

    def test_resolve_profile_from_env_and_adhoc(self):
        old = os.environ.get("TEST_BS_API_KEY")
        os.environ["TEST_BS_API_KEY"] = SAMPLE_KEY
        try:
            resolved = resolve_profile(
                {"default_profile": None, "profiles": {}},
                url="http://api.example.internal/",
                app_id="ADHOC_01",
                app_key_env="TEST_BS_API_KEY",
            )
            self.assertEqual(resolved.url, "http://api.example.internal")
            self.assertEqual(resolved.app_id, "ADHOC_01")
            self.assertEqual(resolved.app_key, SAMPLE_KEY)
        finally:
            if old is None:
                os.environ.pop("TEST_BS_API_KEY", None)
            else:
                os.environ["TEST_BS_API_KEY"] = old

    def test_import_api_tool_plus_json_and_zip(self):
        raw_items = [
            {
                "name": "valid-a",
                "url": "http://api.example.internal/a/",
                "app_id": "APP_A",
                "app_key": SAMPLE_KEY,
            },
            {
                "name": "valid-a",
                "url": "http://api.example.internal/b",
                "app_id": "APP_B",
                "app_key": SAMPLE_KEY,
            },
            {"name": "bad-url", "url": "df", "app_id": "X", "app_key": SAMPLE_KEY},
            {"name": "bad-key", "url": "http://api.example.internal", "app_id": "X", "app_key": "short"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "api_config.json"
            json_path.write_text(json.dumps(raw_items, ensure_ascii=False), encoding="utf-8")

            imported, skipped = import_api_tool_plus(json_path)
            self.assertEqual(list(imported.keys()), ["valid-a", "valid-a-2"])
            self.assertEqual(len(skipped), 2)
            self.assertEqual(imported["valid-a"]["url"], "http://api.example.internal/a")

            zip_path = Path(tmp) / "PythonProject.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("__MACOSX/PythonProject/ApiToolPlusConfig/config/._api_config.json", b"junk")
                zf.writestr("PythonProject/ApiToolPlusConfig/config/api_config.json", json.dumps(raw_items))

            z_imported, z_skipped = import_api_tool_plus(zip_path, prefix="imp-")
            self.assertEqual(list(z_imported.keys()), ["imp-valid-a", "imp-valid-a-2"])
            self.assertEqual(len(z_skipped), 2)


if __name__ == "__main__":
    unittest.main()
