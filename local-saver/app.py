import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

app = FastAPI(title="Local Message Saver", version="1.0")

DATA_DIR = Path(os.getenv("LOCAL_SAVER_DATA_DIR", "/data"))
MESSAGES_FILE = DATA_DIR / "messages.json"
API_KEY = os.getenv("LOCAL_SAVER_API_KEY", "")


class SavePayload(BaseModel):
    id: str | None = None
    message: str
    received_at: str | None = None
    reply: str | None = None
    status: str | None = None
    source: str | None = None


def ensure_messages_file() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not MESSAGES_FILE.exists():
        MESSAGES_FILE.write_text("[]", encoding="utf-8")


def verify_api_key(x_local_saver_key: str | None) -> None:
    if API_KEY and x_local_saver_key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid local saver key")


def load_messages() -> list[dict[str, Any]]:
    ensure_messages_file()
    try:
        data = json.loads(MESSAGES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []


def save_messages(messages: list[dict[str, Any]]) -> None:
    ensure_messages_file()
    MESSAGES_FILE.write_text(json.dumps(messages, ensure_ascii=True, indent=2), encoding="utf-8")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "local-saver"}


@app.get("/messages")
def read_messages(x_local_saver_key: str | None = Header(default=None)) -> dict[str, Any]:
    verify_api_key(x_local_saver_key)
    messages = load_messages()
    return {"count": len(messages), "messages": messages}


@app.post("/save")
def save(payload: SavePayload, x_local_saver_key: str | None = Header(default=None)) -> dict[str, Any]:
    verify_api_key(x_local_saver_key)

    record = {
        "id": payload.id or "",
        "message": payload.message.strip(),
        "received_at": payload.received_at or datetime.now(timezone.utc).isoformat(),
        "reply": payload.reply or "",
        "status": payload.status or "saved",
        "source": payload.source or "remote-forward",
    }
    if not record["message"]:
        raise HTTPException(status_code=400, detail="message must be a non-empty string")

    messages = load_messages()
    messages.append(record)
    save_messages(messages)
    return {"ok": True, "count": len(messages), "record": record}
