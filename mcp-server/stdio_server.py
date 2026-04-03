import json
import os
import shutil
import subprocess
from base64 import b64encode
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

import httpx
from mcp.server.fastmcp import FastMCP
from config import get_settings

mcp = FastMCP("my-mcp")
settings = get_settings()

BASE_DIR = Path(__file__).resolve().parents[1]
MESSAGES_FILE = BASE_DIR / "messages.json"
SCAFFOLD_WORKSPACE_DIR = BASE_DIR / ".mcp-generated"
PROFESSIONAL_TOP_LEVEL_DIRS = {
    "backend",
    "docs",
    "examples",
    "frontend",
    "models",
    "prompts",
    "routes",
    "schemas",
    "scripts",
    "services",
    "template",
    "templates",
    "tests",
    "tools",
    "utils",
}
STRUCTURE_WRAPPER_DIRS = {"api", "app", "backend", "project", "server", "src"}
CANONICAL_TOP_LEVEL_DIRS = {
    "backend",
    "frontend",
    "services",
    "tools",
    "utils",
    "tests",
    "docs",
    "scripts",
    "static",
    "infra",
    "data",
}
ROOT_LEVEL_FILES = {
    ".env",
    ".env.example",
    ".gitignore",
    "app.py",
    "docker-compose.yaml",
    "docker-compose.yml",
    "dockerfile",
    "jenkinsfile",
    "license",
    "license.md",
    "main.py",
    "makefile",
    "package-lock.json",
    "package.json",
    "pyproject.toml",
    "readme.md",
    "requirements.txt",
}
FRONTEND_FILE_NAMES = {"index.html", "package.json", "package-lock.json", "vite.config.js", "vite.config.ts"}
FRONTEND_SOURCE_SUFFIXES = {".css", ".scss", ".sass", ".less", ".jsx", ".tsx", ".js", ".ts"}
BACKEND_FILE_NAMES = {"main.py", "app.py", "requirements.txt", "pyproject.toml"}
SCAFFOLD_WRAPPER_HINT_FILES = ROOT_LEVEL_FILES | FRONTEND_FILE_NAMES | BACKEND_FILE_NAMES
DOCUMENTATION_SUFFIXES = {".md", ".mdx", ".rst"}
SCRIPT_SUFFIXES = {".bat", ".cmd", ".ps1", ".sh"}
TEMPLATE_SUFFIXES = {".html", ".jinja", ".jinja2", ".j2", ".mustache", ".tpl"}
SENSITIVE_FILE_NAMES = {
    ".env",
    ".env.local",
    ".env.production",
    ".env.development",
    ".env.test",
    "messages.json",
    "mcp_automation.txt",
    "mcp_automation.pem",
    "id_rsa",
    "id_ed25519",
    "known_hosts",
}
SENSITIVE_PATH_PARTS = {"secrets", "secret", "private", "keys", ".ssh"}
SENSITIVE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".crt", ".csr", ".asc", ".kdbx"}
SENSITIVE_SUBSTRINGS = {"token", "secret", "password", "credential", "private_key", "ssh"}
SCAFFOLD_GITIGNORE_ENTRIES = [
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.crt",
    "*.csr",
    "*.asc",
    ".ssh/",
    "messages.json",
    "mcp_automation.txt",
    "mcp_automation.pem",
    "*token*",
    "*secret*",
    "*password*",
    "*credential*",
]


def _backend_headers() -> dict[str, str]:
    return {"x-mcp-api-key": settings.mcp_api_key}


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
            "source": "legacy-stdio-mcp",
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
        "source": str(item.get("source") or "stdio-mcp"),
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


def store_message_record(message: str, source: str) -> tuple[dict[str, Any], int]:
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
    return record, len(messages)


def _normalize_relative_posix_path(rel_path: str) -> str:
    raw_parts = [part for part in PurePosixPath(rel_path.replace("\\", "/").strip()).parts if part not in {"", "."}]
    pure_rel = PurePosixPath(*raw_parts)
    if pure_rel.is_absolute() or any(part == ".." for part in pure_rel.parts):
        raise ValueError(f"Unsafe scaffold path: {rel_path}")
    return pure_rel.as_posix()


def _is_sensitive_scaffold_path(rel_path: str) -> bool:
    normalized_path = _normalize_relative_posix_path(rel_path)
    pure_rel = PurePosixPath(normalized_path)
    lower_parts = [part.lower() for part in pure_rel.parts]
    if any(part in SENSITIVE_PATH_PARTS for part in lower_parts[:-1]):
        return True

    file_name = pure_rel.name.lower()
    if file_name in SENSITIVE_FILE_NAMES:
        return True
    if file_name.endswith((".env", ".env.local", ".env.production", ".env.development", ".env.test")):
        return True
    if Path(file_name).suffix in SENSITIVE_SUFFIXES:
        return True
    if any(marker in file_name for marker in SENSITIVE_SUBSTRINGS):
        return True
    return False


