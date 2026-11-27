import base64
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlparse

from bs_api.cli import main
from bs_api.crypto import decrypt_response, encrypt_request


APP_ID = "DEMO_APP_001"
APP_KEY = "0123456789abcdef0123456789"


class MockState:
    def __init__(self):
        self.requests = []


def make_handler(state: MockState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, code: int, body):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/api/industryApiDemo/getTypeList":
                self._send_json(200, ["VOUCHER", "COMMON"])
                return
            if parsed.path == "/api/industryApiDemo/getVersionList":
                self._send_json(200, ["2.0"])
                return
            if parsed.path == "/api/industryApiDemo/getAPIList":
                qs = parse_qs(parsed.query)
                branch = qs.get("type", ["VOUCHER"])[0]
                self._send_json(
                    200,
                    [
                        {
                            "name": "凭证开具接口",
                            "method": "invoiceBusVoucher",
                            "branch": branch,
                            "path": f"/api/{branch.lower()}/invoiceBusVoucher",
                            "desc": "电子凭证开具",
                            "json": json.dumps({"busNo": "", "voucherBusType": "26"}),
                        },
                        {
                            "name": "凭证下载接口",
                            "method": "downloadVoucherByCode",
                            "branch": branch,
                            "path": f"/api/{branch.lower()}/downloadVoucherByCode",
                            "desc": "下载 PDF/XML",
                            "json": json.dumps({"voucherCode": ""}),
                        },
                    ],
                )
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            envelope = json.loads(raw.decode("utf-8"))
            req_payload = decrypt_response(APP_ID, APP_KEY, envelope)
            state.requests.append((self.path, req_payload))

            if self.path == "/api/voucher/invoiceBusVoucher":
                inner = {"voucherCode": "VCH-001", "voucherId": "ID-001", "createTime": "2026-11-27 10:00:00"}
                resp = {"result": "S0000", "message": base64.b64encode(json.dumps(inner).encode("utf-8")).decode("ascii")}
            elif self.path == "/api/voucher/queryVoucherByBusNo":
                inner = {"busNo": req_payload["busNo"], "voucherCode": "VCH-001"}
                resp = {"result": "S0000", "message": base64.b64encode(json.dumps(inner).encode("utf-8")).decode("ascii")}
            elif self.path == "/api/voucher/writeOffVoucherByCode":
                resp = {"result": "E1001", "message": base64.b64encode("凭证已作废".encode("utf-8")).decode("ascii")}
            elif self.path == "/api/voucher/downloadVoucherByCode":
                inner = {
                    "voucherFile": base64.b64encode(b"%PDF-mock").decode("ascii"),
                    "voucherXml": base64.b64encode(b"<xml>mock</xml>").decode("ascii"),
                }
                resp = {"result": "S0000", "message": base64.b64encode(json.dumps(inner).encode("utf-8")).decode("ascii")}
            else:
                resp = {"result": "S0000", "message": base64.b64encode(json.dumps(req_payload).encode("utf-8")).decode("ascii")}

            resp_env = encrypt_request(APP_ID, APP_KEY, resp)
            self._send_json(200, resp_env)

    return Handler


class TestCliEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.state = MockState()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cls.state))
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _run_cli(self, argv):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_full_cli_workflow(self):
        env_var = "BS_API_TEST_CLI_KEY"
        os.environ[env_var] = APP_KEY
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cfg_path = Path(tmp) / "cfg.json"
                dl_dir = Path(tmp) / "downloads"

                # 1. config add & list
                code, out, err = self._run_cli([
                    "--config", str(cfg_path),
                    "config", "add", "local",
                    "--url", self.base_url,
                    "--app-id", APP_ID,
                    "--app-key-env", env_var,
                    "--branch", "VOUCHER",
                    "--default",
                ])
                self.assertEqual(code, 0, err)

                code, out, err = self._run_cli(["--config", str(cfg_path), "config", "list"])
                self.assertEqual(code, 0, err)
                self.assertNotIn(APP_KEY, out)
                self.assertIn(f"env:{env_var}", out)

                # 2. discovery & template (global options after subcommand)
                code, out, err = self._run_cli(["types", "--config", str(cfg_path), "-p", "local"])
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out)["types"], ["VOUCHER", "COMMON"])

                code, out, err = self._run_cli(["--config", str(cfg_path), "apis", "--search", "download"])
                self.assertEqual(code, 0, err)
                apis = json.loads(out)["apis"]
                self.assertEqual(len(apis), 1)
                self.assertEqual(apis[0]["method"], "downloadVoucherByCode")

                code, out, err = self._run_cli(["--config", str(cfg_path), "template", "invoiceBusVoucher"])
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out)["voucherBusType"], "26")

                # 3. dry-run does not hit server
                before_count = len(self.state.requests)
                code, out, err = self._run_cli([
                    "--config", str(cfg_path),
                    "voucher", "issue",
                    "-d", '{"busNo":"BN-1","busDateTime":"2026-11-27 10:00:00.000","voucherBusType":"26","voucherParams":{}}',
                    "--dry-run",
                ])
                self.assertEqual(code, 0, err)
                self.assertTrue(json.loads(out)["dry_run"])
                self.assertEqual(len(self.state.requests), before_count)

                # 4. real issue + query + download
                code, out, err = self._run_cli([
                    "--config", str(cfg_path),
                    "voucher", "issue",
                    "-d", '{"busNo":"BN-1","busDateTime":"2026-11-27 10:00:00.000","voucherBusType":"26","voucherParams":{}}',
                ])
                self.assertEqual(code, 0, err)
                res_issue = json.loads(out)
                self.assertTrue(res_issue["ok"])
                self.assertEqual(res_issue["message"]["voucherCode"], "VCH-001")

                code, out, err = self._run_cli([
                    "--config", str(cfg_path),
                    "voucher", "query", "--bus-no", "BN-1",
                ])
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out)["message"]["voucherCode"], "VCH-001")

                code, out, err = self._run_cli([
                    "--config", str(cfg_path),
                    "voucher", "download", "--voucher-code", "VCH-001", "--save-dir", str(dl_dir),
                ])
                self.assertEqual(code, 0, err)
                self.assertEqual((dl_dir / "VCH-001.pdf").read_bytes(), b"%PDF-mock")
                self.assertEqual((dl_dir / "VCH-001.xml").read_bytes(), b"<xml>mock</xml>")

                # 5. business failure returns exit code 2 with decoded Chinese message
                code, out, err = self._run_cli([
                    "--config", str(cfg_path),
                    "voucher", "writeoff",
                    "--voucher-code", "VCH-001",
                    "--operator", "张三",
                    "--reason", "测试作废",
                ])
                self.assertEqual(code, 2, err)
                res_wo = json.loads(out)
                self.assertFalse(res_wo["ok"])
                self.assertEqual(res_wo["result"], "E1001")
                self.assertEqual(res_wo["message"], "凭证已作废")

                # 6. offline crypto encrypt & decrypt
                code, enc_out, err = self._run_cli([
                    "--config", str(cfg_path),
                    "crypto", "encrypt",
                    "-d", '{"hello":"world"}',
                    "--noise", "f" * 32,
                ])
                self.assertEqual(code, 0, err)
                code, dec_out, err = self._run_cli([
                    "--config", str(cfg_path),
                    "crypto", "decrypt",
                    "-d", enc_out,
                ])
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(dec_out), {"hello": "world"})
        finally:
            os.environ.pop(env_var, None)


if __name__ == "__main__":
    unittest.main()
