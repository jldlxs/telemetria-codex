"""MCP stdio server for the Telemetria conversation panel."""

import json
import sys
from pathlib import Path

from rollout import Sessions, mapping, nonnegative_integer, thread_id

SERVER = {"name": "telemetria", "version": "0.2.0"}
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
URI = "ui://telemetria/painel"
MIME = "text/html;profile=mcp-app"
RESOURCE = {"name": "Painel Telemetria", "uri": URI, "mimeType": MIME}
# Codex can keep this process alive after replacing the installed plugin directory.
PANEL_HTML = Path(__file__).with_name("panel.html").read_text(encoding="utf-8")
TOOL = {
    "name": "telemetria",
    "title": "Telemetria",
    "description": "Abre ou atualiza as métricas locais da conversa no painel Telemetria.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "threadId": {"type": "string", "description": "UUID da conversa local"},
            "turnOffset": {"type": "integer", "minimum": 0, "description": "Posição no histórico de turnos"},
        },
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "openWorldHint": False},
    "_meta": {
        "ui": {"resourceUri": URI, "visibility": ["app"]},
        "openai/ui": {"entrypoints": [{"type": "thread"}]},
    },
}
SESSIONS = Sessions()


def selection(params):
    metadata = mapping(params.get("_meta"))
    turn_meta = metadata.get("x-codex-turn-metadata")
    if isinstance(turn_meta, str) and len(turn_meta) < 16_384:
        try:
            turn_meta = json.loads(turn_meta)
        except (ValueError, RecursionError):
            turn_meta = None
    raw_values = [
        metadata.get("threadId"),
        metadata.get("thread_id"),
        mapping(turn_meta).get("thread_id"),
        mapping(params.get("arguments")).get("threadId"),
    ]
    present = [thread_id(raw) for raw in raw_values if raw is not None]
    if not present:
        return None, "missing_context"
    if None in present or len(set(present)) != 1:
        return None, "invalid_context"
    return present[0], None


def call_tool(params):
    tid, error = selection(params)
    offset = nonnegative_integer(mapping(params.get("arguments")).get("turnOffset")) or 0
    data = {"status": error} if error else SESSIONS.read(tid, offset)
    # MCP result metadata is reserved for the panel, leaving a generic model-visible message.
    return {
        "content": [{"type": "text", "text": "Métricas disponíveis no painel Telemetria."}],
        "_meta": {"telemetry": data},
    }


class RpcError(Exception):
    def __init__(self, code, message):
        self.code = code
        self.message = message


def dispatch(method, params):
    if method == "initialize":
        version = params.get("protocolVersion")
        return {
            "protocolVersion": version if version in PROTOCOLS else PROTOCOLS[0],
            "serverInfo": SERVER,
            "capabilities": {"tools": {}, "resources": {}},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "resources/list":
        return {"resources": [RESOURCE]}
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read":
        if params.get("uri") != URI:
            raise RpcError(-32002, "Resource not found")
        return {"contents": [{"uri": URI, "mimeType": MIME, "text": PANEL_HTML,
                              "_meta": {"ui": {"csp": {}}}}]}
    if method == "tools/call":
        if params.get("name") != TOOL["name"]:
            raise RpcError(-32602, "Unknown tool")
        return call_tool(params)
    raise RpcError(-32601, "Method not found")


def respond(line):
    request_id = None
    try:
        try:
            request = json.loads(line)
        except (ValueError, RecursionError):
            raise RpcError(-32700, "Parse error")
        if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str)):
            raise RpcError(-32600, "Invalid request")
        if "id" not in request:
            return None
        request_id = request["id"]
        result = dispatch(request["method"], mapping(request.get("params")))
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    except RpcError as error:
        return {"jsonrpc": "2.0", "id": request_id,
                "error": {"code": error.code, "message": error.message}}
    except (OSError, ValueError, RecursionError):
        return {"jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32603, "message": "Internal error"}}


if __name__ == "__main__":
    for line in sys.stdin.buffer:
        reply = respond(line)
        if reply is not None:
            print(json.dumps(reply, ensure_ascii=True, allow_nan=False), flush=True)
