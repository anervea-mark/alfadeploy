from typing import Any, Callable

from fastapi import Depends, FastAPI, Header, HTTPException
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

from config import get_settings
from schemas.tool_schemas import TOOLS
from tools import implementations as impl

settings = get_settings()

mcp = FastMCP("custom-mcp-server")
app = FastAPI(title=settings.app_name)


class ExecuteRequest(BaseModel):
    tool_name: str
    input: dict[str, Any] = Field(default_factory=dict)
    user_id: int | None = None


def verify_api_key(x_api_key: str = Header(default="")) -> None:
    if x_api_key != settings.mcp_api_key:
        raise HTTPException(status_code=401, detail="Invalid API key")


TOOL_REGISTRY: dict[str, Callable[[dict[str, Any]], Any]] = {
    "health_check": impl.health_check,
    "get_user": impl.get_user,
    "save_note": impl.save_note,
    "search_notes": impl.search_notes,
    "call_external_api": impl.call_external_api,
    "send_email": impl.send_email,
    "qa_power_scan": impl.qa_power_scan,
    "quality_analyst": impl.quality_analyst,
    "feedback_mechanism": impl.feedback_mechanism,
    "save_project_scaffold": impl.save_project_scaffold,
    "create_repo": impl.create_repo,
    "github_integretion": impl.github_integretion,
    "deploy_inDocker": impl.deploy_inDocker,
    "save_and_push_project_scaffold": impl.save_and_push_project_scaffold,
    "map_domain": impl.map_domain,
    "remove_project_deployed": impl.remove_project_deployed,
}


@mcp.tool(description="Check whether core services are reachable")
async def health_check() -> dict[str, Any]:
    return await impl.health_check({})


@mcp.tool(description="Fetch user profile by user ID")
async def get_user(user_id: int) -> dict[str, Any]:
    return await impl.get_user({"user_id": user_id})


@mcp.tool(description="Save a note for a user")
async def save_note(user_id: int, title: str, content: str) -> dict[str, Any]:
    return await impl.save_note({"user_id": user_id, "title": title, "content": content})


@mcp.tool(description="Search a user's notes by query text")
async def search_notes(user_id: int, query: str) -> dict[str, Any]:
    return await impl.search_notes({"user_id": user_id, "query": query})


@mcp.tool(description="Call an external HTTP API endpoint and inspect status code, headers, and body together. A root-path JSON 404 like '{\"detail\":\"Not Found\"}' is ambiguous and does not by itself prove the frontend build is missing.")
async def call_external_api(url: str, method: str = "GET") -> dict[str, Any]:
    return await impl.call_external_api({"url": url, "method": method})


@mcp.tool(description="Send an email message (stub transport)")
async def send_email(to: str, subject: str, body: str) -> dict[str, Any]:
    return await impl.send_email({"to": to, "subject": subject, "body": body})


