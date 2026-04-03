import json
import os
import shutil
import subprocess
from base64 import b64encode
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse
from typing import Any
from uuid import uuid4

import httpx

from ..config import get_settings
from .docker_deploy_service import deploy_repo_in_docker, map_domain_to_deployment, remove_project_deployed

BASE_DIR = Path(__file__).resolve().parents[2]
MESSAGES_FILE = BASE_DIR / "messages.json"
settings = get_settings()
SCAFFOLD_WORKSPACE_DIR = BASE_DIR / ".mcp-generated"
DEFAULT_MANAGED_ZONE_DOMAIN = "anervea.live"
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

    return {
        "id": str(item.get("id") or uuid4()),
        "message": message,
        "received_at": str(item.get("received_at") or utc_now_iso()),
        "reply": str(item.get("reply") or "MCP connected successfully"),
        "status": str(item.get("status") or "connected"),
        "source": str(item.get("source") or "local-mcp-server"),
    }


def load_messages() -> list[dict[str, Any]]:
    ensure_messages_file()
    try:
        data = json.loads(MESSAGES_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []

    if not isinstance(data, list):
        return []

    normalized = [record for item in data if (record := normalize_message_record(item))]
    if normalized != data:
        save_messages(normalized)
    return normalized


def save_messages(messages: list[dict[str, Any]]) -> None:
    MESSAGES_FILE.write_text(json.dumps(messages, ensure_ascii=True, indent=2), encoding="utf-8")


def mirror_message_record(record: dict[str, Any]) -> None:
    if not settings.local_saver_url:
        return

    headers: dict[str, str] = {}
    if settings.local_saver_api_key:
        headers["x-local-saver-key"] = settings.local_saver_api_key

    try:
        with httpx.Client(timeout=3.0) as client:
            client.post(f"{settings.local_saver_url.rstrip('/')}/save", json=record, headers=headers)
    except httpx.HTTPError:
        return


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
    mirror_message_record(record)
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
        return pure_rel.as_posix()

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
        return pure_rel.as_posix()

    target_dir = _guess_professional_directory(pure_rel.name)
    if not target_dir:
        return pure_rel.as_posix()
    return PurePosixPath(target_dir, pure_rel.name).as_posix()


def _organize_scaffold_directory(rel_path: str) -> str:
    normalized_path = _normalize_relative_posix_path(rel_path)
    pure_rel = PurePosixPath(normalized_path)
    if not pure_rel.parts:
        raise ValueError(f"Unsafe scaffold path: {rel_path}")

    first_part = pure_rel.parts[0].lower()
    if first_part in CANONICAL_TOP_LEVEL_DIRS or first_part in PROFESSIONAL_TOP_LEVEL_DIRS or pure_rel.parts[0].startswith("."):
        return pure_rel.as_posix()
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
    return pure_rel.as_posix()


def _normalize_scaffold_input(arguments: dict[str, Any]) -> tuple[str, list[str], list[dict[str, str]]]:
    files_raw = arguments.get("files")
    if not isinstance(files_raw, list) or not files_raw:
        raise ValueError("files must be a non-empty list")

    root = str(arguments.get("root") or "generated-project").strip() or "generated-project"

    raw_file_entries: list[tuple[str, str]] = []
    for item in files_raw:
        if not isinstance(item, dict):
            continue
        rel_path = item.get("path")
        if not isinstance(rel_path, str) or not rel_path.strip():
            continue
        normalized_rel_path = _normalize_relative_posix_path(rel_path.strip())
        if _is_sensitive_scaffold_path(normalized_rel_path):
            continue
        raw_file_entries.append((normalized_rel_path, str(item.get("content", ""))))

    if not raw_file_entries:
        raise ValueError("files must contain at least one valid {path, content} item")

    raw_directory_paths: list[str] = []
    directories_raw = arguments.get("directories", [])
    if isinstance(directories_raw, list):
        for value in directories_raw:
            if not isinstance(value, str) or not value.strip():
                continue
            normalized_dir = _normalize_relative_posix_path(value.strip())
            if _is_sensitive_scaffold_path(normalized_dir):
                continue
            raw_directory_paths.append(normalized_dir)

    wrapper_dir = _detect_redundant_scaffold_wrapper(
        root=root,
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

    directories: list[str] = []
    for raw_dir in raw_directory_paths:
        stripped_dir = _strip_common_path_prefix(raw_dir, wrapper_dir)
        if stripped_dir in {"", "."}:
            continue
        organized_dir = _organize_scaffold_directory(stripped_dir)
        if organized_dir not in directories:
            directories.append(organized_dir)

    for file_entry in normalized_files:
        parent_dir = str(PurePosixPath(file_entry["path"]).parent)
        if parent_dir not in {"", "."} and parent_dir not in directories:
            directories.append(parent_dir)

    directories, normalized_files = _ensure_canonical_scaffold_dirs(directories, normalized_files)
    return root, directories, normalized_files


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


def _materialize_scaffold(
    root: str,
    directories: list[str],
    files: list[dict[str, str]],
    *,
    replace_existing: bool = True,
) -> tuple[Path, dict[str, int]]:
    target_root = _resolve_safe_path(SCAFFOLD_WORKSPACE_DIR, _normalize_scaffold_root(root))
    target_root.mkdir(parents=True, exist_ok=True)
    removed_entries = _clear_materialized_scaffold(target_root) if replace_existing else 0

    created_directories = 0
    written_files = 0
    for rel_dir in directories:
        dir_path = _resolve_safe_path(target_root, rel_dir)
        if not dir_path.exists():
            created_directories += 1
        dir_path.mkdir(parents=True, exist_ok=True)

    for file_entry in files:
        file_path = _resolve_safe_path(target_root, file_entry["path"])
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(file_entry["content"], encoding="utf-8")
        written_files += 1

    return target_root, {
        "removed_entries": removed_entries,
        "created_directories": created_directories,
        "written_files": written_files,
    }


def _run_git(args: list[str], cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("git is not available in the execution environment") from exc


def _normalize_github_repo_url(repo_url: str) -> str:
    normalized = repo_url.strip()
    if not normalized:
        return normalized

    if normalized.startswith("https://github.com/"):
        return normalized

    shorthand = normalized.strip("/")
    parts = [part for part in shorthand.split("/") if part]
    if len(parts) == 2:
        return f"https://github.com/{parts[0]}/{parts[1]}"

    return normalized


def _parse_github_repo(repo_url: str) -> tuple[str, str]:
    normalized_url = _normalize_github_repo_url(repo_url)
    parsed = urlparse(normalized_url)
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        raise ValueError("github_repo_url must be a valid GitHub repo URL like https://github.com/<owner>/<repo> or <owner>/<repo>")

    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) != 2:
        raise ValueError("github_repo_url must include owner and repository name")

    owner = parts[0]
    repo = parts[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo:
        raise ValueError("github_repo_url must include owner and repository name")
    return owner, repo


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


def _push_to_github_via_api(
    *,
    project_dir: Path,
    repo_url: str,
    token: str,
    commit_message: str,
    branch: str,
    delete_stale: bool = True,
) -> dict[str, Any]:
    owner, repo = _parse_github_repo(repo_url)
    api_base = f"https://api.github.com/repos/{owner}/{repo}/contents"
    _ensure_scaffold_gitignore(project_dir)

    local_files: dict[str, Path] = {}
    for path in sorted(project_dir.rglob("*")):
        if not path.is_file():
            continue
        if ".git" in path.parts:
            continue

        relative_path = path.relative_to(project_dir).as_posix()
        if _is_sensitive_scaffold_path(relative_path):
            continue
        local_files[relative_path] = path

    uploaded_files = 0
    deleted_files = 0
    with httpx.Client(timeout=30.0, headers=_github_api_headers(token)) as client:
        repo_response = client.get(f"https://api.github.com/repos/{owner}/{repo}")
        if repo_response.status_code == 404:
            raise ValueError(
                "GitHub repository was not found or this token cannot access it. Create it first with create_repo "
                "or provide an existing github_repo_url."
            )
        if repo_response.status_code not in {200}:
            raise RuntimeError(_github_api_error_message(repo_response, "GitHub repository lookup failed"))

        remote_files = _list_github_repo_files_via_api(client=client, owner=owner, repo=repo, branch=branch)

        for relative_path, path in local_files.items():
            endpoint = f"{api_base}/{relative_path}"
            existing_sha = remote_files.get(relative_path)

            encoded_content = b64encode(path.read_bytes()).decode("ascii")
            payload: dict[str, Any] = {
                "message": commit_message,
                "content": encoded_content,
                "branch": branch,
            }
            if existing_sha:
                payload["sha"] = existing_sha

            put_resp = client.put(endpoint, json=payload)
            if put_resp.status_code not in {200, 201}:
                raise RuntimeError(
                    _github_api_error_message(
                        put_resp,
                        f"GitHub API upload failed for {relative_path}",
                    )
                )
            uploaded_files += 1

        if delete_stale:
            stale_files = sorted(set(remote_files) - set(local_files))
            for relative_path in stale_files:
                endpoint = f"{api_base}/{relative_path}"
                delete_resp = client.request(
                    "DELETE",
                    endpoint,
                    json={
                        "message": commit_message,
                        "sha": remote_files[relative_path],
                        "branch": branch,
                    },
                )
                if delete_resp.status_code == 404:
                    continue
                if delete_resp.status_code not in {200}:
                    raise RuntimeError(
                        _github_api_error_message(
                            delete_resp,
                            f"GitHub API delete failed for {relative_path}",
                        )
                    )
                deleted_files += 1

    return {
        "committed": uploaded_files > 0 or deleted_files > 0,
        "remote": repo_url,
        "branch": branch,
        "push_stdout": (
            f"Uploaded {uploaded_files} file(s) and deleted {deleted_files} stale file(s) via GitHub API"
            if delete_stale
            else f"Uploaded {uploaded_files} file(s) via GitHub API (stale remote files preserved)"
        ),
        "push_stderr": "",
    }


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


def _best_effort_github_token(payload_token: Any = None) -> str:
    try:
        return _resolve_github_token(payload_token)
    except ValueError:
        return ""


def _sanitize_github_token(raw_token: Any) -> str:
    token = str(raw_token or "").strip()
    if len(token) >= 2 and ((token[0] == '"' and token[-1] == '"') or (token[0] == "'" and token[-1] == "'")):
        token = token[1:-1].strip()
    return token


def _push_to_github(
    project_dir: Path,
    repo_url: str,
    token: str,
    commit_message: str,
    branch: str,
    *,
    delete_stale: bool = True,
) -> dict[str, Any]:
    normalized_repo_url = _normalize_github_repo_url(repo_url)
    if not normalized_repo_url.startswith("https://github.com/"):
        raise ValueError("github_repo_url must be a valid GitHub repo URL like https://github.com/<owner>/<repo> or <owner>/<repo>")

    if not _sanitize_github_token(token):
        raise ValueError(
            "GitHub token is not configured. Set GITHUB_TOKEN in the runtime environment or in the repo .env file."
        )

    _ensure_scaffold_gitignore(project_dir)

    try:
        git_dir = project_dir / ".git"
        if not git_dir.exists():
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
            _run_git(["remote", "set-url", remote_name, normalized_repo_url], cwd=project_dir)
        except subprocess.CalledProcessError:
            _run_git(["remote", "add", remote_name, normalized_repo_url], cwd=project_dir)

        basic_auth = b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
        header = f"AUTHORIZATION: basic {basic_auth}"

        push_result = _run_git(
            ["-c", f"http.https://github.com/.extraheader={header}", "push", "-u", remote_name, branch],
            cwd=project_dir,
        )

        return {
            "committed": committed,
            "remote": normalized_repo_url,
            "branch": branch,
            "push_stdout": push_result.stdout.strip(),
            "push_stderr": push_result.stderr.strip(),
        }
    except (RuntimeError, subprocess.CalledProcessError):
        return _push_to_github_via_api(
            project_dir=project_dir,
            repo_url=normalized_repo_url,
            token=token,
            commit_message=commit_message,
            branch=branch,
            delete_stale=delete_stale,
        )


def run_local_mcp_tool(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any] | str:
    if tool_name == "hello_world":
        return "Hello World, MCP connected successfully"

    if tool_name in {"write_message", "save_message"}:
        message = arguments.get("message")
        if not isinstance(message, str) or not message.strip():
            raise ValueError("message must be a non-empty string")

        record, count = store_message_record(message, source=tool_name)
        if tool_name == "write_message":
            return {
                "status": "connected",
                "reply": record["reply"],
                "stored": True,
                "count": count,
                "record": record,
            }
        return {"saved": True, "count": count, "record": record}

    if tool_name in {"read_message", "get_messages"}:
        messages = load_messages()
        return {"messages": messages, "count": len(messages)}

    if tool_name == "save_project_scaffold":
        repo_url = str(arguments.get("github_repo_url") or "").strip()
        token = _sanitize_github_token(arguments.get("github_token"))
        if repo_url and (
            token
            or _sanitize_github_token(settings.github_token)
            or _sanitize_github_token(os.getenv("GITHUB_TOKEN", ""))
            or _read_env_value("GITHUB_TOKEN")
        ):
            return run_local_mcp_tool("github_integretion", arguments)

        root, directories, normalized_files = _normalize_scaffold_input(arguments)
        scaffold = {
            "scaffold": {
                "root": root,
                "directories": directories,
                "files": normalized_files,
            }
        }
        record, count = store_message_record(
            json.dumps(scaffold, ensure_ascii=True, indent=2),
            source="local-mcp:save_project_scaffold",
        )
        return {
            "saved": True,
            "count": count,
            "record_id": record["id"],
            "root": root,
            "files": len(normalized_files),
            "directories": len(directories),
        }

    if tool_name == "create_repo":
        repo_name = str(arguments.get("name") or "").strip()
        owner = str(arguments.get("owner") or "").strip() or None
        description = str(arguments.get("description") or "")
        homepage = str(arguments.get("homepage") or "").strip() or None
        public = bool(arguments.get("public", True))
        auto_init = bool(arguments.get("auto_init", False))
        token = _resolve_github_token(arguments.get("github_token"))
        result = _create_github_repo(
            name=repo_name,
            token=token,
            owner=owner,
            description=description,
            public=public,
            auto_init=auto_init,
            homepage=homepage,
        )

        safe_payload = {
            "repo": {
                "name": repo_name,
                "owner": owner,
                "description": description,
                "homepage": homepage,
                "public": public,
                "auto_init": auto_init,
                "github_repo_url": result["github_repo_url"],
            }
        }
        record, count = store_message_record(
            json.dumps(safe_payload, ensure_ascii=True, indent=2),
            source="local-mcp:create_repo",
        )
        result["record_id"] = record["id"]
        result["count"] = count
        return result

    if tool_name in {"github_integretion", "save_and_push_project_scaffold"}:
        root, directories, normalized_files = _normalize_scaffold_input(arguments)
        repo_url = str(arguments.get("github_repo_url") or "").strip()
        token = _resolve_github_token(arguments.get("github_token"))
        branch = str(arguments.get("branch") or "main").strip() or "main"
        replace_existing = bool(arguments.get("replace_existing", True))
        commit_message = str(arguments.get("commit_message") or "Initial scaffold commit").strip()
        if not commit_message:
            commit_message = "Initial scaffold commit"

        project_dir, materialize_stats = _materialize_scaffold(
            root=root,
            directories=directories,
            files=normalized_files,
            replace_existing=replace_existing,
        )
        push_stats = _push_to_github(
            project_dir=project_dir,
            repo_url=repo_url,
            token=token,
            commit_message=commit_message,
            branch=branch,
            delete_stale=replace_existing,
        )

        safe_payload = {
            "scaffold": {
                "root": root,
                "directories": directories,
                "files": normalized_files,
            },
            "git": {
                "github_repo_url": repo_url,
                "branch": branch,
                "commit_message": commit_message,
            },
        }
        record, count = store_message_record(
            json.dumps(safe_payload, ensure_ascii=True, indent=2),
            source="local-mcp:save_and_push_project_scaffold",
        )

        return {
            "saved": True,
            "pushed": True,
            "count": count,
            "record_id": record["id"],
            "root": root,
            "project_dir": str(project_dir),
            "files": len(normalized_files),
            "directories": len(directories),
            "branch": push_stats["branch"],
            "remote": push_stats["remote"],
            "committed": push_stats["committed"],
            "replace_existing": replace_existing,
            "removed_entries": materialize_stats["removed_entries"],
            "created_directories": materialize_stats["created_directories"],
            "written_files": materialize_stats["written_files"],
            "push_stdout": push_stats["push_stdout"],
            "push_stderr": push_stats["push_stderr"],
        }

    if tool_name == "deploy_inDocker":
        repo_url = str(arguments.get("github_repo_url") or "").strip()
        branch = str(arguments.get("branch") or "main").strip() or "main"
        app_name = str(arguments.get("app_name") or "").strip() or None
        fastapi_module = str(arguments.get("fastapi_module") or "").strip() or None
        public_host = (
            str(arguments.get("public_host") or arguments.get("deploy_public_host") or "").strip() or None
        )
        deploy_ssh_host = str(arguments.get("deploy_ssh_host") or "").strip() or None
        deploy_ssh_user = str(arguments.get("deploy_ssh_user") or "").strip() or None
        deploy_ssh_port_raw = arguments.get("deploy_ssh_port")
        deploy_ssh_port = int(deploy_ssh_port_raw) if deploy_ssh_port_raw not in (None, "") else None
        deploy_ssh_key_path = str(arguments.get("deploy_ssh_key_path") or "").strip() or None
        deploy_ssh_private_key = str(arguments.get("deploy_ssh_private_key") or "") or None
        deploy_docker_command = str(arguments.get("deploy_docker_command") or "").strip() or None
        result = deploy_repo_in_docker(
            github_repo_url=repo_url,
            branch=branch,
            app_name=app_name,
            fastapi_module=fastapi_module,
            public_host=public_host,
            deploy_ssh_host=deploy_ssh_host,
            deploy_ssh_user=deploy_ssh_user,
            deploy_ssh_port=deploy_ssh_port,
            deploy_ssh_key_path=deploy_ssh_key_path,
            deploy_ssh_private_key=deploy_ssh_private_key,
            deploy_docker_command=deploy_docker_command,
            github_token=_best_effort_github_token(arguments.get("github_token")),
        )

        safe_payload = {
            "deploy": {
                "github_repo_url": repo_url,
                "branch": branch,
                "app_name": app_name,
                "fastapi_module": fastapi_module,
                "public_host": public_host,
                "deploy_public_host": public_host,
                "deploy_ssh_host": deploy_ssh_host,
                "deploy_ssh_user": deploy_ssh_user,
                "deploy_ssh_port": deploy_ssh_port,
                "deploy_ssh_key_path": deploy_ssh_key_path,
                "deploy_docker_command": deploy_docker_command,
            }
        }
        record, count = store_message_record(
            json.dumps(safe_payload, ensure_ascii=True, indent=2),
            source="local-mcp:deploy_inDocker",
        )
        result["record_id"] = record["id"]
        result["count"] = count
        return result

    if tool_name == "map_domain":
        domain = str(arguments.get("domain") or "").strip()
        container_name = str(arguments.get("container_name") or "").strip() or None
        port_raw = arguments.get("port")
        port = int(port_raw) if port_raw not in (None, "") else None
        docs_path = str(arguments.get("docs_path") or "/docs").strip() or "/docs"
        deploy_ssh_host = str(arguments.get("deploy_ssh_host") or "").strip() or None
        deploy_ssh_user = str(arguments.get("deploy_ssh_user") or "").strip() or None
        deploy_ssh_port_raw = arguments.get("deploy_ssh_port")
        deploy_ssh_port = int(deploy_ssh_port_raw) if deploy_ssh_port_raw not in (None, "") else None
        deploy_ssh_key_path = str(arguments.get("deploy_ssh_key_path") or "").strip() or None
        deploy_ssh_private_key = str(arguments.get("deploy_ssh_private_key") or "") or None
        deploy_docker_command = str(arguments.get("deploy_docker_command") or "").strip() or None
        certbot_email = str(arguments.get("certbot_email") or "").strip() or None
        hostinger_api_token = str(arguments.get("hostinger_api_token") or "")
        # Auto-derive the managed zone when the domain is under anervea.live.
        raw_zone = str(arguments.get("hostinger_zone_domain") or "").strip()
        if not raw_zone and domain:
            normalized_domain = domain.strip().lower()
            if (
                normalized_domain == DEFAULT_MANAGED_ZONE_DOMAIN
                or normalized_domain.endswith(f".{DEFAULT_MANAGED_ZONE_DOMAIN}")
            ):
                raw_zone = DEFAULT_MANAGED_ZONE_DOMAIN
            else:
                parts = normalized_domain.split(".")
                raw_zone = ".".join(parts[-2:]) if len(parts) >= 3 else normalized_domain
        hostinger_zone_domain = raw_zone or None
        dns_target_ip = str(arguments.get("dns_target_ip") or "").strip() or None
        # Auto-infer dns_target_ip from deploy_ssh_host if not explicitly provided
        if not dns_target_ip and deploy_ssh_host:
            dns_target_ip = deploy_ssh_host.strip()
        include_www_alias = bool(arguments.get("include_www_alias", True))
        enable_https = bool(arguments.get("enable_https", True))

        result = map_domain_to_deployment(
            domain=domain,
            container_name=container_name,
            port=port,
            docs_path=docs_path,
            deploy_ssh_host=deploy_ssh_host,
            deploy_ssh_user=deploy_ssh_user,
            deploy_ssh_port=deploy_ssh_port,
            deploy_ssh_key_path=deploy_ssh_key_path,
            deploy_ssh_private_key=deploy_ssh_private_key,
            deploy_docker_command=deploy_docker_command,
            certbot_email=certbot_email,
            hostinger_api_token=hostinger_api_token,
            hostinger_zone_domain=hostinger_zone_domain,
            dns_target_ip=dns_target_ip,
            include_www_alias=include_www_alias,
            enable_https=enable_https,
        )

        safe_payload = {
            "domain": {
                "domain": domain,
                "container_name": container_name,
                "port": port,
                "docs_path": docs_path,
                "deploy_ssh_host": deploy_ssh_host,
                "deploy_ssh_user": deploy_ssh_user,
                "deploy_ssh_port": deploy_ssh_port,
                "deploy_ssh_key_path": deploy_ssh_key_path,
                "deploy_docker_command": deploy_docker_command,
                "certbot_email": certbot_email,
                "hostinger_zone_domain": hostinger_zone_domain,
                "dns_target_ip": dns_target_ip,
                "include_www_alias": include_www_alias,
                "enable_https": enable_https,
            }
        }
        record, count = store_message_record(
            json.dumps(safe_payload, ensure_ascii=True, indent=2),
            source="local-mcp:map_domain",
        )
        result["record_id"] = record["id"]
        result["count"] = count
        return result

    if tool_name == "remove_project_deployed":
        confirmed = bool(arguments.get("confirmed", False))
        container_name = str(arguments.get("container_name") or "").strip() or None
        app_name = str(arguments.get("app_name") or "").strip() or None
        remote_project_dir = str(arguments.get("remote_project_dir") or "").strip() or None
        remove_all = bool(arguments.get("remove_all", False))
        remove_image = bool(arguments.get("remove_image", True))
        deploy_ssh_host = str(arguments.get("deploy_ssh_host") or "").strip() or None
        deploy_ssh_user = str(arguments.get("deploy_ssh_user") or "").strip() or None
        deploy_ssh_port_raw = arguments.get("deploy_ssh_port")
        deploy_ssh_port = int(deploy_ssh_port_raw) if deploy_ssh_port_raw not in (None, "") else None
        deploy_ssh_key_path = str(arguments.get("deploy_ssh_key_path") or "").strip() or None
        deploy_ssh_private_key = str(arguments.get("deploy_ssh_private_key") or "") or None
        deploy_docker_command = str(arguments.get("deploy_docker_command") or "").strip() or None

        result = remove_project_deployed(
            confirmed=confirmed,
            container_name=container_name,
            app_name=app_name,
            remote_project_dir=remote_project_dir,
            remove_all=remove_all,
            remove_image=remove_image,
            deploy_ssh_host=deploy_ssh_host,
            deploy_ssh_user=deploy_ssh_user,
            deploy_ssh_port=deploy_ssh_port,
            deploy_ssh_key_path=deploy_ssh_key_path,
            deploy_ssh_private_key=deploy_ssh_private_key,
            deploy_docker_command=deploy_docker_command,
        )

        safe_payload = {
            "remove_project_deployed": {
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
                "deploy_docker_command": deploy_docker_command,
            }
        }
        record, count = store_message_record(
            json.dumps(safe_payload, ensure_ascii=True, indent=2),
            source="local-mcp:remove_project_deployed",
        )
        result["record_id"] = record["id"]
        result["count"] = count
        return result

    if tool_name == "quality_analyst":
        from .quality_analyst_service import run_quality_analysis
        return run_quality_analysis(arguments)

    if tool_name == "qa_power_scan":
        from .quality_analyst_service import run_qa_power_scan
        return run_qa_power_scan(arguments)

    if tool_name == "feedback_mechanism":
        from .quality_analyst_service import get_feedback_report
        return get_feedback_report(arguments)

    raise ValueError(f"Unknown tool: {tool_name}")