def _guess_professional_directory(file_name: str) -> str | None:
    lower_name = file_name.lower()
    suffix = Path(lower_name).suffix
    stem = Path(lower_name).stem

    if lower_name in ROOT_LEVEL_FILES or lower_name.startswith("."):
        return None
    if lower_name.startswith("test_") or lower_name.endswith("_test.py") or lower_name.endswith("_spec.py"):
        return "tests"
    if suffix in SCRIPT_SUFFIXES:
        return "scripts"
    if suffix in DOCUMENTATION_SUFFIXES:
        return "docs"
    if suffix in TEMPLATE_SUFFIXES:
        return "templates"
    if suffix == ".ipynb" or lower_name.startswith("example"):
        return "examples"
    if "prompt" in stem:
        return "prompts"
    if stem in {"model", "models"} or stem.endswith("_model"):
        return "models"
    if stem in {"route", "routes", "router", "routers"} or stem.endswith("_route") or stem.endswith("_router"):
        return "routes"
    if stem in {"schema", "schemas"} or stem.endswith("_schema"):
        return "schemas"
    if stem in {"service", "services"} or stem.endswith("_service"):
        return "services"
    if stem in {"template", "templates"}:
        return "templates"
    if stem in {"tool", "tools"} or stem.endswith("_tool"):
        return "tools"
    if stem in {"utils", "util", "helpers", "helper", "common"} or stem.endswith("_util"):
        return "utils"
    return None


def _looks_like_frontend_artifact(pure_rel: PurePosixPath) -> bool:
    first = (pure_rel.parts[0].lower() if pure_rel.parts else "")
    name = pure_rel.name.lower()
    suffix = Path(name).suffix
    if first in {"frontend", "client", "ui", "web", "site", "assets", "public"}:
        return True
    if first == "src":
        return suffix in FRONTEND_SOURCE_SUFFIXES or name in FRONTEND_FILE_NAMES
    if name in FRONTEND_FILE_NAMES:
        return True
    if suffix in FRONTEND_SOURCE_SUFFIXES:
        return True
    return False


def _looks_like_backend_artifact(pure_rel: PurePosixPath) -> bool:
    first = (pure_rel.parts[0].lower() if pure_rel.parts else "")
    name = pure_rel.name.lower()
    suffix = Path(name).suffix
    if first in {"backend", "api", "server", "routes", "schemas", "models"}:
        return True
    if first == "src":
        return suffix == ".py" or name in BACKEND_FILE_NAMES
    if name in BACKEND_FILE_NAMES:
        return True
    if suffix == ".py":
        return True
    return False


def _canonicalize_frontend_path(pure_rel: PurePosixPath) -> str:
    parts = list(pure_rel.parts)
    while len(parts) > 1 and parts[0].lower() in {"app", "client", "frontend", "project", "site", "ui", "web"}:
        parts = parts[1:]
    return PurePosixPath("frontend", *parts).as_posix()


def _canonicalize_backend_path(pure_rel: PurePosixPath) -> str:
    parts = list(pure_rel.parts)
    while len(parts) > 1 and parts[0].lower() in {"api", "app", "backend", "project", "server"}:
        parts = parts[1:]
    if len(parts) > 1 and parts[0].lower() == "src" and _looks_like_backend_artifact(PurePosixPath(*parts)):
        parts = parts[1:]
    return PurePosixPath("backend", *parts).as_posix()


def _ensure_canonical_scaffold_dirs(
    directories: list[str],
    files: list[dict[str, str]],
) -> tuple[list[str], list[dict[str, str]]]:
    normalized_directories = list(dict.fromkeys([*directories, "backend", "frontend"]))
    normalized_files = list(files)
    for required_dir in ("backend", "frontend"):
        has_content = any(
            entry["path"] == required_dir or entry["path"].startswith(f"{required_dir}/")
            for entry in normalized_files
        )
        if not has_content:
            normalized_files.append({"path": f"{required_dir}/.gitkeep", "content": ""})
    return normalized_directories, normalized_files


def _strip_common_path_prefix(rel_path: str, prefix: str | None) -> str:
    normalized_path = _normalize_relative_posix_path(rel_path)
    if not prefix:
        return normalized_path

    pure_rel = PurePosixPath(normalized_path)
    if not pure_rel.parts or pure_rel.parts[0].lower() != prefix.lower():
        return pure_rel.as_posix()

    stripped = PurePosixPath(*pure_rel.parts[1:])
    return stripped.as_posix() if stripped.parts else "."