@mcp.tool(description="Run a broad, non-destructive QA scan: crawl pages, inspect security headers, run basic accessibility heuristics, collect response timings, and optionally verify API endpoints.")
async def qa_power_scan(
    url: str,
    max_pages: int = 8,
    crawl_paths: list[str] | None = None,
    api_checks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return await impl.qa_power_scan(
        {
            "url": url,
            "max_pages": max_pages,
            "crawl_paths": crawl_paths or ["/"],
            "api_checks": api_checks or [],
        }
    )


@mcp.tool(description="Run automated browser QA journeys with Playwright and return a structured quality report.")
async def quality_analyst(
    url: str,
    test_cases: list[dict[str, Any]],
    headless: bool = True,
    github_repo_url: str | None = None,
    files: list[dict[str, Any]] | None = None,
    root: str = "generated-project",
    directories: list[str] | None = None,
    branch: str = "main",
    commit_message: str | None = None,
    github_token: str | None = None,
) -> dict[str, Any]:
    return await impl.quality_analyst(
        {
            "url": url,
            "test_cases": test_cases,
            "headless": headless,
            "github_repo_url": github_repo_url,
            "files": files or [],
            "root": root,
            "directories": directories or [],
            "branch": branch,
            "commit_message": commit_message or "",
            "github_token": github_token,
        }
    )


@mcp.tool(description="Retrieve the latest or specific stored QA report formatted for chat display.")
async def feedback_mechanism(report_id: str = "", format: str = "markdown") -> dict[str, Any]:
    return await impl.feedback_mechanism({"report_id": report_id, "format": format})


@mcp.tool(description="Save a structured project scaffold payload, and optionally push it when github_repo_url is provided. Keep canonical full-stack structure (frontend/ + backend/) and avoid monolithic single-file app layouts for production projects. Use create_repo first if the repository does not exist yet")
async def save_project_scaffold(
    files: list[dict[str, Any]],
    root: str = "generated-project",
    directories: list[str] | None = None,
    github_repo_url: str | None = None,
    commit_message: str = "Initial scaffold commit",
    branch: str = "main",
    github_token: str | None = None,
) -> dict[str, Any]:
    return await impl.save_project_scaffold(
        {
            "root": root,
            "directories": directories or [],
            "files": files,
            "github_repo_url": github_repo_url,
            "commit_message": commit_message,
            "branch": branch,
            "github_token": github_token,
        }
    )


@mcp.tool(description="Create a GitHub repository using GITHUB_TOKEN from runtime environment or .env. Repositories are public by default")
async def create_repo(
    name: str,
    owner: str | None = None,
    description: str = "",
    homepage: str | None = None,
    public: bool = True,
    auto_init: bool = False,
    github_token: str | None = None,
) -> dict[str, Any]:
    return await impl.create_repo(
        {
            "name": name,
            "owner": owner,
            "description": description,
            "homepage": homepage,
            "public": public,
            "auto_init": auto_init,
            "github_token": github_token,
        }
    )


@mcp.tool(description="Save scaffold files locally and push generated project to GitHub using GITHUB_TOKEN from runtime environment or .env. Preserve canonical frontend/ + backend/ structure and avoid single-file monolith outputs for full-stack projects. Use create_repo first if the repository does not exist yet")
async def github_integretion(
    files: list[dict[str, Any]],
    github_repo_url: str,
    root: str = "generated-project",
    directories: list[str] | None = None,
    commit_message: str = "Initial scaffold commit",
    branch: str = "main",
    github_token: str | None = None,
) -> dict[str, Any]:
    return await impl.github_integretion(
        {
            "root": root,
            "directories": directories or [],
            "files": files,
            "github_repo_url": github_repo_url,
            "commit_message": commit_message,
            "branch": branch,
            "github_token": github_token,
        }
    )


@mcp.tool(description="Clone a GitHub repo onto the configured host, deploy its app inside Docker, and automatically inspect arbitrary repository structures instead of assuming fixed folders. Prefer leaving fastapi_module empty so the service auto-detects the correct import path from repository files. Auto-detection is dynamic: it scans FastAPI app variable names and runtime hints (for example uvicorn module:attr in docker-compose/Procfile/.env) to choose a deployable module. Only pass fastapi_module when you have verified the exact module path in the repo. Do not ask users to move FastAPI files to repository root as a first step; deployment always writes an auto-generated Dockerfile under .mcp-deploy/Dockerfile, runs docker build remotely, and installs dependencies from the detected requirements file when present. Do not describe this tool as running raw Python/uvicorn on the host or skipping Dockerfile/dependency installation unless the tool output explicitly proves that. When the repo contains either a buildable frontend (for example React/Vite) or a plain static frontend anywhere sensible in the tree, serve that interactive frontend from the returned public URL even when there is no backend API. The returned public_url is only the temporary direct host:port deployment URL, not a mapped custom domain. Use map_domain separately and only treat the custom domain as ready when map_domain succeeds. deploy_docker_command must be only a command prefix like 'docker', 'sudo docker', or 'podman', not shell tricks or a full docker run command.")
async def deploy_inDocker(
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
    return await impl.deploy_inDocker(
        {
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
        }
    )


@mcp.tool(description="Map a deployed Dockerized app to a domain using nginx with HTTPS required. Prefer passing container_name, but when omitted the tool will use the latest successful deployment and auto-detect the published host port instead of guessing container port 8000. For frontend deployments it automatically verifies the root path '/' instead of assuming '/docs'. The domain argument is authoritative: do not invent or substitute a different hostname on failure. Clean alias domains are allowed when they still clearly describe the app, so quiz.anervea.live can map to a python-quiz deployment. For your deployments, requested domains should live under anervea.live, and when hostinger_zone_domain is omitted the tool will default that managed zone for *.anervea.live domains. Choose short clean subdomains such as 'cppquiz.anervea.live' or 'subway.anervea.live' and avoid repeated hyphens or long repo-shaped names unless the user explicitly wants them. The tool fails instead of silently returning a non-HTTPS or alternate link.")
async def map_domain(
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
    return await impl.map_domain(
        {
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
        }
    )


@mcp.tool(description="Stop and remove deployed projects from the remote host after the user explicitly confirms. By default it removes one targeted deployment container and its project directory, and optionally its Docker image. If no target is passed, the tool uses the latest tracked deployment or the only discovered managed deployment. Set remove_all=true only when the user explicitly wants every managed deployment under the MCP deploy root removed.")
async def remove_project_deployed(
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
    return await impl.remove_project_deployed(
        {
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
        }
    )


async def save_and_push_project_scaffold(
    files: list[dict[str, Any]],
    github_repo_url: str,
    root: str = "generated-project",
    directories: list[str] | None = None,
    commit_message: str = "Initial scaffold commit",
    branch: str = "main",
    github_token: str | None = None,
) -> dict[str, Any]:
    return await github_integretion(
        files=files,
        github_repo_url=github_repo_url,
        root=root,
        directories=directories,
        commit_message=commit_message,
        branch=branch,
        github_token=github_token,
    )


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "mcp", "message": "MCP is connected"}


@app.get("/tools", dependencies=[Depends(verify_api_key)])
async def list_tools() -> dict[str, Any]:
    return {"tools": TOOLS}


@app.post("/execute", dependencies=[Depends(verify_api_key)])
async def execute_tool(payload: ExecuteRequest) -> dict[str, Any]:
    func = TOOL_REGISTRY.get(payload.tool_name)
    if not func:
        raise HTTPException(status_code=404, detail=f"Unknown tool: {payload.tool_name}")

    merged_input = dict(payload.input)
    if payload.user_id and "user_id" not in merged_input:
        merged_input["user_id"] = payload.user_id

    result = await func(merged_input)
    return {"ok": True, "tool": payload.tool_name, "result": result}


# main tool route yahi se chalti hai
app.mount("/", mcp.sse_app())
