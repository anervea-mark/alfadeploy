import json
from typing import Any, Awaitable, Callable

import httpx
from sqlalchemy import or_
from sqlalchemy.orm import Session

from ..models import Note, User
from .local_mcp_service import run_local_mcp_tool, store_message_record
from .quality_analyst_service import run_quality_analysis, get_feedback_report, run_qa_power_scan

TOOLS = [
    {
        "name": "health_check",
        "description": "Check whether core services are reachable",
        "input_schema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "get_user",
        "description": "Fetch user profile by user ID",
        "input_schema": {
            "type": "object",
            "properties": {"user_id": {"type": "integer", "minimum": 1}},
            "required": ["user_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "save_note",
        "description": "Save a note for a user",
        "input_schema": {
            "type": "object",
            "properties": {
                "user_id": {"type": "integer", "minimum": 1},
                "title": {"type": "string", "minLength": 1},
                "content": {"type": "string", "minLength": 1},
            },
            "required": ["user_id", "title", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_notes",
        "description": "Search a user's notes by query text",
        "input_schema": {
            "type": "object",
            "properties": {
                "user_id": {"type": "integer", "minimum": 1},
                "query": {"type": "string", "minLength": 1},
            },
            "required": ["user_id", "query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "call_external_api",
        "description": "Call an external HTTP endpoint. Use this to verify deployed temporary URLs and mapped domains before claiming they work. Inspect status_code, headers/content-type, and body together. A root-path JSON 404 like '{\"detail\":\"Not Found\"}' means the app is reachable but '/' is not serving the UI; do not claim that alone proves the frontend build is missing unless the response explicitly says the frontend build artifact is missing.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "format": "uri"},
                "method": {"type": "string", "enum": ["GET", "POST"]},
                "params": {"type": "object"},
                "json": {"type": "object"},
            },
            "required": ["url"],
            "additionalProperties": False,
        },
    },
    {
        "name": "send_email",
        "description": "Send an email message (stub transport)",
        "input_schema": {
            "type": "object",
            "properties": {
                "to": {"type": "string"},
                "subject": {"type": "string", "minLength": 1},
                "body": {"type": "string", "minLength": 1},
            },
            "required": ["to", "subject", "body"],
            "additionalProperties": False,
        },
    },
    {
        "name": "save_project_scaffold",
        "description": "Save scaffold payload locally, or push it to GitHub as well when github_repo_url is provided. Enforce a canonical structure so deployment is deterministic: frontend/* for web assets, backend/* for FastAPI app code, and optional top-level services/*, tools/*, utils/* for shared modules. For full-stack projects, do not collapse frontend and backend into a single monolithic file. Prefer source files over built bundles. Do not split or chunk large built JS/CSS output; commit source and let deploy build it. Use create_repo first if the repository does not exist yet.",
        "input_schema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "minLength": 1},
                "directories": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "files": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "minLength": 1},
                            "content": {"type": "string"},
                        },
                        "required": ["path", "content"],
                        "additionalProperties": False,
                    },
                },
                "github_repo_url": {"type": "string", "format": "uri"},
                "commit_message": {"type": "string", "minLength": 1},
                "branch": {"type": "string", "minLength": 1},
                "github_token": {"type": "string", "minLength": 1},
            },
            "required": ["files"],
            "additionalProperties": False,
        },
    },
    {
        "name": "create_repo",
        "description": "Create a GitHub repository using GITHUB_TOKEN from runtime environment or .env. Repositories are public by default.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "minLength": 1},
                "owner": {"type": "string", "minLength": 1},
                "description": {"type": "string"},
                "homepage": {"type": "string", "format": "uri"},
                "public": {"type": "boolean"},
                "auto_init": {"type": "boolean"},
                "github_token": {"type": "string", "minLength": 1},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "github_integretion",
        "description": "Create scaffold files locally, commit them, and push to GitHub using GITHUB_TOKEN from runtime environment or .env (or an optional github_token argument). Always keep canonical paths: backend/main.py for FastAPI entrypoint, frontend/package.json + frontend/src/* for frontend source, and optional top-level services/*, tools/*, utils/*. If every incoming file path is wrapped in the same top-level project folder, that redundant wrapper is stripped before push so the repo root stays canonical. For full-stack projects, never replace this structure with a single all-in-one file. Never push truncated/chunked bundles; push complete source files only. Use create_repo first if the repository does not exist yet.",
        "input_schema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "minLength": 1},
                "directories": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "files": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "minLength": 1},
                            "content": {"type": "string"},
                        },
                        "required": ["path", "content"],
                        "additionalProperties": False,
                    },
                },
                "github_repo_url": {"type": "string", "format": "uri"},
                "commit_message": {"type": "string", "minLength": 1},
                "branch": {"type": "string", "minLength": 1},
                "github_token": {"type": "string", "minLength": 1},
            },
            "required": ["files", "github_repo_url"],
            "additionalProperties": False,
        },
    },
    {
        #
        "name": "deploy_inDocker",
        "description": "Clone a GitHub repository onto the configured host over SSH and deploy it in Docker using a deterministic layout contract. Expected structure: backend/main.py as FastAPI entrypoint, backend/requirements.txt or requirements.txt for Python dependencies, and frontend/package.json (build mode) or frontend/index.html (static mode). Prefer leaving fastapi_module empty so auto-detection can pick the correct module from repository files. Auto-detection is dynamic: it scans repository Python files for FastAPI app variables (not only `app`) and also reads runtime hints (for example uvicorn module:attr in docker-compose/Procfile/.env) to select and rank a deployable module; it does not only scan backend/main.py. If an older generated repository has one redundant top-level wrapper directory, the deployer unwraps it and builds from the inner app root automatically. Only pass fastapi_module when you are sure it matches the actual import path in the repo. Do not ask users to move files to root as a first step; this tool always writes an auto-generated deployment Dockerfile under .mcp-deploy/Dockerfile, runs docker build on the remote host, and installs Python dependencies from the detected requirements file when present. Deployment execution mode is single-container for the app process; it does not automatically orchestrate repository docker-compose services (db/redis sidecars) during run. The repository's own Dockerfile is not the execution Dockerfile for this tool, so do not rely on it as the primary fix path. Do not recommend switching to docker-compose, adding backend/entrypoint.py, overwriting backend/main.py with monolithic code, or committing prebuilt dist/build/static frontend artifacts as default workarounds when canonical backend/main.py + frontend source layout should work. Do not describe this tool as running raw Python/uvicorn on the host or skipping Dockerfile/dependency installation unless the actual tool output explicitly proves that. The returned public_url is only the temporary direct host:port deployment URL, not a mapped custom domain. Use map_domain separately and only treat the custom domain as ready when map_domain succeeds. Connection settings come from backend runtime env or can be passed in the tool input. deploy_docker_command must be only a command prefix like 'docker', 'sudo docker', or 'podman', not shell tricks or a full docker run command.",
        "input_schema": {
            "type": "object",
            "properties": {
                "github_repo_url": {"type": "string", "minLength": 1},
                "branch": {"type": "string", "minLength": 1},
                "app_name": {"type": "string", "minLength": 1},
                "fastapi_module": {"type": "string", "minLength": 1},
                "public_host": {"type": "string", "minLength": 1},
                "deploy_public_host": {"type": "string", "minLength": 1},
                "deploy_ssh_host": {"type": "string", "minLength": 1},
                "deploy_ssh_user": {"type": "string", "minLength": 1},
                "deploy_ssh_port": {"type": "integer", "minimum": 1},
                "deploy_ssh_key_path": {"type": "string", "minLength": 1},
                "deploy_ssh_private_key": {"type": "string", "minLength": 1},
                "deploy_docker_command": {"type": "string", "minLength": 1},
            },
            "required": ["github_repo_url"],
            "additionalProperties": False,
        },
    },
    {
        "name": "map_domain",
        "description": "Map a deployed Dockerized app to a domain using nginx with HTTPS required. Prefer passing container_name, but when omitted the tool will use the latest successful deployment and auto-detect the published host port instead of guessing container port 8000. For frontend deployments it automatically verifies the root path '/' instead of assuming '/docs'. The domain argument is authoritative: do not invent or substitute a different hostname on failure. Clean alias domains are allowed when they still clearly describe the app, so quiz.anervea.live can map to a python-quiz deployment. For your deployments, requested domains should live under anervea.live, and when hostinger_zone_domain is omitted the tool will default that managed zone for *.anervea.live domains. Choose short clean subdomains such as 'cppquiz.anervea.live' or 'subway.anervea.live' and avoid repeated hyphens or long repo-shaped names unless the user explicitly wants them. The tool fails instead of silently returning a non-HTTPS or alternate link.",
        "input_schema": {
            "type": "object",
            "properties": {
                "domain": {"type": "string", "minLength": 1},
                "container_name": {"type": "string", "minLength": 1},
                "port": {"type": "integer", "minimum": 1},
                "docs_path": {"type": "string", "minLength": 1},
                "deploy_ssh_host": {"type": "string", "minLength": 1},
                "deploy_ssh_user": {"type": "string", "minLength": 1},
                "deploy_ssh_port": {"type": "integer", "minimum": 1},
                "deploy_ssh_key_path": {"type": "string", "minLength": 1},
                "deploy_ssh_private_key": {"type": "string", "minLength": 1},
                "deploy_docker_command": {"type": "string", "minLength": 1},
                "certbot_email": {"type": "string", "minLength": 1},
                "hostinger_api_token": {"type": "string", "minLength": 1},
                "hostinger_zone_domain": {"type": "string", "minLength": 1},
                "dns_target_ip": {"type": "string", "minLength": 1},
                "include_www_alias": {"type": "boolean"},
                "enable_https": {"type": "boolean"}
            },
            "required": ["domain"],
            "additionalProperties": False,
        },
    },
    {
        "name": "remove_project_deployed",
        "description": "Stop and remove deployed projects from the remote host after the user explicitly confirms. By default it removes one targeted deployment container and its project directory, and optionally its Docker image. If no target is passed, the tool uses the latest tracked deployment or the only discovered managed deployment. Set remove_all=true only when the user explicitly wants every managed deployment under the MCP deploy root removed.",
        "input_schema": {
            "type": "object",
            "properties": {
                "confirmed": {"type": "boolean"},
                "container_name": {"type": "string", "minLength": 1},
                "app_name": {"type": "string", "minLength": 1},
                "remote_project_dir": {"type": "string", "minLength": 1},
                "remove_all": {"type": "boolean"},
                "remove_image": {"type": "boolean"},
                "deploy_ssh_host": {"type": "string", "minLength": 1},
                "deploy_ssh_user": {"type": "string", "minLength": 1},
                "deploy_ssh_port": {"type": "integer", "minimum": 1},
                "deploy_ssh_key_path": {"type": "string", "minLength": 1},
                "deploy_ssh_private_key": {"type": "string", "minLength": 1},
                "deploy_docker_command": {"type": "string", "minLength": 1},
            },
            "required": ["confirmed"],
            "additionalProperties": False,
        },
    },
    {
        "name": "quality_analyst",
        "description": (
            "Run automated QA testing by launching a real browser (Playwright), visiting the target website, "
            "executing each test case's steps, capturing screenshots, and evaluating PASS/FAIL using Claude Vision. "
            "When any tests FAIL and github_repo_url is provided, automatically calls github_integretion to rewrite "
            "and push fixed code with a QA_REPORT.md detailing what failed. "
            "Returns a structured quality report + formatted markdown chat_report. "
            "If Playwright/browser runtime is unavailable, the result must be treated as verification incomplete, not as frontend success."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Base URL of the website to test",
                },
                "test_cases": {
                    "type": "array",
                    "minItems": 1,
                    "description": "List of test case objects to execute",
                    "items": {
                        "type": "object",
                        "properties": {
                            "test_case_id": {"type": "string", "minLength": 1},
                            "module": {"type": "string"},
                            "test_scenario": {"type": "string", "minLength": 1},
                            "prerequisite": {"type": "string"},
                            "test_steps": {"type": "string", "minLength": 1},
                            "expected_result": {"type": "string", "minLength": 1},
                        },
                        "required": ["test_case_id", "test_scenario", "test_steps", "expected_result"],
                        "additionalProperties": True,
                    },
                },
                "headless": {
                    "type": "boolean",
                    "description": "Run browser in headless mode (default true)",
                },
                "github_repo_url": {
                    "type": "string",
                    "description": "If provided, push code rewrite to this repo when tests fail",
                },
                "files": {
                    "type": "array",
                    "description": "Code files to push as rewrite on failure ({path, content} format)",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "minLength": 1},
                            "content": {"type": "string"},
                        },
                        "required": ["path", "content"],
                        "additionalProperties": False,
                    },
                },
                "root": {"type": "string", "minLength": 1},
                "directories": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "branch": {"type": "string", "minLength": 1},
                "commit_message": {"type": "string", "minLength": 1},
                "github_token": {"type": "string", "minLength": 1},
            },
            "required": ["url", "test_cases"],
            "additionalProperties": False,
        },
    },
    {
        "name": "qa_power_scan",
        "description": (
            "Run a broad, non-destructive QA scan with auto crawl, response/performance timing, "
            "security-header checks, accessibility heuristics, and optional API probe checks. "
            "Use this as fast bug discovery before detailed browser journey testing. "
            "It does not prove a JavaScript frontend rendered correctly, so do not use it alone to claim the live UI works."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Base website URL to scan",
                },
                "max_pages": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 40,
                    "description": "Maximum number of pages to crawl internally",
                },
                "crawl_paths": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "description": "Optional starting paths like ['/', '/login', '/dashboard']",
                },
                "api_checks": {
                    "type": "array",
                    "description": "Optional API checks ({name, path, method, expected_status, json})",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "path": {"type": "string", "minLength": 1},
                            "method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
                            "expected_status": {"type": "integer"},
                            "json": {"type": "object"},
                        },
                        "required": ["path"],
                        "additionalProperties": True,
                    },
                },
            },
            "required": ["url"],
            "additionalProperties": False,
        },
    },
    {
        "name": "feedback_mechanism",
        "description": (
            "Retrieve a stored quality analysis report and return it as a formatted markdown chat message. "
            "Pass report_id to get a specific report, or omit it to get the latest report. "
            "Returns: chat_report (full markdown quality report — ALWAYS display this to the user), "
            "excel_path (absolute path to the generated Microsoft Excel file with execution data), "
            "overall_status (PASSED/FAILED/ERROR), found (bool), report_id. "
            "The Excel sheet contains: Test Case ID, Module, Scenario, Steps, "
            "Expected, Actual, Status, Evaluator Remarks, and Telemetry/Fix info."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "report_id": {
                    "type": "string",
                    "description": "UUID of a specific quality report. Omit to get the latest.",
                },
                "format": {
                    "type": "string",
                    "enum": ["markdown", "json"],
                    "description": "Output format. Default is markdown.",
                },
            },
            "additionalProperties": False,
        },
    },
]