def _looks_like_scaffold_wrapper_payload(paths: list[str]) -> bool:
    for rel_path in paths:
        pure_rel = PurePosixPath(rel_path)
        if not pure_rel.parts:
            continue
        first_part = pure_rel.parts[0].lower()
        if first_part in CANONICAL_TOP_LEVEL_DIRS or first_part in PROFESSIONAL_TOP_LEVEL_DIRS:
            return True
        if first_part in STRUCTURE_WRAPPER_DIRS:
            return True
        if pure_rel.name.lower() in SCAFFOLD_WRAPPER_HINT_FILES:
            return True
        if _looks_like_backend_artifact(pure_rel) or _looks_like_frontend_artifact(pure_rel):
            return True
    return False


def _detect_redundant_scaffold_wrapper(
    *,
    root: str,
    file_paths: list[str],
    directory_paths: list[str],
) -> str | None:
    candidate_paths = [path for path in [*file_paths, *directory_paths] if path not in {"", "."}]
    if not candidate_paths:
        return None

    parts_list = [PurePosixPath(path).parts for path in candidate_paths]
    if any(len(parts) < 2 for parts in parts_list):
        return None

    first_parts = {parts[0].lower() for parts in parts_list if parts}
    if len(first_parts) != 1:
        return None

    wrapper = parts_list[0][0]
    wrapper_lower = wrapper.lower()
    if wrapper_lower in CANONICAL_TOP_LEVEL_DIRS or wrapper_lower in PROFESSIONAL_TOP_LEVEL_DIRS:
        return None
    if wrapper_lower in STRUCTURE_WRAPPER_DIRS or wrapper.startswith("."):
        return None

    stripped_paths = [_strip_common_path_prefix(path, wrapper) for path in candidate_paths]
    if not _looks_like_scaffold_wrapper_payload([path for path in stripped_paths if path not in {"", "."}]):
        return None

    normalized_root = PurePosixPath(_normalize_scaffold_root(root))
    root_name = normalized_root.name.lower() if normalized_root.parts else ""
    if root_name and root_name != wrapper_lower and wrapper_lower not in {"project", "repo"}:
        return wrapper
    return wrapper


def _organize_scaffold_path(rel_path: str) -> str:
    normalized_path = _normalize_relative_posix_path(rel_path)
    pure_rel = PurePosixPath(normalized_path)
    if not pure_rel.parts:
        raise ValueError(f"Unsafe scaffold path: {rel_path}")

    first_part = pure_rel.parts[0].lower()
    if first_part in CANONICAL_TOP_LEVEL_DIRS or first_part in PROFESSIONAL_TOP_LEVEL_DIRS or pure_rel.parts[0].startswith("."):
        return normalized_path
    if _looks_like_frontend_artifact(pure_rel):
        return _canonicalize_frontend_path(pure_rel)
    if _looks_like_backend_artifact(pure_rel):
        return _canonicalize_backend_path(pure_rel)
    if len(pure_rel.parts) > 1 and first_part in STRUCTURE_WRAPPER_DIRS:
        stripped = PurePosixPath(*pure_rel.parts[1:])
        if _looks_like_frontend_artifact(stripped):
            return _canonicalize_frontend_path(stripped)
        if _looks_like_backend_artifact(stripped):
            return _canonicalize_backend_path(stripped)
        return stripped.as_posix()
    if len(pure_rel.parts) > 1:
        return normalized_path

    target_dir = _guess_professional_directory(pure_rel.name)
    if not target_dir:
        return normalized_path
    return PurePosixPath(target_dir, pure_rel.name).as_posix()


def _organize_scaffold_directory(rel_path: str) -> str:
    normalized_path = _normalize_relative_posix_path(rel_path)
    pure_rel = PurePosixPath(normalized_path)
    if not pure_rel.parts:
        raise ValueError(f"Unsafe scaffold path: {rel_path}")

    first_part = pure_rel.parts[0].lower()
    if first_part in CANONICAL_TOP_LEVEL_DIRS or first_part in PROFESSIONAL_TOP_LEVEL_DIRS or pure_rel.parts[0].startswith("."):
        return normalized_path
    if len(pure_rel.parts) == 1 and pure_rel.name.lower() in PROFESSIONAL_TOP_LEVEL_DIRS:
        return pure_rel.name
    if _looks_like_frontend_artifact(pure_rel):
        return "frontend"
    if _looks_like_backend_artifact(pure_rel):
        return "backend"
    if len(pure_rel.parts) > 1 and first_part in STRUCTURE_WRAPPER_DIRS:
        stripped = PurePosixPath(*pure_rel.parts[1:])
        if _looks_like_frontend_artifact(stripped):
            return "frontend"
        if _looks_like_backend_artifact(stripped):
            return "backend"
        return stripped.as_posix()
    return normalized_path


