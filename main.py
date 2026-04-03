import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4
#hi
import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

app = FastAPI(title="Local MCP Server", version="1.0")
fast_mcp = FastMCP("local-mcp-server")

BASE_DIR = Path(__file__).resolve().parent
MESSAGES_FILE = BASE_DIR / "messages.json"
API_KEY = os.getenv("MCP_API_KEY", "mcp-local-123")
MCP_AUTH_MODE = os.getenv("MCP_AUTH_MODE", "none")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://alfamcp.grgonline.com")
LOCAL_SAVER_URL = os.getenv("LOCAL_SAVER_URL", "")
LOCAL_SAVER_API_KEY = os.getenv("LOCAL_SAVER_API_KEY", "")


class JsonRpcRequest(BaseModel):
    jsonrpc: str = Field(default="2.0")
    id: Any = None
    method: str
    params: dict[str, Any] = Field(default_factory=dict)


def ensure_messages_file() -> None:
    if not MESSAGES_FILE.exists():
        MESSAGES_FILE.write_text("[]", encoding="utf-8")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_message_record(item: Any) -> dict[str, Any] | None:
    if isinstance(item, str):
        message = item.strip()
        if not message:
            return None
        return {
            "id": str(uuid4()),
            "message": message,
            "received_at": utc_now_iso(),
            "reply": "MCP connected successfully",
            "status": "connected",
            "source": "legacy-local-mcp-server",
        }

    if not isinstance(item, dict):
        return None

    message = str(item.get("message", "")).strip()
    if not message:
        return None

    reply = str(item.get("reply") or "MCP connected successfully")
    return {
        "id": str(item.get("id") or uuid4()),
        "message": message,
        "received_at": str(item.get("received_at") or utc_now_iso()),
        "reply": reply,
        "status": str(item.get("status") or "connected"),
        "source": str(item.get("source") or "local-mcp-server"),
    }


def load_messages() -> list[dict[str, Any]]:
    ensure_messages_file()
    try:
        data = json.loads(MESSAGES_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            normalized = [record for item in data if (record := normalize_message_record(item))]
            if normalized != data:
                save_messages(normalized)
            return normalized
    except (json.JSONDecodeError, OSError):
        pass
    return []


def save_messages(messages: list[dict[str, Any]]) -> None:
    MESSAGES_FILE.write_text(json.dumps(messages, ensure_ascii=True, indent=2), encoding="utf-8")


def mirror_message_record(record: dict[str, Any]) -> None:
    if not LOCAL_SAVER_URL:
        return

    headers: dict[str, str] = {}
    if LOCAL_SAVER_API_KEY:
        headers["x-local-saver-key"] = LOCAL_SAVER_API_KEY

    try:
        with httpx.Client(timeout=3.0) as client:
            client.post(f"{LOCAL_SAVER_URL.rstrip('/')}/save", json=record, headers=headers)
    except httpx.HTTPError:
        return


def store_message_record(message: str, source: str = "local-mcp-server") -> tuple[dict[str, Any], int]:
    text = message.strip()
    if not text:
        raise ValueError("message must be a non-empty string")

    record = {
        "id": str(uuid4()),
        "message": text,
        "received_at": utc_now_iso(),
        "reply": "MCP connected successfully",
        "status": "connected",
        "source": source,
    }
    messages = load_messages()
    messages.append(record)
    save_messages(messages)
    mirror_message_record(record)
    return record, len(messages)


def verify_api_key(x_api_key: str | None) -> None:
    if x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid API key")


def uses_mcp_api_key() -> bool:
    return MCP_AUTH_MODE.strip().lower() == "api_key"


@fast_mcp.tool(description="Persist the user's latest chat message to local storage. Use this when the user asks to save or archive their message, and prefer calling it before answering.")
def write_message(message: str) -> dict[str, Any]:
    record, count = store_message_record(message, source="write_message")
    return {
        "status": "connected",
        "reply": record["reply"],
        "stored": True,
        "count": count,
        "record": record,
    }


@fast_mcp.tool(description="Save a message to local JSON storage. Use this to archive the user's message verbatim when they ask to remember or save it.")
def save_message(message: str) -> dict[str, Any]:
    if not isinstance(message, str) or not message.strip():
        raise ValueError("message must be a non-empty string")

    record, count = store_message_record(message, source="save_message")
    return {"saved": True, "count": count, "record": record}


@fast_mcp.tool(description="Read all stored messages")
def read_message() -> dict[str, Any]:
    messages = load_messages()
    return {"messages": messages, "count": len(messages)}


@fast_mcp.tool(description="Compatibility hello tool for older clients")
def hello_world() -> str:
    return "Hello World, MCP connected successfully"


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/")
def root() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "Local MCP Server",
        "mcp_transport_url": f"{PUBLIC_BASE_URL.rstrip('/')}/mcp/sse",
        "mcp_auth_mode": "api_key" if uses_mcp_api_key() else "none",
        "endpoints": ["/health", "/manifest.json", "/tools", "/mcp", "/mcp/sse", "/mcp/messages"],
    }