async def health_check(_: dict[str, Any], __: Session | None = None) -> dict[str, Any]:
    return {"status": "ok", "backend_status": {"status": "ok", "service": "backend"}}


async def get_user(payload: dict[str, Any], db: Session | None = None) -> dict[str, Any]:
    if db is None:
        raise ValueError("db session is required")

    user = db.query(User).filter(User.id == int(payload["user_id"])).first()
    if not user:
        raise ValueError("User not found")

    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "is_active": user.is_active,
    }


async def save_note(payload: dict[str, Any], db: Session | None = None) -> dict[str, Any]:
    if db is None:
        raise ValueError("db session is required")

    note = Note(
        user_id=int(payload["user_id"]),
        title=str(payload["title"]),
        content=str(payload["content"]),
    )
    db.add(note)
    db.commit()
    db.refresh(note)
    return {"id": note.id, "title": note.title, "content": note.content}


async def search_notes(payload: dict[str, Any], db: Session | None = None) -> dict[str, Any]:
    if db is None:
        raise ValueError("db session is required")

    user_id = int(payload["user_id"])
    query = str(payload["query"])
    notes = (
        db.query(Note)
        .filter(
            Note.user_id == user_id,
            or_(Note.title.ilike(f"%{query}%"), Note.content.ilike(f"%{query}%")),
        )
        .all()
    )
    return {
        "results": [{"id": note.id, "title": note.title, "content": note.content} for note in notes],
        "count": len(notes),
    }