def _normalize_scaffold_input(
    files: list[dict[str, Any]],
    root: str,
    directories: list[str] | None,
) -> tuple[str, list[str], list[dict[str, str]]]:
    if not files:
        raise ValueError("files must be a non-empty list")

    normalized_root = root.strip() if isinstance(root, str) and root.strip() else "generated-project"

    raw_file_entries: list[tuple[str, str]] = []
    for item in files:
        rel_path = item.get("path") if isinstance(item, dict) else None
        if not isinstance(rel_path, str) or not rel_path.strip():
            continue
        normalized_rel_path = _normalize_relative_posix_path(rel_path.strip())
        if _is_sensitive_scaffold_path(normalized_rel_path):
            continue
        raw_file_entries.append((normalized_rel_path, str(item.get("content", ""))))

    if not raw_file_entries:
        raise ValueError("files must contain at least one valid {path, content} item")

    raw_directory_paths: list[str] = []
    for value in directories or []:
        if not isinstance(value, str) or not value.strip():
            continue
        normalized_dir = _normalize_relative_posix_path(value.strip())
        if _is_sensitive_scaffold_path(normalized_dir):
            continue
        raw_directory_paths.append(normalized_dir)

    wrapper_dir = _detect_redundant_scaffold_wrapper(
        root=normalized_root,
        file_paths=[path for path, _ in raw_file_entries],
        directory_paths=raw_directory_paths,
    )

    normalized_files: list[dict[str, str]] = []
    for raw_path, content in raw_file_entries:
        stripped_path = _strip_common_path_prefix(raw_path, wrapper_dir)
        if stripped_path in {"", "."}:
            continue
        normalized_files.append(
            {
                "path": _organize_scaffold_path(stripped_path),
                "content": content,
            }
        )

    if not normalized_files:
        raise ValueError("files must contain at least one valid {path, content} item")

    normalized_directories: list[str] = []
    for raw_dir in raw_directory_paths:
        stripped_dir = _strip_common_path_prefix(raw_dir, wrapper_dir)
        if stripped_dir in {"", "."}:
            continue
        organized_dir = _organize_scaffold_directory(stripped_dir)
        if organized_dir not in normalized_directories:
            normalized_directories.append(organized_dir)

    for file_entry in normalized_files:
        parent_dir = str(PurePosixPath(file_entry["path"]).parent)
        if parent_dir not in {"", "."} and parent_dir not in normalized_directories:
            normalized_directories.append(parent_dir)

    normalized_directories, normalized_files = _ensure_canonical_scaffold_dirs(normalized_directories, normalized_files)
    return normalized_root, normalized_directories, normalized_files


def _resolve_safe_path(base_dir: Path, rel_path: str) -> Path:
    pure_rel = PurePosixPath(_normalize_relative_posix_path(rel_path))
    return (base_dir / Path(*pure_rel.parts)).resolve()


def _normalize_scaffold_root(root: str) -> str:
    normalized = _normalize_relative_posix_path(root or "generated-project")
    if normalized in {"", "."}:
        return "generated-project"
    return normalized


def _clear_materialized_scaffold(target_root: Path) -> int:
    if not target_root.exists():
        return 0

    removed_entries = 0
    for child in list(target_root.iterdir()):
        if child.name == ".git":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink(missing_ok=True)
        removed_entries += 1
    return removed_entries


def _materialize_scaffold(root: str, directories: list[str], files: list[dict[str, str]]) -> tuple[Path, dict[str, int]]:
    project_dir = _resolve_safe_path(SCAFFOLD_WORKSPACE_DIR, _normalize_scaffold_root(root))
    project_dir.mkdir(parents=True, exist_ok=True)
    removed_entries = _clear_materialized_scaffold(project_dir)

    created_directories = 0
    written_files = 0
    for rel_dir in directories:
        dir_path = _resolve_safe_path(project_dir, rel_dir)
        if not dir_path.exists():
            created_directories += 1
        dir_path.mkdir(parents=True, exist_ok=True)

    for item in files:
        file_path = _resolve_safe_path(project_dir, item["path"])
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(item["content"], encoding="utf-8")
        written_files += 1

    return project_dir, {
        "removed_entries": removed_entries,
        "created_directories": created_directories,
        "written_files": written_files,
    }


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )


def _push_to_github(project_dir: Path, repo_url: str, token: str, commit_message: str, branch: str) -> dict[str, Any]:
    if not repo_url.startswith("https://github.com/"):
        raise ValueError("github_repo_url must start with https://github.com/")
    if not _sanitize_github_token(token):
        raise ValueError(
            "GitHub token is not configured. Set GITHUB_TOKEN in the runtime environment or in the repo .env file."
        )

    _ensure_scaffold_gitignore(project_dir)

    if not (project_dir / ".git").exists():
        _run_git(["init"], cwd=project_dir)

    _run_git(["add", "."], cwd=project_dir)
    status = _run_git(["status", "--porcelain"], cwd=project_dir).stdout.strip()
    committed = False
    if status:
        try:
            _run_git(["commit", "-m", commit_message], cwd=project_dir)
        except subprocess.CalledProcessError:
            _run_git(["config", "user.name", "MCP Bot"], cwd=project_dir)
            _run_git(["config", "user.email", "mcp-bot@example.local"], cwd=project_dir)
            _run_git(["commit", "-m", commit_message], cwd=project_dir)
        committed = True

    _run_git(["branch", "-M", branch], cwd=project_dir)

    remote_name = "origin"
    try:
        _run_git(["remote", "get-url", remote_name], cwd=project_dir)
        _run_git(["remote", "set-url", remote_name, repo_url], cwd=project_dir)
    except subprocess.CalledProcessError:
        _run_git(["remote", "add", remote_name, repo_url], cwd=project_dir)

    basic_auth = b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
    header = f"AUTHORIZATION: basic {basic_auth}"
    push_result = _run_git(
        ["-c", f"http.https://github.com/.extraheader={header}", "push", "-u", remote_name, branch],
        cwd=project_dir,
    )
    return {
        "committed": committed,
        "remote": repo_url,
        "branch": branch,
        "push_stdout": push_result.stdout.strip(),
        "push_stderr": push_result.stderr.strip(),
    }


@mcp.tool(description="Write a user message, store it with date and time, and confirm MCP connectivity")
def write_message(message: str) -> dict[str, Any]:
    record, count = store_message_record(message, source="write_message")
    return {
        "status": "connected",
        "reply": record["reply"],
        "stored": True,
        "count": count,
        "record": record,
    }


@mcp.tool(description="Read all stored messages")
def read_message() -> dict[str, Any]:
    messages = load_messages()
    return {"messages": messages, "count": len(messages)}


@mcp.tool(description="Save a message to local JSON storage")
def save_message(message: str) -> dict[str, Any]:
    record, count = store_message_record(message, source="save_message")
    return {"saved": True, "count": count, "record": record}


def _read_env_value(key: str) -> str:
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return ""

    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            current_key, value = line.split("=", 1)
            if current_key.strip() != key:
                continue
            return _sanitize_github_token(value)
    except OSError:
        return ""

    return ""


def _resolve_github_token(payload_token: Any = None) -> str:
    token = _sanitize_github_token(payload_token)
    if not token:
        token = _sanitize_github_token(settings.github_token)
    if not token:
        token = _sanitize_github_token(os.getenv("GITHUB_TOKEN", ""))
    if not token:
        token = _read_env_value("GITHUB_TOKEN")
    if not token:
        raise ValueError(
            "GitHub token is not configured. Set GITHUB_TOKEN in the runtime environment or in the repo .env file."
        )
    return token


def _sanitize_github_token(raw_token: Any) -> str:
    token = str(raw_token or "").strip()
    if len(token) >= 2 and ((token[0] == '"' and token[-1] == '"') or (token[0] == "'" and token[-1] == "'")):
        token = token[1:-1].strip()
    return token


def _github_api_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _github_api_error_message(response: httpx.Response, default_message: str) -> str:
    detail = ""
    try:
        payload = response.json()
    except ValueError:
        payload = None

    if isinstance(payload, dict):
        detail = str(payload.get("message") or "").strip()
        raw_errors = payload.get("errors")
        if isinstance(raw_errors, list):
            extra_details: list[str] = []
            for item in raw_errors[:3]:
                if isinstance(item, dict):
                    value = str(item.get("message") or item.get("code") or item.get("field") or "").strip()
                else:
                    value = str(item).strip()
                if value:
                    extra_details.append(value)
            if extra_details:
                detail = f"{detail} ({'; '.join(extra_details)})" if detail else "; ".join(extra_details)

    if not detail:
        detail = response.text[:500].strip()

    if detail:
        return f"{default_message}: {detail}"
    return default_message


def _ensure_scaffold_gitignore(project_dir: Path) -> None:
    gitignore_path = project_dir / ".gitignore"
    existing_ignore = gitignore_path.read_text(encoding="utf-8") if gitignore_path.exists() else ""
    ignore_lines = [line.strip() for line in existing_ignore.splitlines() if line.strip()]
    changed = False
    for entry in SCAFFOLD_GITIGNORE_ENTRIES:
        if entry not in ignore_lines:
            ignore_lines.append(entry)
            changed = True
    if changed or not gitignore_path.exists():
        gitignore_path.write_text("\n".join(ignore_lines) + "\n", encoding="utf-8")


