"""RF 计算器桥接的 stdio 超时、进程回收与并发回归。"""

import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from _harness import add_path, contains, eq, ok, run

add_path("backend")
import mcp_bridge as bridge  # noqa: E402


_FAKE_SERVER = """\
import json
import sys
import time

for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    result = {}
    if request["method"] == "tools/call":
        slug = request["params"]["arguments"]["slug"]
        if slug == "silent":
            time.sleep(20)
        result = {"content": [{"type": "text", "text": json.dumps({"slug": slug})}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


def test_installed_bridge_is_optional_and_discovered_in_user_data():
    import agent

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        data = root / "data"
        installed = data / "rftools" / "node_modules" / "rftools-mcp" / "dist" / "mcp-server.cjs"
        app_module = root / "program" / "backend" / "mcp_bridge.py"
        turn = agent.Turn({}, history=[])

        def offered_tools():
            return {schema["function"]["name"] for schema in turn._tool_schemas({})}

        with (patch.dict(os.environ, {"ADS_AGENT_RFTOOLS_SCRIPT": ""}),
              patch.object(bridge, "__file__", str(app_module)),
              patch.object(bridge.paths, "data_root", return_value=str(data)),
              patch.object(bridge, "_node_exe", return_value=sys.executable)):
            ok(not (bridge.TOOL_NAMES & offered_tools()))
            contains(bridge.calculator_info({"slug": "demo"})["error"], "安装说明")

            installed.parent.mkdir(parents=True)
            installed.write_text("// installed by npm", encoding="utf-8")
            eq(bridge._server_script(), str(installed))
            ok(bridge.TOOL_NAMES <= offered_tools())

            explicit = root / "custom.cjs"
            explicit.write_text("// user override", encoding="utf-8")
            with patch.dict(os.environ, {"ADS_AGENT_RFTOOLS_SCRIPT": str(explicit)}):
                eq(bridge._server_script(), str(explicit))

            with patch.object(bridge, "_node_exe", side_effect=bridge.McpBridgeError("no node")):
                ok(not (bridge.TOOL_NAMES & offered_tools()))


def test_silent_child_is_reaped_and_concurrent_calls_recover():
    with tempfile.TemporaryDirectory() as directory:
        script = Path(directory) / "server.py"
        script.write_text(_FAKE_SERVER, encoding="utf-8")
        with (patch.object(bridge, "_node_exe", return_value=sys.executable),
              patch.object(bridge, "_server_script", return_value=str(script)),
              patch.object(bridge, "_client", None)):
            try:
                eq(bridge.calculator_info({"slug": "warmup"}), {"slug": "warmup"})
                child = bridge._client._proc
                started = time.monotonic()
                with patch.object(bridge, "_RPC_TIMEOUT_S", 0.3):
                    result = bridge.calculator_info({"slug": "silent"})
                contains(result["error"], "响应超时")
                ok(time.monotonic() - started < 5, "客户端不应等到静默子进程退出")
                ok(child.poll() is not None, "超时后必须回收子进程")
                eq(bridge._client, None)
                slugs = [f"calc-{i}" for i in range(12)]
                with ThreadPoolExecutor(max_workers=4) as executor:
                    results = list(executor.map(
                        lambda slug: bridge.calculator_info({"slug": slug}), slugs))
                eq(results, [{"slug": slug} for slug in slugs])
            finally:
                if bridge._client is not None:
                    bridge._client.close()


if __name__ == "__main__":
    sys.exit(run(globals()))