async def call_external_api(payload: dict[str, Any], __: Session | None = None) -> dict[str, Any]:
    method = str(payload.get("method", "GET")).upper()
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        resp = await client.request(
            method=method,
            url=str(payload["url"]),
            params=payload.get("params") or None,
            json=payload.get("json") or None,
        )
    return {
        "status_code": resp.status_code,
        "body": resp.text[:4000],
        "headers": dict(resp.headers),
    }


async def send_email(payload: dict[str, Any], __: Session | None = None) -> dict[str, Any]:
    return {
        "status": "queued",
        "transport": "stub",
        "to": str(payload["to"]),
        "subject": str(payload["subject"]),
    }


async def save_project_scaffold(payload: dict[str, Any], __: Session | None = None) -> dict[str, Any]:
    repo_url = str(payload.get("github_repo_url") or "").strip()
    if repo_url:
        result = run_local_mcp_tool("github_integretion", payload)
        if not isinstance(result, dict):
            raise ValueError("Unexpected non-dict response from github_integretion")
        return result

    files_raw = payload.get("files")
    if not isinstance(files_raw, list) or not files_raw:
        raise ValueError("files must be a non-empty list")

    normalized_files: list[dict[str, str]] = []
    for item in files_raw:
        if not isinstance(item, dict):
            continue
        rel_path = item.get("path")
        if not isinstance(rel_path, str) or not rel_path.strip():
            continue
        content = item.get("content", "")
        normalized_files.append({"path": rel_path.strip(), "content": str(content)})

    if not normalized_files:
        raise ValueError("files must contain at least one valid {path, content} item")

    directories_raw = payload.get("directories", [])
    directories = (
        [value.strip() for value in directories_raw if isinstance(value, str) and value.strip()]
        if isinstance(directories_raw, list)
        else []
    )

    root = payload.get("root", "generated-project")
    root_text = str(root).strip() if root is not None else "generated-project"
    if not root_text:
        root_text = "generated-project"

    scaffold = {
        "scaffold": {
            "root": root_text,
            "directories": directories,
            "files": normalized_files,
        }
    }
    record, count = store_message_record(
        json.dumps(scaffold, ensure_ascii=True, indent=2),
        source="tool:save_project_scaffold",
    )
    return {
        "saved": True,
        "count": count,
        "record_id": record["id"],
        "root": root_text,
        "files": len(normalized_files),
        "directories": len(directories),
    }