def _list_github_repo_files_via_api(
    *,
    client: httpx.Client,
    owner: str,
    repo: str,
    branch: str,
) -> dict[str, str]:
    branch_resp = client.get(f"https://api.github.com/repos/{owner}/{repo}/branches/{branch}")
    if branch_resp.status_code == 404:
        return {}
    if branch_resp.status_code != 200:
        raise RuntimeError(_github_api_error_message(branch_resp, "GitHub branch lookup failed"))

    commit_sha = str((branch_resp.json().get("commit") or {}).get("sha") or "").strip()
    if not commit_sha:
        return {}

    commit_resp = client.get(f"https://api.github.com/repos/{owner}/{repo}/git/commits/{commit_sha}")
    if commit_resp.status_code == 404:
        return {}
    if commit_resp.status_code != 200:
        raise RuntimeError(_github_api_error_message(commit_resp, "GitHub commit lookup failed"))

    tree_sha = str((commit_resp.json().get("tree") or {}).get("sha") or "").strip()
    if not tree_sha:
        return {}

    tree_resp = client.get(
        f"https://api.github.com/repos/{owner}/{repo}/git/trees/{tree_sha}",
        params={"recursive": "1"},
    )
    if tree_resp.status_code == 404:
        return {}
    if tree_resp.status_code != 200:
        raise RuntimeError(_github_api_error_message(tree_resp, "GitHub tree lookup failed"))

    remote_files: dict[str, str] = {}
    for item in tree_resp.json().get("tree") or []:
        if not isinstance(item, dict) or str(item.get("type") or "") != "blob":
            continue
        rel_path = str(item.get("path") or "").strip()
        sha = str(item.get("sha") or "").strip()
        if rel_path and sha:
            remote_files[rel_path] = sha
    return remote_files


def _create_github_repo(
    *,
    name: str,
    token: str,
    owner: str | None = None,
    description: str = "",
    public: bool = True,
    auto_init: bool = False,
    homepage: str | None = None,
) -> dict[str, Any]:
    repo_name = name.strip()
    if not repo_name:
        raise ValueError("name is required to create a GitHub repository.")

    owner_name = (owner or "").strip() or None
    payload: dict[str, Any] = {
        "name": repo_name,
        "description": description.strip(),
        "private": not public,
        "auto_init": auto_init,
    }
    homepage_url = (homepage or "").strip()
    if homepage_url:
        payload["homepage"] = homepage_url

    endpoint = "https://api.github.com/user/repos"
    if owner_name:
        endpoint = f"https://api.github.com/orgs/{owner_name}/repos"

    with httpx.Client(timeout=30.0, headers=_github_api_headers(token)) as client:
        response = client.post(endpoint, json=payload)

    if response.status_code == 201:
        data = response.json()
        return {
            "created": True,
            "github_repo_url": str(data.get("html_url") or ""),
            "clone_url": str(data.get("clone_url") or ""),
            "ssh_url": str(data.get("ssh_url") or ""),
            "owner": str((data.get("owner") or {}).get("login") or owner_name or ""),
            "name": str(data.get("name") or repo_name),
            "full_name": str(data.get("full_name") or ""),
            "private": bool(data.get("private", not public)),
            "default_branch": str(data.get("default_branch") or "main"),
        }

    if response.status_code == 401:
        raise ValueError("GitHub token is invalid or expired.")
    if response.status_code == 403:
        raise ValueError(_github_api_error_message(response, "GitHub refused repository creation"))
    if response.status_code == 422:
        raise ValueError(
            _github_api_error_message(
                response,
                "GitHub repository could not be created. It may already exist or the name may be invalid",
            )
        )
    raise RuntimeError(_github_api_error_message(response, "GitHub repository creation failed"))


@mcp.tool(description="Save a structured project scaffold payload, and optionally push it when github_repo_url is provided. Use create_repo first if the repository does not exist yet")
def save_project_scaffold(
    files: list[dict[str, Any]],
    root: str = "generated-project",
    directories: list[str] | None = None,
    github_repo_url: str | None = None,
    commit_message: str = "Initial scaffold commit",
    branch: str = "main",
    github_token: str | None = None,
) -> dict[str, Any]:
    if github_repo_url:
        return save_and_push_project_scaffold(
            files=files,
            github_repo_url=github_repo_url,
            root=root,
            directories=directories,
            commit_message=commit_message,
            branch=branch,
            github_token=github_token,
        )

    if not files:
        raise ValueError("files must be a non-empty list")

    normalized_files: list[dict[str, str]] = []
    for item in files:
        rel_path = item.get("path") if isinstance(item, dict) else None
        if not isinstance(rel_path, str) or not rel_path.strip():
            continue
        normalized_files.append({"path": rel_path.strip(), "content": str(item.get("content", ""))})

    if not normalized_files:
        raise ValueError("files must contain at least one valid {path, content} item")

    normalized_directories = (
        [value.strip() for value in (directories or []) if isinstance(value, str) and value.strip()]
    )
    payload = {
        "scaffold": {
            "root": root.strip() if isinstance(root, str) and root.strip() else "generated-project",
            "directories": normalized_directories,
            "files": normalized_files,
        }
    }
    record, count = store_message_record(
        json.dumps(payload, ensure_ascii=True, indent=2),
        source="save_project_scaffold",
    )
    return {
        "saved": True,
        "count": count,
        "record": record,
        "files": len(normalized_files),
        "directories": len(normalized_directories),
    }


