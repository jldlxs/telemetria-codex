import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class TestResource(unittest.TestCase):
    def test_running_server_can_serve_panel_after_cache_replacement(self):
        source = Path(__file__).resolve().parents[1] / "plugins" / "telemetria" / "server"
        with tempfile.TemporaryDirectory() as tmp:
            server = Path(tmp) / "server"
            shutil.copytree(source, server)
            resource = (server / "panel.html").read_text(encoding="utf-8")
            with subprocess.Popen(
                [sys.executable, "-B", str(server / "main.py")],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            ) as process:
                try:
                    process.stdin.write(json.dumps({
                        "jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25"},
                    }) + "\n")
                    process.stdin.flush()
                    self.assertIn("serverInfo", json.loads(process.stdout.readline())["result"])
                    # A marketplace upgrade can remove the previous version before a tab reopens.
                    shutil.rmtree(server)
                    output, _ = process.communicate(json.dumps({
                        "jsonrpc": "2.0", "id": 2, "method": "resources/read",
                        "params": {"uri": "ui://telemetria/painel"},
                    }) + "\n", timeout=5)
                    reply = json.loads(output)
                    self.assertNotIn("error", reply)
                    self.assertEqual(resource, reply["result"]["contents"][0]["text"])
                finally:
                    if process.poll() is None:
                        process.kill()