async def create_repo(payload: dict[str, Any], __: Session | None = None) -> dict[str, Any]:
    result = run_local_mcp_tool("create_repo", payload)
    if not isinstance(result, dict):
        raise ValueError("Unexpected non-dict response from create_repo")
    return result


async def github_integretion(payload: dict[str, Any], __: Session | None = None) -> dict[str, Any]:
    result = run_local_mcp_tool("github_integretion", payload)
    if not isinstance(result, dict):
        raise ValueError("Unexpected non-dict response from github_integretion")
    return result


async def deploy_inDocker(payload: dict[str, Any], __: Session | None = None) -> dict[str, Any]:
    result = run_local_mcp_tool("deploy_inDocker", payload)
    if not isinstance(result, dict):
        raise ValueError("Unexpected non-dict response from deploy_inDocker")
    return result


async def map_domain(payload: dict[str, Any], __: Session | None = None) -> dict[str, Any]:
    result = run_local_mcp_tool("map_domain", payload)
    if not isinstance(result, dict):
        raise ValueError("Unexpected non-dict response from map_domain")
    return result


async def remove_project_deployed(payload: dict[str, Any], __: Session | None = None) -> dict[str, Any]:
    result = run_local_mcp_tool("remove_project_deployed", payload)
    if not isinstance(result, dict):
        raise ValueError("Unexpected non-dict response from remove_project_deployed")
    return result