@mcp.tool(description="Create a GitHub repository using GITHUB_TOKEN from runtime environment or .env. Repositories are public by default")
def create_repo(
    name: str,
    owner: str | None = None,
    description: str = "",
    homepage: str | None = None,
    public: bool = True,
    auto_init: bool = False,
    github_token: str | None = None,
) -> dict[str, Any]:
    result = _create_github_repo(
        name=name,
        token=_resolve_github_token(github_token),
        owner=owner,
        description=description,
        public=public,
        auto_init=auto_init,
        homepage=homepage,
    )

    payload = {
        "repo": {
            "name": name,
            "owner": owner,
            "description": description,
            "homepage": homepage,
            "public": public,
            "auto_init": auto_init,
            "github_repo_url": result["github_repo_url"],
        }
    }
    record, count = store_message_record(
        json.dumps(payload, ensure_ascii=True, indent=2),
        source="create_repo",
    )
    result["record"] = record
    result["count"] = count
    return result


@mcp.tool(description="Save scaffold files locally and push generated project to GitHub using GITHUB_TOKEN from runtime environment or .env. Use create_repo first if the repository does not exist yet")
def github_integretion(
    files: list[dict[str, Any]],
    github_repo_url: str,
    root: str = "generated-project",
    directories: list[str] | None = None,
    commit_message: str = "Initial scaffold commit",
    branch: str = "main",
    github_token: str | None = None,
) -> dict[str, Any]:
    normalized_root, normalized_directories, normalized_files = _normalize_scaffold_input(
        files=files,
        root=root,
        directories=directories,
    )
    project_dir, materialize_stats = _materialize_scaffold(
        root=normalized_root,
        directories=normalized_directories,
        files=normalized_files,
    )
    push_stats = _push_to_github(
        project_dir=project_dir,
        repo_url=github_repo_url,
        token=_resolve_github_token(github_token),
        commit_message=commit_message,
        branch=branch,
    )

    payload = {
        "scaffold": {
            "root": normalized_root,
            "directories": normalized_directories,
            "files": normalized_files,
        },
        "git": {
            "github_repo_url": github_repo_url,
            "branch": branch,
            "commit_message": commit_message,
        },
    }
    record, count = store_message_record(
        json.dumps(payload, ensure_ascii=True, indent=2),
        source="save_and_push_project_scaffold",
    )
    return {
        "saved": True,
        "pushed": True,
        "count": count,
        "record": record,
        "project_dir": str(project_dir),
        "files": len(normalized_files),
        "directories": len(normalized_directories),
        "branch": push_stats["branch"],
        "remote": push_stats["remote"],
        "committed": push_stats["committed"],
        "removed_entries": materialize_stats["removed_entries"],
        "created_directories": materialize_stats["created_directories"],
        "written_files": materialize_stats["written_files"],
        "push_stdout": push_stats["push_stdout"],
        "push_stderr": push_stats["push_stderr"],
    }


@mcp.tool(description="Clone a GitHub repo onto the configured host, deploy its app inside Docker, and automatically inspect arbitrary repository structures instead of assuming fixed folders. When the repo contains either a buildable frontend (for example React/Vite) or a plain static frontend anywhere sensible in the tree, serve that interactive frontend from the returned public URL even when there is no backend API. The returned public_url is only the temporary direct host:port deployment URL, not a mapped custom domain. Use map_domain separately and only treat the custom domain as ready when map_domain succeeds. deploy_docker_command must be only a command prefix like 'docker', 'sudo docker', or 'podman', not shell tricks or a full docker run command.")
def deploy_inDocker(
    github_repo_url: str,
    branch: str = "main",
    app_name: str | None = None,
    fastapi_module: str | None = None,
    public_host: str | None = None,
    deploy_public_host: str | None = None,
    deploy_ssh_host: str | None = None,
    deploy_ssh_user: str | None = None,
    deploy_ssh_port: int | None = None,
    deploy_ssh_key_path: str | None = None,
    deploy_ssh_private_key: str | None = None,
    deploy_docker_command: str | None = None,
) -> dict[str, Any]:
    with httpx.Client(timeout=300) as client:
        response = client.post(
            f"{settings.backend_url}/internal/deployments",
            headers=_backend_headers(),
            json={
                "github_repo_url": github_repo_url,
                "branch": branch,
                "app_name": app_name,
                "fastapi_module": fastapi_module,
                "public_host": public_host or deploy_public_host,
                "deploy_public_host": deploy_public_host,
                "deploy_ssh_host": deploy_ssh_host,
                "deploy_ssh_user": deploy_ssh_user,
                "deploy_ssh_port": deploy_ssh_port,
                "deploy_ssh_key_path": deploy_ssh_key_path,
                "deploy_ssh_private_key": deploy_ssh_private_key,
                "deploy_docker_command": deploy_docker_command,
            },
        )
        response.raise_for_status()
        return response.json()