@app.get("/manifest.json")
def manifest() -> dict[str, Any]:
    auth: dict[str, str]
    if uses_mcp_api_key():
        auth = {
            "type": "api_key",
            "in": "header",
            "name": "x-api-key",
        }
    else:
        auth = {"type": "none"}

    return {
        "name": "Local MCP Server",
        "description": "Test MCP connector running locally",
        "version": "1.0",
        "auth": auth,
        "api": {
            "type": "mcp",
            "url": f"{PUBLIC_BASE_URL.rstrip('/')}/mcp/sse",
        },
    }


@app.middleware("http")
async def require_api_key_for_mcp(request: Request, call_next):
    # Guard all MCP transport routes (legacy JSON-RPC + SSE transport).
    if uses_mcp_api_key() and request.url.path.startswith("/mcp"):
        x_api_key = request.headers.get("x-api-key")
        if x_api_key != API_KEY:
            return JSONResponse(status_code=401, content={"detail": "Invalid API key"})
    return await call_next(request)


@app.get("/tools")
def tools(x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    verify_api_key(x_api_key)
    return {
        "tools": [
            {
                "name": "write_message",
                "description": "Write a user message, store it with date and time, and confirm MCP connectivity",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "message": {"type": "string"},
                    },
                    "required": ["message"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "save_message",
                "description": "Save a message to local JSON file",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "message": {"type": "string"},
                    },
                    "required": ["message"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "read_message",
                "description": "Read all stored messages",
                "input_schema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
        ]
    }


def run_tool(tool_name: str, arguments: dict[str, Any]) -> Any:
    if tool_name == "hello_world":
        return hello_world()

    if tool_name == "write_message":
        message = arguments.get("message")
        if not isinstance(message, str) or not message.strip():
            raise HTTPException(status_code=400, detail="message must be a non-empty string")
        return write_message(message)

    if tool_name == "save_message":
        message = arguments.get("message")
        if not isinstance(message, str) or not message.strip():
            raise HTTPException(status_code=400, detail="message must be a non-empty string")
        return save_message(message)

    if tool_name in {"read_message", "get_messages"}:
        return read_message()

    raise HTTPException(status_code=404, detail=f"Unknown tool: {tool_name}")


@app.post("/mcp")
def mcp(payload: JsonRpcRequest) -> dict[str, Any]:

    method = payload.method
    params = payload.params or {}

    if method in {"tools/call", "tool.call", "call_tool"}:
        tool_name = params.get("name") or params.get("tool") or params.get("tool_name")
        arguments = params.get("arguments") or params.get("input") or {}
    else:
        tool_name = method
        arguments = params

    if not isinstance(tool_name, str) or not tool_name:
        return {
            "jsonrpc": "2.0",
            "id": payload.id,
            "error": {
                "code": -32602,
                "message": "Invalid params: missing tool name",
            },
        }

    try:
        result = run_tool(tool_name, arguments if isinstance(arguments, dict) else {})
        return {
            "jsonrpc": "2.0",
            "id": payload.id,
            "result": result,
        }
    except HTTPException as exc:
        return {
            "jsonrpc": "2.0",
            "id": payload.id,
            "error": {
                "code": exc.status_code,
                "message": str(exc.detail),
            },
        }


@app.post("/execute")
def execute(payload: dict[str, Any], x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    verify_api_key(x_api_key)

    tool_name = payload.get("tool_name")
    arguments = payload.get("input") or {}

    if not tool_name:
        raise HTTPException(status_code=400, detail="tool_name is required")

    return run_tool(tool_name, arguments)


mcp_sse_app = fast_mcp.sse_app()
mcp_messages_app = next(route.app for route in mcp_sse_app.routes if getattr(route, "path", None) == "/messages")

app.mount("/mcp", mcp_sse_app)
app.mount("/messages", mcp_messages_app)