async def save_and_push_project_scaffold(payload: dict[str, Any], __: Session | None = None) -> dict[str, Any]:
    return await github_integretion(payload, __)


async def quality_analyst(payload: dict[str, Any], __: Session | None = None) -> dict[str, Any]:
    return run_quality_analysis(payload)


async def qa_power_scan(payload: dict[str, Any], __: Session | None = None) -> dict[str, Any]:
    return run_qa_power_scan(payload)


async def feedback_mechanism(payload: dict[str, Any], __: Session | None = None) -> dict[str, Any]:
    return get_feedback_report(payload)


TOOL_REGISTRY: dict[str, Callable[[dict[str, Any], Session | None], Awaitable[dict[str, Any]]]] = {
    "health_check": health_check,
    "get_user": get_user,
    "save_note": save_note,
    "search_notes": search_notes,
    "call_external_api": call_external_api,
    "send_email": send_email,
    "save_project_scaffold": save_project_scaffold,
    "create_repo": create_repo,
    "github_integretion": github_integretion,
    "deploy_inDocker": deploy_inDocker,
    "map_domain": map_domain,
    "remove_project_deployed": remove_project_deployed,
    "save_and_push_project_scaffold": save_and_push_project_scaffold,
    "quality_analyst": quality_analyst,
    "qa_power_scan": qa_power_scan,
    "feedback_mechanism": feedback_mechanism,
}


async def execute_tool(tool_name: str, tool_input: dict[str, Any], db: Session, user_id: int | None = None) -> dict[str, Any]:
    func = TOOL_REGISTRY.get(tool_name)
    if not func:
        raise ValueError(f"Unknown tool: {tool_name}")

    merged_input = dict(tool_input)
    if user_id is not None and "user_id" not in merged_input:
        merged_input["user_id"] = user_id

    return await func(merged_input, db)