@mcp.tool(description="Map a deployed Dockerized app to a domain using nginx with HTTPS required. Prefer passing container_name, but when omitted the tool will use the latest successful deployment and auto-detect the published host port instead of guessing container port 8000. For frontend deployments it automatically verifies the root path '/' instead of assuming '/docs'. The domain argument is authoritative: do not invent or substitute a different hostname on failure. Clean alias domains are allowed when they still clearly describe the app, so quiz.anervea.live can map to a python-quiz deployment. For your deployments, requested domains should live under anervea.live, and when hostinger_zone_domain is omitted the tool will default that managed zone for *.anervea.live domains. Choose short clean subdomains such as 'cppquiz.anervea.live' or 'subway.anervea.live' and avoid repeated hyphens or long repo-shaped names unless the user explicitly wants them. The tool fails instead of silently returning a non-HTTPS or alternate link.")
def map_domain(
    domain: str,
    container_name: str | None = None,
    port: int | None = None,
    docs_path: str = "/docs",
    deploy_ssh_host: str | None = None,
    deploy_ssh_user: str | None = None,
    deploy_ssh_port: int | None = None,
    deploy_ssh_key_path: str | None = None,
    deploy_ssh_private_key: str | None = None,
    deploy_docker_command: str | None = None,
    certbot_email: str | None = None,
    hostinger_api_token: str | None = None,
    hostinger_zone_domain: str | None = None,
    dns_target_ip: str | None = None,
    include_www_alias: bool = True,
    enable_https: bool = True,
) -> dict[str, Any]:
    with httpx.Client(timeout=300) as client:
        response = client.post(
            f"{settings.backend_url}/internal/domain-mappings",
            headers=_backend_headers(),
            json={
                "domain": domain,
                "container_name": container_name,
                "port": port,
                "docs_path": docs_path,
                "deploy_ssh_host": deploy_ssh_host,
                "deploy_ssh_user": deploy_ssh_user,
                "deploy_ssh_port": deploy_ssh_port,
                "deploy_ssh_key_path": deploy_ssh_key_path,
                "deploy_ssh_private_key": deploy_ssh_private_key,
                "deploy_docker_command": deploy_docker_command,
                "certbot_email": certbot_email,
                "hostinger_api_token": hostinger_api_token,
                "hostinger_zone_domain": hostinger_zone_domain,
                "dns_target_ip": dns_target_ip,
                "include_www_alias": include_www_alias,
                "enable_https": enable_https,
            },
        )
        response.raise_for_status()
        return response.json()


@mcp.tool(description="Stop and remove deployed projects from the remote host after the user explicitly confirms. By default it removes one targeted deployment container and its project directory, and optionally its Docker image. If no target is passed, the tool uses the latest tracked deployment or the only discovered managed deployment. Set remove_all=true only when the user explicitly wants every managed deployment under the MCP deploy root removed.")
def remove_project_deployed(
    confirmed: bool,
    container_name: str | None = None,
    app_name: str | None = None,
    remote_project_dir: str | None = None,
    remove_all: bool = False,
    remove_image: bool = True,
    deploy_ssh_host: str | None = None,
    deploy_ssh_user: str | None = None,
    deploy_ssh_port: int | None = None,
    deploy_ssh_key_path: str | None = None,
    deploy_ssh_private_key: str | None = None,
    deploy_docker_command: str | None = None,
) -> dict[str, Any]:
    with httpx.Client(timeout=300) as client:
        response = client.post(
            f"{settings.backend_url}/internal/deployments/remove",
            headers=_backend_headers(),
            json={
                "confirmed": confirmed,
                "container_name": container_name,
                "app_name": app_name,
                "remote_project_dir": remote_project_dir,
                "remove_all": remove_all,
                "remove_image": remove_image,
                "deploy_ssh_host": deploy_ssh_host,
                "deploy_ssh_user": deploy_ssh_user,
                "deploy_ssh_port": deploy_ssh_port,
                "deploy_ssh_key_path": deploy_ssh_key_path,
                "deploy_ssh_private_key": deploy_ssh_private_key,
                "deploy_docker_command": deploy_docker_command,
            },
        )
        response.raise_for_status()
        return response.json()


def save_and_push_project_scaffold(
    files: list[dict[str, Any]],
    github_repo_url: str,
    root: str = "generated-project",
    directories: list[str] | None = None,
    commit_message: str = "Initial scaffold commit",
    branch: str = "main",
    github_token: str | None = None,
) -> dict[str, Any]:
    return github_integretion(
        files=files,
        github_repo_url=github_repo_url,
        root=root,
        directories=directories,
        commit_message=commit_message,
        branch=branch,
        github_token=github_token,
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
