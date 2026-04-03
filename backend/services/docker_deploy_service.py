from __future__ import annotations

import base64
import io
import json
import re
import shlex
import socket
import stat
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

import httpx
import paramiko

from ..config import get_settings

BASE_DIR = Path(__file__).resolve().parents[2]
COMMON_FASTAPI_CANDIDATES: list[tuple[str, str]] = [
    ("backend/main.py", "backend.main:app"),
    ("main.py", "main:app"),
]
RUNTIME_HINT_FILES = [
    "docker-compose.yml",
    "docker-compose.yaml",
    "Procfile",
    ".env",
]
COMMON_REQUIREMENTS_FILES = [
    "backend/requirements.txt",
    "requirements.txt",
]
COMMON_FRONTEND_PACKAGE_CANDIDATES = [
    "frontend/package.json",
]
COMMON_STATIC_FRONTEND_DIR_CANDIDATES = [
    "frontend",
    ".",
]
FRONTEND_DIR_HINTS = {"app", "build", "client", "dist", "frontend", "out", "public", "site", "ui", "web"}
NON_FRONTEND_HTML_DIR_HINTS = {"doc", "docs", "email", "emails", "template", "templates", "test", "tests"}
GENERIC_DEPLOYMENT_TOKENS = {"api", "app", "backend", "frontend", "project", "repo", "service", "site", "web"}
COMMON_FRONTEND_SOURCE_MARKERS = [
    "index.html",
    "src/main.ts",
    "src/main.tsx",
    "src/main.js",
    "src/main.jsx",
    "src/index.ts",
    "src/index.tsx",
    "src/index.js",
    "src/index.jsx",
    "app/page.tsx",
    "app/page.jsx",
    "pages/index.tsx",
    "pages/index.jsx",
]
SKIP_DIRS = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
    "venv",
}
PROJECT_WRAPPER_NOISE_FILES = {
    ".gitignore",
    "docker-compose.yml",
    "docker-compose.yaml",
    "dockerfile",
    "jenkinsfile",
    "license",
    "license.md",
    "readme",
    "readme.md",
}
PROJECT_WRAPPER_MARKER_FILES = {
    "main.py",
    "app.py",
    "index.html",
    "package.json",
    "project-config.json",
    "pyproject.toml",
    "requirements.txt",
}
PROJECT_WRAPPER_MARKER_DIRS = {"backend", "frontend", "app", "api", "server", "src"}
DEPLOYMENT_STATE_FILE = BASE_DIR / "deployment_state.json"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_deployment_state() -> list[dict[str, Any]]:
    try:
        if not DEPLOYMENT_STATE_FILE.exists():
            return []
        payload = json.loads(DEPLOYMENT_STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return payload if isinstance(payload, list) else []


def _save_deployment_state(records: list[dict[str, Any]]) -> None:
    DEPLOYMENT_STATE_FILE.write_text(json.dumps(records, ensure_ascii=True, indent=2), encoding="utf-8")


def _remember_deployment(record: dict[str, Any]) -> None:
    records = _load_deployment_state()
    filtered: list[dict[str, Any]] = []
    for item in records:
        if not isinstance(item, dict):
            continue
        if str(item.get("container_name") or "") == str(record.get("container_name") or ""):
            continue
        filtered.append(item)
    filtered.append(record)
    _save_deployment_state(filtered)


def _forget_deployment(*, container_name: str | None = None, remote_project_dir: str | None = None) -> None:
    records = _load_deployment_state()
    filtered: list[dict[str, Any]] = []
    for item in records:
        if not isinstance(item, dict):
            continue
        if container_name and str(item.get("container_name") or "") == container_name:
            continue
        if remote_project_dir and str(item.get("remote_project_dir") or "") == remote_project_dir:
            continue
        filtered.append(item)
    if filtered != records:
        _save_deployment_state(filtered)


def _latest_deployment_record() -> dict[str, Any] | None:
    records = _load_deployment_state()
    valid = [item for item in records if isinstance(item, dict)]
    if not valid:
        return None
    valid.sort(key=lambda item: str(item.get("updated_at") or ""))
    return valid[-1]


def _find_deployment_by_domain(domain: str) -> dict[str, Any] | None:
    """Return the deployment record whose app_name or container_name most closely
    matches the subdomain label of *domain*.

    For example ``subway.anervea.live`` produces slug ``subway`` and will match a
    record whose ``app_name`` is ``subway`` or whose ``container_name`` is
    ``mcp-deploy-subway``.  Returns ``None`` when no record matches.
    """
    records = _load_deployment_state()
    valid = [item for item in records if isinstance(item, dict)]
    if not valid:
        return None
    valid.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)

    # Derive the slug that deploy_repo_in_docker would have produced for this domain.
    # The subdomain is the first label, e.g. 'subway' from 'subway.anervea.live'.
    subdomain_slug = _slugify(domain.split(".")[0])
    expected_container = _trim_name(f"mcp-deploy-{subdomain_slug}")

    best_match: dict[str, Any] | None = None
    best_score = 0
    best_count = 0
    for record in valid:
        app_name = _slugify(str(record.get("app_name") or ""))
        container = str(record.get("container_name") or "")
        deployment_slug = _deployment_slug_from_container(container)
        score = _deployment_match_score(domain_slug=subdomain_slug, app_slug=app_name, deployment_slug=deployment_slug)
        if container == expected_container:
            score = max(score, 4)
        if score > best_score:
            best_score = score
            best_match = record
            best_count = 1
        elif score and score == best_score:
            best_count += 1

    if best_score == 0:
        return None
    if best_count > 1 and best_score < 4:
        return None
    return best_match


def _find_deployment_by_container_name(container_name: str) -> dict[str, Any] | None:
    normalized = str(container_name or "").strip()
    if not normalized:
        return None

    records = _load_deployment_state()
    valid = [item for item in records if isinstance(item, dict)]
    valid.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
    for record in valid:
        if str(record.get("container_name") or "").strip() == normalized:
            return record
    return None


def _managed_domain_slug(domain: str) -> str:
    normalized = _normalize_domain(domain)
    labels = normalized.split(".")
    if len(labels) < 3:
        return _slugify(labels[0])
    return _slugify(labels[0])


def _deployment_slug_from_container(container_name: str) -> str:
    normalized = str(container_name or "").strip()
    prefix = "mcp-deploy-"
    if normalized.startswith(prefix):
        normalized = normalized[len(prefix):]
    return _slugify(normalized)


def _slug_prefix_match(left: str, right: str) -> bool:
    if not left or not right:
        return False
    return left == right or left.startswith(f"{right}-") or right.startswith(f"{left}-")


def _slug_tokens(slug: str) -> list[str]:
    return [
        token
        for token in str(slug or "").split("-")
        if token and token not in GENERIC_DEPLOYMENT_TOKENS
    ]


def _slug_semantic_match(left: str, right: str) -> bool:
    if _slug_prefix_match(left, right):
        return True

    left_tokens = set(_slug_tokens(left))
    right_tokens = set(_slug_tokens(right))
    if not left_tokens or not right_tokens:
        return False
    return left_tokens.issubset(right_tokens) or right_tokens.issubset(left_tokens)


def _deployment_match_score(*, domain_slug: str, app_slug: str, deployment_slug: str) -> int:
    if not domain_slug:
        return 0
    if app_slug == domain_slug or deployment_slug == domain_slug:
        return 4
    if _slug_prefix_match(domain_slug, app_slug):
        return 3
    if _slug_prefix_match(domain_slug, deployment_slug):
        return 3
    if _slug_semantic_match(domain_slug, app_slug):
        return 2
    if _slug_semantic_match(domain_slug, deployment_slug):
        return 2
    return 0


def _validate_managed_domain_target(*, domain: str, container_name: str) -> None:
    normalized_domain = _normalize_domain(domain)
    if normalized_domain == "anervea.live" or not normalized_domain.endswith(".anervea.live"):
        return

    domain_slug = _managed_domain_slug(normalized_domain)
    deployment_slug = _deployment_slug_from_container(container_name)
    if not domain_slug or not deployment_slug:
        return

    if _slug_semantic_match(domain_slug, deployment_slug):
        return

    raise ValueError(
        f"Refusing to map managed domain '{normalized_domain}' to unrelated deployment '{container_name}'. "
        f"Expected the domain slug '{domain_slug}' to match the deployment slug '{deployment_slug}'."
    )


def deploy_repo_in_docker(
    *,
    github_repo_url: str,
    branch: str = "main",
    app_name: str | None = None,
    fastapi_module: str | None = None,
    public_host: str | None = None,
    deploy_ssh_host: str | None = None,
    deploy_ssh_user: str | None = None,
    deploy_ssh_port: int | None = None,
    deploy_ssh_key_path: str | None = None,
    deploy_ssh_private_key: str | None = None,
    deploy_docker_command: str | None = None,
    github_token: str = "",
) -> dict[str, Any]:
    settings = get_settings()

    repo_url = _normalize_github_repo_url(github_repo_url)
    owner, repo = _parse_github_repo(repo_url)
    ssh_host = (deploy_ssh_host or settings.deploy_ssh_host).strip()
    if not ssh_host:
        raise ValueError("DEPLOY_SSH_HOST is not configured.")

    ssh_user = (deploy_ssh_user or settings.deploy_ssh_user).strip() or "ubuntu"
    ssh_port = int(deploy_ssh_port or settings.deploy_ssh_port)
    deploy_root = str(PurePosixPath(settings.deploy_base_dir.strip() or "/opt/mcp-deployments"))
    docker_command = _normalize_shell_command(deploy_docker_command or settings.deploy_docker_command)
    scheme = settings.deploy_public_scheme.strip() or "http"
    resolved_public_host = (public_host or settings.deploy_public_host or ssh_host).strip()
    if not resolved_public_host:
        raise ValueError("DEPLOY_PUBLIC_HOST is not configured.")

    slug = _slugify(app_name or repo)
    container_name = _trim_name(f"mcp-deploy-{slug}")
    image_name = container_name
    remote_project_dir = str(PurePosixPath(deploy_root) / slug)

    ssh = _connect_ssh(
        host=ssh_host,
        port=ssh_port,
        username=ssh_user,
        key_path=deploy_ssh_key_path or settings.deploy_ssh_key_path,
        private_key=deploy_ssh_private_key or settings.deploy_ssh_private_key,
    )
    try:
        _sync_repo_on_remote(
            ssh=ssh,
            repo_url=repo_url,
            branch=branch.strip() or "main",
            remote_project_dir=remote_project_dir,
            github_token=github_token,
        )

        sftp = ssh.open_sftp()
        effective_project_dir = remote_project_dir
        try:
            effective_project_dir = _resolve_effective_project_dir(sftp, remote_project_dir)
            frontend_project = _detect_frontend_project(sftp, effective_project_dir)
            provided_fastapi_module = fastapi_module.strip() if isinstance(fastapi_module, str) and fastapi_module.strip() else None
            resolved_fastapi_module = None
            module_autocorrected = False
            module_notes: list[str] = []
            frontend_only = False
            resolved_fastapi_module, module_autocorrected, module_resolution_error = _resolve_fastapi_module(
                sftp,
                effective_project_dir,
                provided_fastapi_module,
            )
            if effective_project_dir != remote_project_dir:
                nested_root = PurePosixPath(effective_project_dir).relative_to(PurePosixPath(remote_project_dir)).as_posix()
                module_notes.append(
                    f"Detected a redundant top-level project wrapper directory and deployed from '{nested_root}'."
                )
            if module_resolution_error:
                if frontend_project:
                    frontend_only = True
                    source_label = f"provided fastapi_module '{provided_fastapi_module}'" if provided_fastapi_module else "project-config.json fastapi_module"
                    module_notes.append(
                        f"{source_label} was not valid. "
                        "Proceeding as frontend-only deployment because a frontend project was detected."
                    )
                else:
                    raise ValueError(module_resolution_error)

            if not resolved_fastapi_module and not frontend_only:
                try:
                    resolved_fastapi_module = _detect_fastapi_module(sftp, effective_project_dir)
                except ValueError:
                    if frontend_project:
                        frontend_only = True
                    else:
                        raise

            if module_autocorrected and provided_fastapi_module and resolved_fastapi_module:
                module_notes.append(
                    f"Provided fastapi_module '{provided_fastapi_module}' did not match repository layout. "
                    f"Auto-corrected to '{resolved_fastapi_module}'."
                )

            runtime_module = resolved_fastapi_module
            if frontend_project and resolved_fastapi_module:
                _write_remote_text(
                    sftp,
                    str(PurePosixPath(effective_project_dir) / "mcp_frontend_wrapper.py"),
                    _render_frontend_wrapper(fastapi_module=resolved_fastapi_module),
                )
                runtime_module = "mcp_frontend_wrapper:app"
            elif frontend_project:
                _write_remote_text(
                    sftp,
                    str(PurePosixPath(effective_project_dir) / "mcp_static_frontend.py"),
                    _render_static_frontend_app(),
                )
                runtime_module = "mcp_static_frontend:app"
            requirements_file = _detect_requirements_file(sftp, effective_project_dir)
            pythonpath_entries = _detect_pythonpath_entries(
                sftp,
                effective_project_dir,
                resolved_fastapi_module,
            )
            dockerfile_path = str(PurePosixPath(effective_project_dir) / ".mcp-deploy" / "Dockerfile")
            _write_remote_text(
                sftp,
                dockerfile_path,
                _render_dockerfile(
                    fastapi_module=runtime_module,
                    requirements_file=requirements_file,
                    pythonpath_entries=pythonpath_entries,
                    frontend_package_dir=(
                        frontend_project.get("package_dir")
                        if frontend_project and frontend_project.get("mode") == "build"
                        else None
                    ),
                    frontend_static_dir=(
                        frontend_project.get("source_dir")
                        if frontend_project and frontend_project.get("mode") == "static"
                        else None
                    ),
                ),
            )
        finally:
            sftp.close()

        existing_port = _get_existing_container_port(ssh, docker_command, container_name)
        host_port = existing_port or _find_open_remote_port(
            ssh,
            start=int(settings.deploy_port_start),
            end=int(settings.deploy_port_end),
        )

        _build_and_run_container(
            ssh=ssh,
            docker_command=docker_command,
            remote_project_dir=effective_project_dir,
            dockerfile_path=str(PurePosixPath(effective_project_dir) / ".mcp-deploy" / "Dockerfile"),
            image_name=image_name,
            container_name=container_name,
            host_port=host_port,
        )
        _wait_for_fastapi(
            ssh=ssh,
            docker_command=docker_command,
            container_name=container_name,
            host_port=host_port,
        )

        public_url = f"{scheme}://{resolved_public_host}:{host_port}"
        entry_path = "/" if frontend_project else "/docs"
        entry_url = public_url if entry_path == "/" else f"{public_url}{entry_path}"
        result = {
            "deployed": True,
            "github_repo_url": repo_url,
            "repo_owner": owner,
            "repo_name": repo,
            "branch": branch.strip() or "main",
            "app_name": slug,
            "remote_project_dir": remote_project_dir,
            "effective_project_dir": effective_project_dir,
            "container_name": container_name,
            "image_name": image_name,
            "deployment_strategy": "docker_build",
            "dockerfile_mode": "auto_generated",
            "generated_dockerfile_path": dockerfile_path,
            "docker_build_context": effective_project_dir,
            "dependency_installation": {
                "mode": "pip_requirements" if requirements_file else "fallback_fastapi_uvicorn",
                "requirements_file": requirements_file,
            },
            "provided_fastapi_module": provided_fastapi_module,
            "fastapi_module": resolved_fastapi_module,
            "runtime_module": runtime_module,
            "module_autocorrected": module_autocorrected,
            "module_resolution_note": " ".join(module_notes) if module_notes else None,
            "requirements_file": requirements_file,
            "frontend_enabled": bool(frontend_project),
            "frontend_only": bool(frontend_project and not resolved_fastapi_module),
            "frontend_mode": str(frontend_project.get("mode") or "") if frontend_project else None,
            "frontend_package_dir": frontend_project.get("package_dir") if frontend_project else None,
            "frontend_source_dir": frontend_project.get("source_dir") if frontend_project else None,
            "public_url": public_url,
            "entry_path": entry_path,
            "entry_url": entry_url,
            "docs_url": entry_url,
            "port": host_port,
        }
        _remember_deployment(
            {
                "github_repo_url": repo_url,
                "repo_owner": owner,
                "repo_name": repo,
                "branch": branch.strip() or "main",
                "app_name": slug,
                "container_name": container_name,
                "image_name": image_name,
                "remote_project_dir": remote_project_dir,
                "port": host_port,
                "public_url": public_url,
                "frontend_enabled": bool(frontend_project),
                "frontend_only": bool(frontend_project and not resolved_fastapi_module),
                "frontend_mode": str(frontend_project.get("mode") or "") if frontend_project else None,
                "entry_path": entry_path,
                "updated_at": _utc_now_iso(),
            }
        )
        return result
    finally:
        ssh.close()


def map_domain_to_deployment(
    *,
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
    hostinger_api_token: str = "",
    hostinger_zone_domain: str | None = None,
    dns_target_ip: str | None = None,
    include_www_alias: bool = True,
    enable_https: bool = True,
) -> dict[str, Any]:
    """
    Full domain mapping flow:
      1. Sync Hostinger DNS (if token provided) — FIRST so propagation starts early
      2. Wait for DNS propagation to the server IP
      3. Install nginx + write reverse-proxy config
      4. Run certbot for TLS ONLY after DNS is confirmed pointing to the server
      5. Return full status including warnings for every step that was skipped/failed
    """
    settings = get_settings()
    steps: list[dict[str, Any]] = []

    normalized_domain = _normalize_domain(domain)
    normalized_docs_path = _normalize_docs_path(docs_path)
    ssh_host = (deploy_ssh_host or settings.deploy_ssh_host).strip()
    if not ssh_host:
        raise ValueError("DEPLOY_SSH_HOST is not configured.")

    ssh_user = (deploy_ssh_user or settings.deploy_ssh_user).strip() or "ubuntu"
    ssh_port = int(deploy_ssh_port or settings.deploy_ssh_port)
    docker_command = _normalize_shell_command(deploy_docker_command or settings.deploy_docker_command)
    resolved_zone_domain = _normalize_domain(hostinger_zone_domain or _extract_zone_domain(normalized_domain))
    raw_dns_target = (dns_target_ip or ssh_host).strip()
    if not raw_dns_target:
        raise ValueError("dns_target_ip could not be resolved.")
    resolved_dns_target_ip = _resolve_dns_target_ip(raw_dns_target)
    if resolved_dns_target_ip != raw_dns_target:
        steps.append(
            {
                "step": "dns_target_resolution",
                "status": "ok",
                "detail": f"Resolved DNS target '{raw_dns_target}' to {resolved_dns_target_ip}.",
            }
        )
    # HTTPS is required for mapped domains; ignore attempts to disable it.
    if not enable_https:
        enable_https = True
        steps.append(
            {
                "step": "https_policy",
                "status": "ok",
                "detail": "enable_https=False was requested, but HTTPS is enforced for mapped domains. Continuing with TLS setup.",
            }
        )

    resolved_hostinger_api_token = (hostinger_api_token or settings.hostinger_api_token).strip()

    # ── STEP 1: Hostinger DNS sync (before anything else so propagation starts) ──
    hostinger_result: dict[str, Any] = {
        "checked": False,
        "updated": False,
        "zone_domain": resolved_zone_domain,
        "skipped_reason": None,
    }
    if resolved_hostinger_api_token:
        try:
            hostinger_result = _sync_hostinger_dns(
                domain=normalized_domain,
                zone_domain=resolved_zone_domain,
                target_ip=resolved_dns_target_ip,
                api_token=resolved_hostinger_api_token,
                include_www_alias=include_www_alias,
            )
            steps.append({"step": "hostinger_dns_sync", "status": "ok"})
        except Exception as exc:
            # Non-fatal: log the error and continue; the domain may already be configured
            hostinger_result["error"] = str(exc)
            hostinger_result["skipped_reason"] = "Hostinger API call failed — continuing without DNS update"
            steps.append({"step": "hostinger_dns_sync", "status": "warning", "detail": str(exc)})
    else:
        hostinger_result["skipped_reason"] = "No Hostinger API token provided"
        steps.append({"step": "hostinger_dns_sync", "status": "skipped", "detail": "no token"})

    # ── STEP 2: Wait for DNS propagation to the server IP ──
    dns_result = _wait_for_dns_propagation(
        domain=normalized_domain,
        target_ip=resolved_dns_target_ip,
        max_wait_seconds=180,
    )
    steps.append({
        "step": "dns_propagation",
        "status": "ok" if dns_result["matches_target"] else "warning",
        "detail": dns_result,
    })

    # ── STEP 3: Connect SSH, resolve port, install nginx ──
    ssh = _connect_ssh(
        host=ssh_host,
        port=ssh_port,
        username=ssh_user,
        key_path=deploy_ssh_key_path or settings.deploy_ssh_key_path,
        private_key=deploy_ssh_private_key or settings.deploy_ssh_private_key,
    )
    try:
        resolved_container_name = container_name.strip() if isinstance(container_name, str) and container_name.strip() else None
        resolved_port = int(port) if port is not None else None
        matched = None
        deployment_record = None
        if not resolved_container_name:
            # Always try to resolve the deployment from the managed domain slug first, even
            # when the caller passed a port. That lets us override stale ports with the
            # current published port of the correct container instead of trusting old input.
            matched = _find_deployment_by_domain(normalized_domain)
            if matched is None and resolved_port is None:
                # No slug match — fall back to latest only when there is exactly ONE
                # deployment (unambiguous) or zero deployments.
                all_records = _load_deployment_state()
                valid_records = [r for r in all_records if isinstance(r, dict)]
                if len(valid_records) == 1:
                    matched = valid_records[0]
                elif len(valid_records) > 1:
                    available = ", ".join(
                        str(r.get("container_name") or r.get("app_name") or "?")
                        for r in valid_records
                    )
                    raise ValueError(
                        f"Cannot auto-detect which deployment to map to '{normalized_domain}' "
                        f"because multiple deployments exist and none match the domain slug. "
                        f"Pass container_name explicitly. Available: {available}"
                    )
            if matched:
                deployment_record = matched
                resolved_container_name = str(matched.get("container_name") or "").strip() or None
                latest_port = matched.get("port")
                if resolved_port is None and latest_port not in (None, ""):
                    try:
                        resolved_port = int(latest_port)
                    except (TypeError, ValueError):
                        resolved_port = None
                if resolved_container_name:
                    steps.append(
                        {
                            "step": "deployment_resolution",
                            "status": "ok",
                            "detail": f"Resolved domain '{normalized_domain}' → container '{resolved_container_name}' from deployment state.",
                        }
                    )
        if (
            resolved_container_name is None
            and resolved_port is not None
            and normalized_domain.endswith(".anervea.live")
        ):
            raise ValueError(
                f"Refusing to map managed domain '{normalized_domain}' by port alone because that can attach the wrong app. "
                "Pass container_name explicitly or deploy the project first so the correct deployment can be inferred."
            )
        if resolved_container_name:
            _validate_managed_domain_target(domain=normalized_domain, container_name=resolved_container_name)
            if deployment_record is None:
                deployment_record = _find_deployment_by_container_name(resolved_container_name)
        detected_container_port: int | None = None
        if resolved_container_name:
            detected_container_port = _get_existing_container_port(ssh, docker_command, resolved_container_name)

        if detected_container_port is not None:
            if resolved_port is not None and resolved_port != detected_container_port:
                steps.append(
                    {
                        "step": "port_resolution",
                        "status": "ok",
                        "detail": (
                            f"Using detected published port {detected_container_port} for container "
                            f"'{resolved_container_name}' instead of requested port {resolved_port}."
                        ),
                    }
                )
            resolved_port = detected_container_port
        elif resolved_port is None:
            if not resolved_container_name:
                raise ValueError("Either port or container_name is required for map_domain.")
            raise ValueError(f"Could not determine the published port for container '{resolved_container_name}'.")

        if (
            normalized_docs_path == "/docs"
            and isinstance(deployment_record, dict)
            and bool(deployment_record.get("frontend_enabled"))
        ):
            normalized_docs_path = "/"
            steps.append(
                {
                    "step": "docs_path_resolution",
                    "status": "ok",
                    "detail": "Using '/' for frontend deployment verification instead of the default '/docs'.",
                }
            )

        # Install nginx and certbot, write site config, reload
        _install_reverse_proxy_dependencies(ssh, enable_https=enable_https)
        site_name = _trim_name(f"mcp-domain-{_slugify(normalized_domain)}")
        nginx_config = _render_nginx_site(domain=normalized_domain, proxy_port=resolved_port)
        _write_nginx_site(ssh, site_name=site_name, nginx_config=nginx_config, proxy_port=resolved_port, domain=normalized_domain)
        _reload_nginx(ssh)
        try:
            _wait_for_local_proxy(ssh, domain=normalized_domain, proxy_port=resolved_port)
        except RuntimeError as proxy_exc:
            heal_details: list[str] = []
            refreshed_port = resolved_port

            if resolved_container_name:
                latest_container_port = _get_existing_container_port(ssh, docker_command, resolved_container_name)
                if latest_container_port is not None and latest_container_port != resolved_port:
                    refreshed_port = latest_container_port
                    heal_details.append(
                        f"Detected updated published port {latest_container_port} for container '{resolved_container_name}'."
                    )

            backend_ready = _wait_for_direct_http_service(ssh, port=refreshed_port)
            if backend_ready:
                heal_details.append(f"Backend responded directly on 127.0.0.1:{refreshed_port}. Retrying nginx.")
                if refreshed_port != resolved_port:
                    resolved_port = refreshed_port
                    nginx_config = _render_nginx_site(domain=normalized_domain, proxy_port=resolved_port)
                    _write_nginx_site(
                        ssh,
                        site_name=site_name,
                        nginx_config=nginx_config,
                        proxy_port=resolved_port,
                        domain=normalized_domain,
                    )
                _reload_nginx(ssh)
                _run_remote(ssh, "sleep 3", check=False)
                try:
                    _wait_for_local_proxy(ssh, domain=normalized_domain, proxy_port=resolved_port)
                except RuntimeError as retry_exc:
                    debug_snapshot = _collect_local_proxy_debug_snapshot(
                        ssh,
                        domain=normalized_domain,
                        proxy_port=resolved_port,
                        container_name=resolved_container_name,
                        docker_command=docker_command,
                    )
                    detail = " ".join(heal_details + [str(retry_exc)]).strip()
                    if debug_snapshot:
                        detail = f"{detail}\n\n{debug_snapshot}"
                    raise RuntimeError(detail) from retry_exc
                steps.append(
                    {
                        "step": "nginx_self_heal",
                        "status": "ok",
                        "detail": " ".join(heal_details) or "Retried nginx proxy after verifying the backend port.",
                    }
                )
            else:
                debug_snapshot = _collect_local_proxy_debug_snapshot(
                    ssh,
                    domain=normalized_domain,
                    proxy_port=refreshed_port,
                    container_name=resolved_container_name,
                    docker_command=docker_command,
                )
                detail = str(proxy_exc)
                if debug_snapshot:
                    detail = f"{detail}\n\n{debug_snapshot}"
                raise RuntimeError(detail) from proxy_exc
        steps.append({"step": "nginx_setup", "status": "ok", "site": site_name, "port": resolved_port})

        # ── STEP 4: TLS (certbot) — only when DNS confirmed AND enable_https requested ──
        tls_enabled = False
        tls_error: str | None = None

        tls_email = (certbot_email or settings.deploy_certbot_email).strip()

        if not tls_email:
            raise ValueError(
                "HTTPS is required for mapped domains, but certbot_email is not configured. "
                "Pass certbot_email or set DEPLOY_CERTBOT_EMAIL."
            )
        if not dns_result.get("matches_target"):
            raise RuntimeError(
                f"HTTPS mapping requires DNS for {normalized_domain} to resolve to {resolved_dns_target_ip}, "
                f"but it currently resolves to {dns_result.get('resolved_ips')}. Re-run map_domain after DNS propagation."
            )

        try:
            _obtain_tls_certificate(ssh, domain=normalized_domain, email=tls_email)
            _reload_nginx(ssh)
            tls_enabled = True
            # BUG 1 FIX: sleep after reload so nginx workers finish swapping certs before probing
            _run_remote(ssh, "sleep 5", check=False)
            try:
                _wait_for_public_proxy(ssh, domain=normalized_domain, docs_path=normalized_docs_path, https=True)
            except RuntimeError as probe_exc:
                # Internal SSH curl probe failed — do an EXTERNAL check from the MCP backend.
                # This handles the false-negative case where the internal sidecar probe times out
                # but the domain is actually live and reachable from the internet.
                if _verify_https_externally(domain=normalized_domain, docs_path=normalized_docs_path):
                    steps.append({
                        "step": "https_external_verify",
                        "status": "ok",
                        "detail": "Internal SSH probe timed out but external HTTPS check succeeded — domain is live.",
                    })
                    tls_enabled = True
                else:
                    raise  # re-raise original probe error
            steps.append({"step": "certbot", "status": "ok"})
        except Exception as exc:
            debug_snapshot = _collect_https_debug_snapshot(ssh, domain=normalized_domain)
            tls_error = str(exc)
            if debug_snapshot:
                tls_error = f"{tls_error}\n\n{debug_snapshot}"
            steps.append({"step": "certbot", "status": "error", "detail": tls_error})
            raise RuntimeError(
                f"HTTPS setup failed for {normalized_domain}: {tls_error}. "
                "DNS already resolved to this server, so the remaining issue is nginx/certbot or HTTPS reachability "
                "on ports 80/443. Verify the remote nginx site and retry."
            ) from exc

        public_url = f"https://{normalized_domain}"
        return {
            "mapped": True,
            "domain": normalized_domain,
            "public_url": public_url,
            "docs_url": f"{public_url}{normalized_docs_path}",
            "container_name": resolved_container_name,
            "port": resolved_port,
            "tls_enabled": tls_enabled,
            "tls_error": tls_error,
            "dns": dns_result,
            "hostinger": hostinger_result,
            "nginx_site": site_name,
            "steps": steps,
        }
    finally:
        ssh.close()


def remove_project_deployed(
    *,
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
    if not confirmed:
        raise ValueError("Removal requires confirmed=True after explicit user approval.")

    settings = get_settings()
    ssh_host = (deploy_ssh_host or settings.deploy_ssh_host).strip()
    if not ssh_host:
        raise ValueError("DEPLOY_SSH_HOST is not configured.")

    ssh_user = (deploy_ssh_user or settings.deploy_ssh_user).strip() or "ubuntu"
    ssh_port = int(deploy_ssh_port or settings.deploy_ssh_port)
    docker_command = _normalize_shell_command(deploy_docker_command or settings.deploy_docker_command)
    deploy_root = PurePosixPath(settings.deploy_base_dir.strip() or "/opt/mcp-deployments")
    has_explicit_target = any(
        [
            isinstance(container_name, str) and container_name.strip(),
            isinstance(app_name, str) and app_name.strip(),
            isinstance(remote_project_dir, str) and remote_project_dir.strip(),
        ]
    )

    ssh = _connect_ssh(
        host=ssh_host,
        port=ssh_port,
        username=ssh_user,
        key_path=deploy_ssh_key_path or settings.deploy_ssh_key_path,
        private_key=deploy_ssh_private_key or settings.deploy_ssh_private_key,
    )
    try:
        if remove_all:
            discovered_targets = _discover_remote_deployments(
                ssh=ssh,
                docker_command=docker_command,
                deploy_root=deploy_root,
            )
            if not discovered_targets:
                gc_result = _reclaim_remote_docker_disk_space(ssh=ssh, docker_command=docker_command)
                return {
                    "removed": False,
                    "confirmed": True,
                    "remove_all": True,
                    "removed_count": 0,
                    "targets": [],
                    "detail": f"No managed deployments were found under {deploy_root.as_posix()}.",
                    "disk_reclaim": gc_result,
                }

            removed_targets: list[dict[str, Any]] = []
            for target in discovered_targets:
                removed_container = _remove_remote_container(ssh, docker_command, target["container_name"])
                removed_image = False
                if remove_image:
                    removed_image = _remove_remote_image(ssh, docker_command, target["image_name"])
                removed_project_dir = _remove_remote_project_dir(ssh, target["remote_project_dir"], deploy_root)
                if not any([removed_container, removed_image, removed_project_dir]):
                    continue
                _forget_deployment(
                    container_name=target["container_name"] if removed_container or removed_image else None,
                    remote_project_dir=target["remote_project_dir"] if removed_project_dir else None,
                )
                removed_targets.append(
                    {
                        "container_name": target["container_name"],
                        "image_name": target["image_name"],
                        "remote_project_dir": target["remote_project_dir"],
                        "removed_container": removed_container,
                        "removed_image": removed_image,
                        "removed_project_dir": removed_project_dir,
                    }
                )

            gc_result = _reclaim_remote_docker_disk_space(ssh=ssh, docker_command=docker_command)

            return {
                "removed": bool(removed_targets),
                "confirmed": True,
                "remove_all": True,
                "removed_count": len(removed_targets),
                "targets": removed_targets,
                "disk_reclaim": gc_result,
            }

        if not has_explicit_target:
            latest = _latest_deployment_record()
            if latest is not None:
                container_name = str(latest.get("container_name") or "").strip() or container_name
                app_name = str(latest.get("app_name") or "").strip() or app_name
                remote_project_dir = str(latest.get("remote_project_dir") or "").strip() or remote_project_dir
            else:
                discovered_targets = _discover_remote_deployments(
                    ssh=ssh,
                    docker_command=docker_command,
                    deploy_root=deploy_root,
                )
                if not discovered_targets:
                    raise ValueError(
                        "Provide container_name, app_name, or remote_project_dir to remove a deployed project, "
                        "set remove_all=true to remove all managed deployments, or deploy a project first so the latest deployment can be inferred."
                    )
                if len(discovered_targets) > 1:
                    available = ", ".join(target["container_name"] for target in discovered_targets)
                    raise ValueError(
                        "Multiple deployed projects were found on the remote host. "
                        f"Pass container_name/app_name/remote_project_dir, or set remove_all=true. Available containers: {available}"
                    )
                discovered = discovered_targets[0]
                container_name = discovered["container_name"]
                remote_project_dir = discovered["remote_project_dir"]

        resolved_container_name, resolved_image_name, resolved_remote_project_dir = _resolve_deployment_targets(
            deploy_root=deploy_root,
            container_name=container_name,
            app_name=app_name,
            remote_project_dir=remote_project_dir,
        )

        removed_container = _remove_remote_container(ssh, docker_command, resolved_container_name)
        removed_image = False
        if remove_image:
            removed_image = _remove_remote_image(ssh, docker_command, resolved_image_name)
        removed_project_dir = _remove_remote_project_dir(ssh, resolved_remote_project_dir, deploy_root)
        if not any([removed_container, removed_image, removed_project_dir]):
            raise ValueError(
                f"No deployed project matched container '{resolved_container_name}' or directory '{resolved_remote_project_dir}'."
            )
        _forget_deployment(
            container_name=resolved_container_name if removed_container or removed_image else None,
            remote_project_dir=resolved_remote_project_dir if removed_project_dir else None,
        )
        return {
            "removed": True,
            "confirmed": True,
            "container_name": resolved_container_name,
            "image_name": resolved_image_name,
            "remote_project_dir": resolved_remote_project_dir,
            "removed_container": removed_container,
            "removed_image": removed_image,
            "removed_project_dir": removed_project_dir,
        }
    finally:
        ssh.close()


def _discover_remote_deployments(
    *,
    ssh: paramiko.SSHClient,
    docker_command: str,
    deploy_root: PurePosixPath,
) -> list[dict[str, str]]:
    prefix = "mcp-deploy-"
    script = f"""
set -euo pipefail
DEPLOY_ROOT={shlex.quote(deploy_root.as_posix())}
echo "__CONTAINERS__"
{docker_command} ps -a --format '{{{{.Names}}}}' 2>/dev/null || true
echo "__DIRS__"
if [ -d "$DEPLOY_ROOT" ]; then
  find "$DEPLOY_ROOT" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | sort
fi
"""
    _, stdout, _ = _run_remote(ssh, script, check=False)
    section = ""
    container_names: set[str] = set()
    dir_slugs: set[str] = set()

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line == "__CONTAINERS__":
            section = "containers"
            continue
        if line == "__DIRS__":
            section = "dirs"
            continue
        if section == "containers" and line.startswith(prefix):
            container_names.add(line)
        elif section == "dirs":
            dir_slugs.add(line)

    discovered: dict[str, dict[str, str]] = {}
    for container in sorted(container_names):
        slug = container[len(prefix):]
        discovered[slug] = {
            "container_name": container,
            "image_name": container,
            "remote_project_dir": str(deploy_root / slug),
        }
    for slug in sorted(dir_slugs):
        if not slug:
            continue
        discovered.setdefault(
            slug,
            {
                "container_name": _trim_name(f"{prefix}{slug}"),
                "image_name": _trim_name(f"{prefix}{slug}"),
                "remote_project_dir": str(deploy_root / slug),
            },
        )
    return [discovered[key] for key in sorted(discovered)]


def _sanitize_github_token(raw_token: Any) -> str:
    token = str(raw_token or "").strip()
    if len(token) >= 2 and ((token[0] == '"' and token[-1] == '"') or (token[0] == "'" and token[-1] == "'")):
        token = token[1:-1].strip()
    return token


def _normalize_github_repo_url(repo_url: str) -> str:
    normalized = repo_url.strip()
    if not normalized:
        raise ValueError("github_repo_url is required.")
    if normalized.startswith("https://github.com/"):
        return normalized.removesuffix(".git")

    shorthand = normalized.strip("/")
    parts = [part for part in shorthand.split("/") if part]
    if len(parts) == 2:
        return f"https://github.com/{parts[0]}/{parts[1].removesuffix('.git')}"

    raise ValueError(
        "github_repo_url must be a valid GitHub repo URL like https://github.com/<owner>/<repo> or <owner>/<repo>."
    )


def _parse_github_repo(repo_url: str) -> tuple[str, str]:
    parsed = urlparse(repo_url)
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        raise ValueError(
            "github_repo_url must be a valid GitHub repo URL like https://github.com/<owner>/<repo> or <owner>/<repo>."
        )

    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) != 2:
        raise ValueError("github_repo_url must include owner and repository name.")
    return parts[0], parts[1].removesuffix(".git")


def _normalize_domain(domain: str) -> str:
    normalized = domain.strip().lower()
    if not normalized:
        raise ValueError("domain is required.")
    if "://" in normalized:
        parsed = urlparse(normalized)
        normalized = parsed.netloc or parsed.path
    normalized = normalized.strip("/").strip(".")
    if not normalized:
        raise ValueError("domain is required.")
    if "/" in normalized:
        raise ValueError("domain must not contain a path.")
    parts = [part.strip() for part in normalized.split(".") if part.strip()]
    if not parts:
        raise ValueError("domain is required.")

    normalized_parts = [_normalize_domain_label(part) for part in parts]
    return ".".join(normalized_parts)


def _normalize_domain_label(label: str) -> str:
    cleaned = re.sub(r"[^a-z0-9-]+", "-", label.lower())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    if not cleaned:
        raise ValueError("domain contains an empty or invalid label.")
    if len(cleaned) > 63:
        cleaned = cleaned[:63].strip("-")
    if not cleaned:
        raise ValueError("domain contains an invalid label.")
    return cleaned


def _extract_zone_domain(domain: str) -> str:
    """Extract the registrable root (zone) domain from a hostname.

    Examples:
      - ``myapp.anervea.live``  → ``anervea.live``
      - ``anervea.live``        → ``anervea.live``
      - ``a.b.anervea.live``    → ``anervea.live``

    Falls back to the full domain when it has fewer than two labels.
    """
    parts = domain.split(".")
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return domain


def _resolve_dns_target_ip(value: str) -> str:
    candidate = value.strip()
    if not candidate:
        raise ValueError("dns_target_ip could not be resolved.")
    try:
        socket.inet_aton(candidate)
        return candidate
    except OSError:
        pass
    try:
        resolved = sorted(set(socket.gethostbyname_ex(candidate)[2]))
    except OSError as exc:
        raise ValueError(
            f"dns_target_ip or deploy_ssh_host must resolve to an IPv4 address, but '{candidate}' could not be resolved."
        ) from exc
    if not resolved:
        raise ValueError(
            f"dns_target_ip or deploy_ssh_host must resolve to an IPv4 address, but '{candidate}' returned no IPv4 records."
        )
    return resolved[0]


def _normalize_docs_path(docs_path: str) -> str:
    value = (docs_path or "/docs").strip()
    if not value.startswith("/"):
        value = f"/{value}"
    return value.rstrip("/") or "/"


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "fastapi-app"


def _trim_name(value: str, max_length: int = 63) -> str:
    trimmed = value[:max_length].rstrip("-")
    return trimmed or value[:max_length]


def _normalize_shell_command(command: str) -> str:
    raw_command = command.strip() or "docker"
    shell_metacharacters = ("$(", "`", "|", ">", "<", ";", "&&", "||")
    if any(token in raw_command for token in shell_metacharacters):
        raise ValueError(
            "deploy_docker_command must be a plain command prefix such as 'docker', 'sudo docker', "
            "or 'podman'. Shell expressions, pipes, redirects, and command substitution are not supported."
        )
    parts = shlex.split(raw_command)
    if not parts:
        parts = ["docker"]
    blocked_subcommands = {"run", "build", "compose", "ps", "exec"}
    if len(parts) > 1 and parts[-1] in blocked_subcommands:
        raise ValueError(
            "deploy_docker_command should contain only the Docker executable prefix, for example 'docker', "
            "'sudo docker', or 'podman', not a full docker subcommand."
        )
    return " ".join(shlex.quote(part) for part in parts)


def _resolve_deployment_targets(
    *,
    deploy_root: PurePosixPath,
    container_name: str | None,
    app_name: str | None,
    remote_project_dir: str | None,
) -> tuple[str, str, str]:
    resolved_container_name = container_name.strip() if isinstance(container_name, str) and container_name.strip() else None
    resolved_remote_project_dir = remote_project_dir.strip() if isinstance(remote_project_dir, str) and remote_project_dir.strip() else None

    if not resolved_container_name:
        if isinstance(app_name, str) and app_name.strip():
            slug = _slugify(app_name)
            resolved_container_name = _trim_name(f"mcp-deploy-{slug}")
        elif resolved_remote_project_dir:
            slug = PurePosixPath(resolved_remote_project_dir).name
            resolved_container_name = _trim_name(f"mcp-deploy-{slug}")
        else:
            raise ValueError("Provide container_name, app_name, or remote_project_dir to remove a deployed project.")

    if not resolved_remote_project_dir:
        prefix = "mcp-deploy-"
        slug = resolved_container_name[len(prefix):] if resolved_container_name.startswith(prefix) else _slugify(resolved_container_name)
        resolved_remote_project_dir = str(deploy_root / slug)

    normalized_remote_project_dir = _normalize_remote_project_dir(resolved_remote_project_dir, deploy_root)
    resolved_image_name = resolved_container_name
    return resolved_container_name, resolved_image_name, normalized_remote_project_dir


def _normalize_remote_project_dir(remote_project_dir: str, deploy_root: PurePosixPath) -> str:
    target = PurePosixPath(remote_project_dir.strip())
    if not target.is_absolute():
        target = deploy_root / target
    root_parts = deploy_root.parts
    target_parts = target.parts
    if tuple(target_parts[: len(root_parts)]) != tuple(root_parts):
        raise ValueError(f"remote_project_dir must stay within {deploy_root.as_posix()}.")
    if target == deploy_root:
        raise ValueError("Refusing to remove the entire deployment root directory.")
    return target.as_posix()


def _install_reverse_proxy_dependencies(ssh: paramiko.SSHClient, *, enable_https: bool) -> None:
    packages = ["curl", "nginx"]
    if enable_https:
        packages.extend(["certbot", "python3-certbot-nginx"])
    package_list = " ".join(packages)
    binaries = ["curl", "nginx"]
    if enable_https:
        binaries.append("certbot")
    binary_checks = "\n".join(
        f"if ! command -v {shlex.quote(binary)} >/dev/null 2>&1; then missing=1; fi" for binary in binaries
    )
    script = f"""
set -euo pipefail
missing=0
{binary_checks}
if [ "$missing" -eq 1 ]; then
  sudo apt-get update
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y {package_list}
fi
sudo mkdir -p /var/www/certbot
"""
    _run_remote(ssh, script)


def _render_nginx_site(*, domain: str, proxy_port: int) -> str:
    return "\n".join(
        [
            "server {",
            "    listen 80;",
            "    listen [::]:80;",
            f"    server_name {domain};",
            "",
            "    client_max_body_size 25m;",
            "",
            "    location /.well-known/acme-challenge/ {",
            "        root /var/www/certbot;",
            "    }",
            "",
            "    location / {",
            f"        proxy_pass http://127.0.0.1:{proxy_port};",
            "        proxy_http_version 1.1;",
            "        proxy_set_header Host $host;",
            "        proxy_set_header X-Real-IP $remote_addr;",
            "        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
            "        proxy_set_header X-Forwarded-Proto $scheme;",
            "        proxy_set_header Upgrade $http_upgrade;",
            "        proxy_set_header Connection \"upgrade\";",
            "        proxy_read_timeout 120s;",
            "    }",
            "}",
            "",
        ]
    )


def _write_nginx_site(ssh: paramiko.SSHClient, *, site_name: str, nginx_config: str, proxy_port: int, domain: str) -> None:
    encoded_config = base64.b64encode(nginx_config.encode("utf-8")).decode("ascii")
    # PORT-CONFLICT FIX: Before writing the new config, scan all existing mcp-domain-* nginx
    # configs for any that proxy to the same port for a DIFFERENT domain. Those are stale
    # configs from old mappings (e.g. tictactoe.anervea.live -> :8600 from a previous deploy).
    # Leaving them in sites-enabled causes nginx to serve the wrong app under the old domain
    # when both domains proxy to the same backend port. Remove stale configs proactively.
    script = f"""
set -euo pipefail
# --- Step 1: Clean up conflicting mcp-domain-* configs for the same port ---
SITE_NAME={shlex.quote(site_name)}
PROXY_PORT={shlex.quote(str(proxy_port))}
DOMAIN={shlex.quote(domain)}
for conf in /etc/nginx/sites-enabled/mcp-domain-*; do
    [ -e "$conf" ] || continue
    base=$(basename "$conf")
    # Skip the site we are about to create
    [ "$base" = "$SITE_NAME" ] && continue
    # If this config proxies to the same port for a different domain, unlink it
    if grep -q "proxy_pass http://127.0.0.1:${{PROXY_PORT}};" "$conf" 2>/dev/null; then
        echo "[map_domain] Removing stale conflicting nginx config: $base (also proxied to :$PROXY_PORT)" >&2
        sudo rm -f "$conf"
    fi
done
# --- Step 2: Write and enable the new config ---
tmp_file=/tmp/${{SITE_NAME}}.conf
printf '%s' {shlex.quote(encoded_config)} | base64 -d > "$tmp_file"
sudo mv "$tmp_file" /etc/nginx/sites-available/${{SITE_NAME}}
sudo ln -sfn /etc/nginx/sites-available/${{SITE_NAME}} /etc/nginx/sites-enabled/${{SITE_NAME}}
sudo rm -f /etc/nginx/sites-enabled/default
"""
    _run_remote(ssh, script)


def _reload_nginx(ssh: paramiko.SSHClient) -> None:
    # BUG 6 FIX: run nginx -t and reload as separate commands so a warning on -t
    # stderr doesn't short-circuit the reload via the && operator.
    _run_remote(ssh, "sudo nginx -t 2>&1")
    _run_remote(ssh, "sudo systemctl reload nginx")


def _wait_for_local_proxy(ssh: paramiko.SSHClient, *, domain: str, proxy_port: int) -> None:
    # BUG 5 FIX: sleep briefly before probing so nginx workers finish reloading config.
    script = f"""
python3 - <<'PY'
import time
import urllib.request
import urllib.error

# Give nginx workers time to fully reload the new site config.
time.sleep(3)

url = 'http://127.0.0.1/'
headers = {{'Host': '{domain}'}}
for attempt in range(30):
    try:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=5) as response:
            if response.status < 500:
                raise SystemExit(0)
    except urllib.error.HTTPError as exc:
        if exc.code < 500:
            raise SystemExit(0)
    except Exception:
        pass
    time.sleep(2)
raise SystemExit(1)
PY
"""
    exit_code, _, error_text = _run_remote(ssh, script, check=False)
    if exit_code != 0:
        raise RuntimeError(error_text or f"Nginx did not proxy traffic to port {proxy_port} in time.")


def _wait_for_direct_http_service(ssh: paramiko.SSHClient, *, port: int) -> bool:
    script = f"""
python3 - <<'PY'
import time
import urllib.error
import urllib.request

urls = [
    "http://127.0.0.1:{port}/health",
    "http://127.0.0.1:{port}/docs",
    "http://127.0.0.1:{port}/openapi.json",
    "http://127.0.0.1:{port}/",
]
for _ in range(25):
    for url in urls:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                if response.status < 500:
                    raise SystemExit(0)
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                raise SystemExit(0)
        except Exception:
            pass
    time.sleep(2)
raise SystemExit(1)
PY
"""
    exit_code, _, _ = _run_remote(ssh, script, check=False)
    return exit_code == 0


def _obtain_tls_certificate(ssh: paramiko.SSHClient, *, domain: str, email: str) -> None:
    # BUG 2 FIX:
    #   --keep-until-expiring  : skip re-issuance when a valid cert already exists
    #                            (prevents Let's Encrypt rate-limit errors on re-runs)
    #   --preferred-challenges http : use HTTP-01 challenge (more reliable; avoids
    #                            TLS-ALPN-01 failures when port 443 is briefly busy)
    script = f"""
set -euo pipefail
sudo certbot --nginx --non-interactive --agree-tos --redirect \\
  --keep-until-expiring --preferred-challenges http \\
  -m {shlex.quote(email)} -d {shlex.quote(domain)}
"""
    _run_remote(ssh, script)


def _verify_https_externally(*, domain: str, docs_path: str, timeout: float = 30.0) -> bool:
    """
    EXTERNAL HTTPS FALLBACK: Make a real HTTPS request from the MCP backend to the domain,
    as the internet would see it. This catches the false-negative case where the SSH curl
    probe (which uses --resolve to test via loopback) times out, but the domain is actually
    live and reachable publicly. Returns True if the domain responds with any HTTP status
    in the 1xx-4xx range (i.e., is alive), False if unreachable or 5xx.
    """
    import time

    candidate_paths = [docs_path, "/", "/health", "/openapi.json"]
    normalized: list[str] = []
    for p in candidate_paths:
        path = (p or "/").strip() or "/"
        if not path.startswith("/"):
            path = f"/{path}"
        if path not in normalized:
            normalized.append(path)

    deadline = time.monotonic() + timeout
    # httpx with verify=False so a freshly-issued cert that hasn't propagated to all
    # CAs is still accepted (same as curl -k).
    for _ in range(6):
        for path in normalized:
            url = f"https://{domain}{path}"
            try:
                with httpx.Client(verify=False, timeout=8.0, follow_redirects=True) as client:
                    resp = client.get(url)
                if 100 <= resp.status_code < 500:
                    return True
            except Exception:
                pass
        if time.monotonic() >= deadline:
            break
        time.sleep(5)
    return False


def _wait_for_public_proxy(ssh: paramiko.SSHClient, *, domain: str, docs_path: str, https: bool) -> None:
    # BUG 1 FIX:
    #   - Follow redirects with -L so HTTP→HTTPS 301 redirects are handled.
    #   - Use 90 retries (3 min) with 3 s sleep to give certbot+nginx time to bind port 443.
    #   - Accept any 1xx-4xx response as "alive" (5xx = not ready; 000 = conn refused).
    #   - status 000 (connection refused) is treated as not-ready and retried.
    scheme = "https" if https else "http"
    port = 443 if https else 80
    candidate_paths = [docs_path, "/", "/health", "/openapi.json"]
    normalized_paths: list[str] = []
    for value in candidate_paths:
        path_value = (value or "/").strip() or "/"
        if not path_value.startswith("/"):
            path_value = f"/{path_value}"
        if path_value not in normalized_paths:
            normalized_paths.append(path_value)
    path_list_literal = " ".join(shlex.quote(path) for path in normalized_paths)
    script = f"""
set -euo pipefail
paths=({path_list_literal})
last_status=""
last_path=""
for _ in $(seq 1 90); do
  for path in "${{paths[@]}}"; do
    status=$(curl -k -L -sS -o /dev/null -w "%{{http_code}}" \\
      --max-time 8 \\
      --resolve {shlex.quote(domain)}:{port}:127.0.0.1 \\
      "{scheme}://{domain}$path" 2>/dev/null || echo "")
    if [ -z "$status" ] || [ "$status" = "000" ]; then
      true  # connection refused — keep waiting
    else
      last_status="$status"
      last_path="$path"
      # Any non-5xx response means the endpoint is alive
      if [ "$status" -ge 100 ] && [ "$status" -lt 500 ]; then
        exit 0
      fi
    fi
  done
  sleep 3
done
if [ -n "$last_status" ]; then
  echo "Last HTTP status from {scheme.upper()}://{domain}$last_path was $last_status." >&2
fi
exit 1
"""
    exit_code, _, error_text = _run_remote(ssh, script, check=False)
    if exit_code != 0:
        attempted_paths = ", ".join(normalized_paths)
        raise RuntimeError(
            error_text
            or f"{scheme.upper()} endpoint for {domain} did not become reachable in time. Tried {attempted_paths}."
        )


def _collect_https_debug_snapshot(ssh: paramiko.SSHClient, *, domain: str) -> str:
    # BUG 7 FIX: put certbot output FIRST so it's not truncated; keep tail of output.
    script = f"""
set +e
echo "[certbot]"
sudo certbot certificates -d {shlex.quote(domain)} 2>&1 || sudo certbot certificates 2>&1
echo
echo "[nginx-test]"
sudo nginx -t 2>&1
echo
echo "[listeners]"
sudo ss -ltn '( sport = :80 or sport = :443 )' 2>&1 || ss -ltn 2>&1
echo
echo "[nginx-site]"
sudo cat /etc/nginx/sites-enabled/mcp-domain-* 2>&1 || true
"""
    _, stdout, stderr = _run_remote(ssh, script, check=False)
    detail = "\n".join(part for part in [stdout.strip(), stderr.strip()] if part).strip()
    # BUG 7 FIX: keep the LAST 4000 chars so certbot output (placed first) isn't truncated.
    return detail[-4000:] if len(detail) > 4000 else detail


def _collect_local_proxy_debug_snapshot(
    ssh: paramiko.SSHClient,
    *,
    domain: str,
    proxy_port: int,
    container_name: str | None,
    docker_command: str,
) -> str:
    container_logs = ""
    if container_name:
        container_logs = f"""
echo
echo "[container-logs]"
{docker_command} logs --tail 60 {shlex.quote(container_name)} 2>&1 || true
"""
    script = f"""
set +e
echo "[nginx-test]"
sudo nginx -t 2>&1
echo
echo "[proxy-http]"
curl -sS -D - -o /dev/null -H "Host: {domain}" http://127.0.0.1/ 2>&1 || true
echo
echo "[backend-http]"
for path in /health /docs /openapi.json /; do
  echo ">> $path"
  curl -sS -D - -o /dev/null http://127.0.0.1:{proxy_port}$path 2>&1 || true
done
echo
echo "[listeners]"
sudo ss -ltn '( sport = :80 )' 2>&1 || ss -ltn 2>&1
{container_logs}
"""
    _, stdout, stderr = _run_remote(ssh, script, check=False)
    detail = "\n".join(part for part in [stdout.strip(), stderr.strip()] if part).strip()
    return detail[-4000:] if len(detail) > 4000 else detail


def _remove_remote_container(ssh: paramiko.SSHClient, docker_command: str, container_name: str) -> bool:
    script = f"""
set -e
if {docker_command} inspect {shlex.quote(container_name)} >/dev/null 2>&1; then
  {docker_command} rm -f {shlex.quote(container_name)} >/dev/null 2>&1 || true
  exit 0
fi
exit 10
"""
    exit_code, _, _ = _run_remote(ssh, script, check=False)
    return exit_code == 0


def _remove_remote_image(ssh: paramiko.SSHClient, docker_command: str, image_name: str) -> bool:
    script = f"""
set -e
if {docker_command} image inspect {shlex.quote(image_name)} >/dev/null 2>&1; then
  {docker_command} rmi -f {shlex.quote(image_name)} >/dev/null 2>&1 || true
  exit 0
fi
exit 10
"""
    exit_code, _, _ = _run_remote(ssh, script, check=False)
    return exit_code == 0


def _remove_remote_project_dir(ssh: paramiko.SSHClient, remote_project_dir: str, deploy_root: PurePosixPath) -> bool:
    normalized_target = _normalize_remote_project_dir(remote_project_dir, deploy_root)
    script = f"""
set -e
TARGET_DIR={shlex.quote(normalized_target)}
if [ -d "$TARGET_DIR" ]; then
  rm -rf "$TARGET_DIR"
  exit 0
fi
exit 10
"""
    exit_code, _, _ = _run_remote(ssh, script, check=False)
    return exit_code == 0


def _resolve_via_google_dns(domain: str) -> list[str]:
    """Query 8.8.8.8:53 directly for an A record, bypassing local resolver cache."""
    import struct
    try:
        # Build minimal DNS A-query packet
        txn_id = b"\xab\xcd"
        flags = b"\x01\x00"  # standard query, recursion desired
        qdcount = b"\x00\x01"
        dns_query = txn_id + flags + qdcount + b"\x00\x00\x00\x00\x00\x00"
        for label in domain.split("."):
            encoded = label.encode("ascii")
            dns_query += bytes([len(encoded)]) + encoded
        dns_query += b"\x00"      # end of QNAME
        dns_query += b"\x00\x01"  # QTYPE A
        dns_query += b"\x00\x01"  # QCLASS IN
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(5)
            sock.sendto(dns_query, ("8.8.8.8", 53))
            data, _ = sock.recvfrom(512)
        # Parse answer count from bytes 6–7
        ancount = struct.unpack("!H", data[6:8])[0]
        if ancount == 0:
            return []
        # Walk past the header (12 bytes) and the question section to answers
        idx = 12
        # skip QNAME
        while idx < len(data):
            length = data[idx]
            idx += 1
            if length == 0:
                break
            if length & 0xC0 == 0xC0:  # pointer
                idx += 1
                break
            idx += length
        idx += 4  # skip QTYPE + QCLASS
        ips: list[str] = []
        for _ in range(ancount):
            if idx + 12 > len(data):
                break
            # skip NAME (2 bytes if pointer)
            if data[idx] & 0xC0 == 0xC0:
                idx += 2
            else:
                while idx < len(data) and data[idx] != 0:
                    idx += data[idx] + 1
                idx += 1
            rtype = struct.unpack("!H", data[idx:idx+2])[0]
            rdlength = struct.unpack("!H", data[idx+8:idx+10])[0]
            idx += 10
            if rtype == 1 and rdlength == 4:  # A record
                ips.append(".".join(str(b) for b in data[idx:idx+4]))
            idx += rdlength
        return sorted(set(ips))
    except Exception:
        return []


def _wait_for_dns_propagation(
    domain: str,
    target_ip: str,
    *,
    max_wait_seconds: int = 180,
    poll_interval: int = 10,
) -> dict[str, Any]:
    """
    Poll DNS until the domain resolves to target_ip or max_wait_seconds elapses.
    BUG 3 FIX: checks BOTH the local system resolver AND Google's 8.8.8.8 to avoid
    false positives from a locally-cached stale record and to better reflect what
    Let's Encrypt's servers will see.
    """
    import time

    deadline = time.monotonic() + max_wait_seconds
    attempts = 0
    last_resolved: list[str] = []

    while True:
        attempts += 1
        # Check local resolver
        try:
            local_resolved = sorted(set(socket.gethostbyname_ex(domain)[2]))
        except OSError:
            local_resolved = []
        # Also check Google public DNS to bypass local ISP cache
        google_resolved = _resolve_via_google_dns(domain)
        # Merge: if either resolver sees the target IP, accept it.
        combined = sorted(set(local_resolved) | set(google_resolved))
        last_resolved = combined if combined else local_resolved

        matches = target_ip in last_resolved
        if matches:
            return {
                "checked": True,
                "resolved_ips": last_resolved,
                "target_ip": target_ip,
                "matches_target": True,
                "propagation_attempts": attempts,
                "warnings": [],
            }

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break

        time.sleep(min(poll_interval, remaining))

    warnings = [
        f"DNS for {domain} resolves to {last_resolved or '(unresolvable)'} after {attempts} attempts "
        f"({max_wait_seconds}s wait) — expected {target_ip}. "
        "Certbot SSL challenge will be skipped until DNS propagates. "
        "Re-run map_domain after DNS update takes effect to enable HTTPS automatically."
    ]
    return {
        "checked": True,
        "resolved_ips": last_resolved,
        "target_ip": target_ip,
        "matches_target": False,
        "propagation_attempts": attempts,
        "warnings": warnings,
    }


def _check_dns_alignment(domain: str, target_ip: str) -> dict[str, Any]:
    try:
        resolved_ips = sorted(set(socket.gethostbyname_ex(domain)[2]))
    except OSError:
        resolved_ips = []
    matches = target_ip in resolved_ips
    warnings: list[str] = []
    if not matches:
        warnings.append(
            f"DNS for {domain} does not currently resolve to {target_ip}. Update your Hostinger A record if HTTPS validation fails."
        )
    return {
        "checked": True,
        "resolved_ips": resolved_ips,
        "target_ip": target_ip,
        "matches_target": matches,
        "warnings": warnings,
    }


def _hostinger_headers(api_token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _relative_record_name(domain: str, zone_domain: str) -> str:
    if domain == zone_domain:
        return "@"
    suffix = f".{zone_domain}"
    if not domain.endswith(suffix):
        raise ValueError("domain must match hostinger_zone_domain or be a subdomain of it.")
    return domain[: -len(suffix)]


def _build_hostinger_dns_request(
    *,
    domain: str,
    zone_domain: str,
    target_ip: str,
    include_www_alias: bool,
) -> dict[str, Any]:
    record_name = _relative_record_name(domain, zone_domain)
    zone = [
        {
            "name": record_name,
            "records": [{"content": target_ip}],
            "ttl": 300,
            "type": "A",
        }
    ]
    if include_www_alias and record_name == "@":
        zone.append(
            {
                "name": "www",
                "records": [{"content": domain}],
                "ttl": 300,
                "type": "CNAME",
            }
        )
    # Replace stale records with the same name/type so remaps reliably point to the current deployment.
    return {"overwrite": True, "zone": zone}


def _sync_hostinger_dns(
    *,
    domain: str,
    zone_domain: str,
    target_ip: str,
    api_token: str,
    include_www_alias: bool,
) -> dict[str, Any]:
    settings = get_settings()
    payload = _build_hostinger_dns_request(
        domain=domain,
        zone_domain=zone_domain,
        target_ip=target_ip,
        include_www_alias=include_www_alias,
    )
    base_url = settings.hostinger_api_base_url.rstrip("/")
    headers = _hostinger_headers(api_token)

    with httpx.Client(timeout=30.0, headers=headers) as client:
        # First validate the zone exists and is accessible
        check_response = client.get(f"{base_url}/api/dns/v1/zones/{zone_domain}")
        if check_response.status_code == 404:
            return {
                "checked": True,
                "updated": False,
                "zone_domain": zone_domain,
                "skipped_reason": (
                    f"Zone '{zone_domain}' not found in Hostinger (HTTP 404). "
                    "Ensure hostinger_zone_domain exactly matches your domain in hPanel "
                    "(e.g. 'anervera.live' not 'anervea.ai') and the API token belongs to the same account."
                ),
            }
        if check_response.status_code == 401:
            return {
                "checked": False,
                "updated": False,
                "zone_domain": zone_domain,
                "skipped_reason": (
                    "Hostinger API token is invalid or expired (HTTP 401). "
                    "Regenerate a token from hPanel → API Access with DNS/zone permissions."
                ),
            }
        if check_response.status_code not in (200, 201):
            return {
                "checked": False,
                "updated": False,
                "zone_domain": zone_domain,
                "skipped_reason": (
                    f"Hostinger zone check failed: HTTP {check_response.status_code} — {check_response.text[:500]}"
                ),
            }

        # Zone exists — validate payload then apply update
        validate_response = client.post(f"{base_url}/api/dns/v1/zones/{zone_domain}/validate", json=payload)
        if validate_response.status_code not in (200, 201):
            return {
                "checked": True,
                "updated": False,
                "zone_domain": zone_domain,
                "skipped_reason": (
                    f"Hostinger DNS validation rejected payload: HTTP {validate_response.status_code} "
                    f"— {validate_response.text[:500]}"
                ),
            }

        update_response = client.put(f"{base_url}/api/dns/v1/zones/{zone_domain}", json=payload)
        if update_response.status_code not in (200, 201):
            raise RuntimeError(
                f"Hostinger DNS update failed: {update_response.status_code} {update_response.text[:1000]}"
            )

    return {
        "checked": True,
        "updated": True,
        "zone_domain": zone_domain,
        "payload": payload,
        "skipped_reason": None,
    }


def _connect_ssh(
    *,
    host: str,
    port: int,
    username: str,
    key_path: str,
    private_key: str,
) -> paramiko.SSHClient:
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    resolved_key_path = _resolve_ssh_key_path(key_path)
    if resolved_key_path:
        client.connect(
            hostname=host,
            port=port,
            username=username,
            key_filename=resolved_key_path,
            look_for_keys=False,
            allow_agent=False,
            timeout=20,
        )
        return client

    pkey = _load_private_key(private_key)
    if pkey is None:
        raise ValueError(
            "SSH key is not configured. Set DEPLOY_SSH_KEY_PATH or DEPLOY_SSH_PRIVATE_KEY in the backend runtime "
            "environment (not only in .env.example), or mount mcp_automation.pem into the app."
        )

    client.connect(
        hostname=host,
        port=port,
        username=username,
        pkey=pkey,
        look_for_keys=False,
        allow_agent=False,
        timeout=20,
    )
    return client


def _resolve_ssh_key_path(configured_path: str) -> str:
    candidates: list[Path] = []
    if configured_path.strip():
        candidate = Path(configured_path.strip())
        candidates.append(candidate if candidate.is_absolute() else (BASE_DIR / candidate))
    candidates.append(BASE_DIR / "mcp_automation.pem")
    candidates.append(BASE_DIR / "mcp_automation.txt")

    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return ""


def _load_private_key(private_key: str) -> paramiko.PKey | None:
    key_text = private_key.strip().replace("\\n", "\n")
    if not key_text:
        return None

    key_classes = tuple(
        key_class
        for key_class in (
            getattr(paramiko, "RSAKey", None),
            getattr(paramiko, "Ed25519Key", None),
            getattr(paramiko, "ECDSAKey", None),
            getattr(paramiko, "DSSKey", None),
        )
        if key_class is not None
    )
    for key_class in key_classes:
        try:
            return key_class.from_private_key(io.StringIO(key_text))
        except paramiko.SSHException:
            continue
    raise ValueError("DEPLOY_SSH_PRIVATE_KEY could not be parsed as a supported private key.")


def _run_remote(ssh: paramiko.SSHClient, script: str, *, check: bool = True) -> tuple[int, str, str]:
    command = f"bash -lc {shlex.quote(script)}"
    _, stdout, stderr = ssh.exec_command(command, timeout=900)
    exit_code = stdout.channel.recv_exit_status()
    out_text = stdout.read().decode("utf-8", errors="replace").strip()
    err_text = stderr.read().decode("utf-8", errors="replace").strip()
    if check and exit_code != 0:
        detail = err_text or out_text or f"remote command failed with exit code {exit_code}"
        raise RuntimeError(detail)
    return exit_code, out_text, err_text


def _sync_repo_on_remote(
    *,
    ssh: paramiko.SSHClient,
    repo_url: str,
    branch: str,
    remote_project_dir: str,
    github_token: str,
) -> None:
    remote_dir = PurePosixPath(remote_project_dir)
    base_dir = remote_dir.parent.as_posix()
    auth_exports, auth_unset = _git_auth_snippets(_sanitize_github_token(github_token))
    script = f"""
set -euo pipefail
REPO_URL={shlex.quote(repo_url)}
BRANCH={shlex.quote(branch)}
BASE_DIR={shlex.quote(base_dir)}
REPO_DIR={shlex.quote(remote_project_dir)}
mkdir -p "$BASE_DIR"
if [ -d "$REPO_DIR/.git" ]; then
  git -C "$REPO_DIR" remote set-url origin "$REPO_URL"
  {auth_exports}
  git -C "$REPO_DIR" fetch --depth 1 origin "$BRANCH"
  git -C "$REPO_DIR" checkout -B "$BRANCH" "origin/$BRANCH"
  git -C "$REPO_DIR" reset --hard "origin/$BRANCH"
  git -C "$REPO_DIR" clean -fdx
  {auth_unset}
else
  rm -rf "$REPO_DIR"
  {auth_exports}
  git clone --depth 1 --branch "$BRANCH" "$REPO_URL" "$REPO_DIR"
  {auth_unset}
fi
git -C "$REPO_DIR" remote set-url origin "$REPO_URL"
"""
    _run_remote(ssh, script)


def _git_auth_snippets(token: str) -> tuple[str, str]:
    if not token:
        return ":", ":"

    basic_auth = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
    auth_header = f"AUTHORIZATION: basic {basic_auth}"
    exports = "\n".join(
        [
            "export GIT_CONFIG_COUNT=1",
            "export GIT_CONFIG_KEY_0=http.https://github.com/.extraheader",
            f"export GIT_CONFIG_VALUE_0={shlex.quote(auth_header)}",
        ]
    )
    unsets = "unset GIT_CONFIG_COUNT GIT_CONFIG_KEY_0 GIT_CONFIG_VALUE_0"
    return exports, unsets


def _remote_exists(sftp: paramiko.SFTPClient, path: str) -> bool:
    try:
        sftp.stat(path)
        return True
    except OSError:
        return False


def _directory_entries(sftp: paramiko.SFTPClient, directory: str) -> list[paramiko.SFTPAttributes]:
    try:
        return list(sftp.listdir_attr(directory))
    except OSError:
        return []


def _directory_has_project_markers(sftp: paramiko.SFTPClient, directory: str) -> bool:
    for marker in PROJECT_WRAPPER_MARKER_FILES:
        if _remote_exists(sftp, str(PurePosixPath(directory) / marker)):
            return True

    for marker in PROJECT_WRAPPER_MARKER_DIRS:
        marker_path = str(PurePosixPath(directory) / marker)
        try:
            stat_result = sftp.stat(marker_path)
        except OSError:
            continue
        if stat.S_ISDIR(stat_result.st_mode):
            return True

    if _remote_exists(sftp, str(PurePosixPath(directory) / "backend" / "main.py")):
        return True
    if _remote_exists(sftp, str(PurePosixPath(directory) / "frontend" / "package.json")):
        return True
    if _remote_exists(sftp, str(PurePosixPath(directory) / "frontend" / "index.html")):
        return True
    return False


def _resolve_effective_project_dir(sftp: paramiko.SFTPClient, remote_project_dir: str) -> str:
    current_dir = PurePosixPath(remote_project_dir)
    for _ in range(3):
        current_path = current_dir.as_posix()
        if _directory_has_project_markers(sftp, current_path):
            return current_path

        entries = _directory_entries(sftp, current_path)
        child_dirs = [
            entry.filename
            for entry in entries
            if entry.filename
            and not entry.filename.startswith(".")
            and stat.S_ISDIR(entry.st_mode)
            and entry.filename not in SKIP_DIRS
        ]
        non_noise_files = [
            entry.filename
            for entry in entries
            if entry.filename
            and not entry.filename.startswith(".")
            and not stat.S_ISDIR(entry.st_mode)
            and entry.filename.lower() not in PROJECT_WRAPPER_NOISE_FILES
        ]
        if len(child_dirs) != 1 or non_noise_files:
            return current_path

        wrapper_name = child_dirs[0]
        if wrapper_name.lower() in PROJECT_WRAPPER_MARKER_DIRS:
            return current_path

        candidate_dir = current_dir / wrapper_name
        if not _directory_has_project_markers(sftp, candidate_dir.as_posix()):
            return current_path
        current_dir = candidate_dir

    return current_dir.as_posix()


def _detect_fastapi_module(sftp: paramiko.SFTPClient, remote_project_dir: str) -> str:
    candidates = _collect_fastapi_module_candidates(sftp, remote_project_dir)
    if candidates:
        return candidates[0]

    available_py = _iter_remote_python_files(sftp, remote_project_dir)
    sample_files = ", ".join(str(PurePosixPath(path).relative_to(PurePosixPath(remote_project_dir))) for path in available_py[:8])
    raise ValueError(
        "Could not detect a FastAPI app in the repository. "
        "Add a file such as backend/main.py with 'app = FastAPI(...)', or pass fastapi_module explicitly. "
        f"Scanned Python files sample: {sample_files or 'none found'}."
    )


def _looks_like_fastapi_app(text: str) -> bool:
    return bool(_extract_fastapi_app_attrs(text))


def _extract_fastapi_app_attrs(text: str) -> list[str]:
    attrs: list[str] = []
    for match in re.finditer(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(?::[^=]+)?=\s*FastAPI\s*\(", text, re.MULTILINE):
        attr = match.group(1).strip()
        if attr and attr not in attrs:
            attrs.append(attr)
    return attrs


def _module_exposes_attr(
    sftp: paramiko.SFTPClient,
    remote_project_dir: str,
    module_name: str,
    attr_name: str,
) -> bool:
    source_file = _resolve_module_source_file(sftp, remote_project_dir, module_name)
    if not source_file:
        return False
    try:
        text = _read_remote_text(sftp, source_file)
    except OSError:
        return False

    if attr_name in _extract_fastapi_app_attrs(text):
        return True

    escaped_attr = re.escape(attr_name)
    patterns = [
        rf"^\s*{escaped_attr}\s*(?::[^=]+)?=",
        rf"^\s*def\s+{escaped_attr}\s*\(",
        rf"^\s*class\s+{escaped_attr}\b",
    ]
    return any(re.search(pattern, text, re.MULTILINE) for pattern in patterns)


def _extract_runtime_module_hints(sftp: paramiko.SFTPClient, remote_project_dir: str) -> list[str]:
    hints: list[str] = []
    for rel_path in RUNTIME_HINT_FILES:
        candidate = str(PurePosixPath(remote_project_dir) / rel_path)
        if not _remote_exists(sftp, candidate):
            continue
        try:
            text = _read_remote_text(sftp, candidate)
        except OSError:
            continue

        for match in re.finditer(r"\buvicorn\s+([A-Za-z_][A-Za-z0-9_\.]*)\:([A-Za-z_][A-Za-z0-9_]*)", text):
            hint = f"{match.group(1)}:{match.group(2)}"
            if hint not in hints:
                hints.append(hint)

        for match in re.finditer(
            r"(?:FASTAPI_MODULE|fastapi_module)\s*[:=]\s*['\"]?([A-Za-z_][A-Za-z0-9_\.]*)\:([A-Za-z_][A-Za-z0-9_]*)",
            text,
        ):
            hint = f"{match.group(1)}:{match.group(2)}"
            if hint not in hints:
                hints.append(hint)

    return hints


def _resolve_module_source_file(sftp: paramiko.SFTPClient, remote_project_dir: str, module_name: str) -> str | None:
    module_rel = PurePosixPath(*module_name.split("."))
    file_candidate = str(PurePosixPath(remote_project_dir) / f"{module_rel.as_posix()}.py")
    if _remote_exists(sftp, file_candidate):
        return file_candidate
    package_candidate = str(PurePosixPath(remote_project_dir) / module_rel / "__init__.py")
    if _remote_exists(sftp, package_candidate):
        return package_candidate
    return None


def _module_namespace_dir_exists(sftp: paramiko.SFTPClient, remote_project_dir: str, module_name: str) -> bool:
    module_dir = str(PurePosixPath(remote_project_dir) / PurePosixPath(*module_name.split(".")))
    try:
        stat_result = sftp.stat(module_dir)
    except OSError:
        return False

    if not stat.S_ISDIR(stat_result.st_mode):
        return False

    try:
        entries = sftp.listdir_attr(module_dir)
    except OSError:
        return False

    for entry in entries:
        name = entry.filename
        if not name or name.startswith("."):
            continue
        if name.endswith(".py") or stat.S_ISDIR(entry.st_mode):
            return True
    return False


def _remote_top_level_module_names(sftp: paramiko.SFTPClient, remote_project_dir: str) -> set[str]:
    names: set[str] = set()
    root = PurePosixPath(remote_project_dir)
    try:
        entries = sftp.listdir_attr(root.as_posix())
    except OSError:
        return names

    for entry in entries:
        entry_name = entry.filename
        if not entry_name or entry_name.startswith("."):
            continue
        if stat.S_ISDIR(entry.st_mode):
            if entry_name in SKIP_DIRS:
                continue
            names.add(entry_name)
            continue
        if entry_name.endswith(".py"):
            names.add(PurePosixPath(entry_name).stem)
    return names


def _extract_local_import_targets(
    *,
    text: str,
    module_name: str,
    local_roots: set[str],
) -> list[str]:
    targets: list[str] = []
    package = module_name.rsplit(".", 1)[0] if "." in module_name else ""

    def add_target(target: str) -> None:
        normalized = target.strip(".").strip()
        if not normalized:
            return
        if normalized not in targets:
            targets.append(normalized)

    for match in re.finditer(r"^\s*from\s+([\.\w]+)\s+import\s+([^\n#]+)", text, re.MULTILINE):
        raw_base = match.group(1).strip()
        raw_imports = [segment.strip() for segment in match.group(2).split(",")]

        base_module = ""
        if raw_base.startswith("."):
            level = len(raw_base) - len(raw_base.lstrip("."))
            suffix = raw_base[level:]
            package_parts = package.split(".") if package else []
            if level > len(package_parts):
                continue
            parent_parts = package_parts[: len(package_parts) - level + 1]
            combined_parts = parent_parts + ([suffix] if suffix else [])
            base_module = ".".join(part for part in combined_parts if part)
        else:
            base_module = raw_base

        if base_module:
            base_root = base_module.split(".", 1)[0]
            if base_root in local_roots:
                add_target(base_module)

        for imported in raw_imports:
            imported = imported.split(" as ", 1)[0].strip()
            if not imported or imported == "*":
                continue
            if imported.startswith("("):
                imported = imported.strip("() ")
            if imported.startswith("."):
                continue
            if base_module:
                potential = f"{base_module}.{imported}"
                potential_root = potential.split(".", 1)[0]
                if potential_root in local_roots:
                    add_target(potential)

    for match in re.finditer(r"^\s*import\s+([^\n#]+)", text, re.MULTILINE):
        for imported in match.group(1).split(","):
            imported = imported.strip().split(" as ", 1)[0].strip()
            if not imported:
                continue
            root = imported.split(".", 1)[0]
            if root in local_roots:
                add_target(imported)

    return targets


def _module_structure_issues(sftp: paramiko.SFTPClient, remote_project_dir: str, module_name: str) -> list[str]:
    issues: list[str] = []
    source_file = _resolve_module_source_file(sftp, remote_project_dir, module_name)
    if not source_file:
        return [f"module source missing for {module_name}"]

    text = _read_remote_text(sftp, source_file)
    local_roots = _remote_top_level_module_names(sftp, remote_project_dir)
    targets = _extract_local_import_targets(text=text, module_name=module_name, local_roots=local_roots)
    for target in targets:
        if not _module_path_exists(sftp, remote_project_dir, target):
            issues.append(f"missing import target: {target}")
    return issues


def _load_project_config(sftp: paramiko.SFTPClient, remote_project_dir: str) -> dict[str, Any] | None:
    """Load project-config.json from remote directory if it exists.
    
    Returns the config dict if found, None otherwise.
    """
    config_path = str(PurePosixPath(remote_project_dir) / "project-config.json")
    if not _remote_exists(sftp, config_path):
        return None
    try:
        text = _read_remote_text(sftp, config_path)
        return json.loads(text)
    except (json.JSONDecodeError, OSError):
        return None


def _get_fastapi_module_from_config(config: dict[str, Any] | None) -> str | None:
    """Extract fastapi_module from project-config.json."""
    if not config:
        return None
    deployment = config.get("deployment", {})
    if isinstance(deployment, dict):
        module = deployment.get("fastapi_module")
        if isinstance(module, str):
            return module.strip() or None
    return None


def _collect_fastapi_module_candidates(sftp: paramiko.SFTPClient, remote_project_dir: str) -> list[str]:
    root = PurePosixPath(remote_project_dir)
    candidates: list[tuple[int, str, list[str]]] = []
    runtime_hints = set(_extract_runtime_module_hints(sftp, remote_project_dir))
    seen_modules: set[str] = set()
    for file_path in _iter_remote_python_files(sftp, remote_project_dir):
        text = _read_remote_text(sftp, file_path)
        if not _looks_like_fastapi_app(text):
            continue
        relative = PurePosixPath(file_path).relative_to(root)
        module_name = ".".join(relative.with_suffix("").parts)
        attrs = _extract_fastapi_app_attrs(text) or ["app"]
        issues = _module_structure_issues(sftp, remote_project_dir, module_name)
        richness = _fastapi_module_richness_score(text)
        for attr in attrs:
            module = f"{module_name}:{attr}"
            score = 0
            if module == "backend.main:app":
                score += 50
            elif module == "main:app":
                score += 40
            elif module == "app.main:app":
                score += 35
            if attr == "app":
                score += 20
            elif attr in {"api", "application"}:
                score += 10
            if module_name.startswith("backend."):
                score += 20
            score += richness
            if module in runtime_hints:
                score += 220
            score -= module_name.count(".")
            if issues:
                score -= 500
            candidates.append((score, module, issues))
            seen_modules.add(module)

    for hinted in runtime_hints:
        if hinted in seen_modules:
            continue
        module_name = hinted.split(":", 1)[0]
        if not _module_path_exists(sftp, remote_project_dir, module_name):
            continue
        issues = _module_structure_issues(sftp, remote_project_dir, module_name)
        score = 180 - module_name.count(".")
        if issues:
            score -= 500
        candidates.append((score, hinted, issues))

    if not candidates:
        return []

    valid_candidates = [item for item in candidates if not item[2]]
    ranked = valid_candidates if valid_candidates else candidates
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [module for _, module, _ in ranked]


def _module_path_exists(sftp: paramiko.SFTPClient, remote_project_dir: str, module_name: str) -> bool:
    return _resolve_module_source_file(sftp, remote_project_dir, module_name) is not None or _module_namespace_dir_exists(
        sftp,
        remote_project_dir,
        module_name,
    )


def _requested_module_score(requested_module: str, candidate_module: str) -> int:
    if requested_module == candidate_module:
        return 10_000
    if requested_module.endswith(candidate_module) or candidate_module.endswith(requested_module):
        return 400

    req_tokens = [token for token in requested_module.split(".") if token]
    cand_tokens = [token for token in candidate_module.split(".") if token]
    overlap = len(set(req_tokens) & set(cand_tokens))

    suffix_overlap = 0
    for req_token, cand_token in zip(reversed(req_tokens), reversed(cand_tokens)):
        if req_token != cand_token:
            break
        suffix_overlap += 1

    return overlap * 30 + suffix_overlap * 80 - abs(len(req_tokens) - len(cand_tokens)) * 5


def _resolve_fastapi_module(
    sftp: paramiko.SFTPClient,
    remote_project_dir: str,
    requested_module: str | None,
) -> tuple[str | None, bool, str | None]:
    requested = requested_module.strip() if isinstance(requested_module, str) and requested_module.strip() else ""
    
    # If no explicit module provided, try to load from project-config.json
    if not requested:
        config = _load_project_config(sftp, remote_project_dir)
        config_module = _get_fastapi_module_from_config(config)
        if config_module:
            requested = config_module

    if not requested:
        return None, False, None

    if ":" in requested:
        module_name, attr_name = requested.split(":", 1)
    else:
        module_name, attr_name = requested, "app"
    module_name = module_name.strip()
    attr_name = attr_name.strip() or "app"

    if _module_path_exists(sftp, remote_project_dir, module_name):
        issues = _module_structure_issues(sftp, remote_project_dir, module_name)
        if not issues and _module_exposes_attr(sftp, remote_project_dir, module_name, attr_name):
            return f"{module_name}:{attr_name}", False, None

    detected = _collect_fastapi_module_candidates(sftp, remote_project_dir)
    if not detected:
        return None, False, (
            f"Requested fastapi_module '{requested}' could not be resolved and no FastAPI app was detected automatically."
        )

    if _module_path_exists(sftp, remote_project_dir, module_name):
        suggestions = ", ".join(detected[:5])
        structure_issues = _module_structure_issues(sftp, remote_project_dir, module_name)
        if structure_issues:
            issue_text = "; ".join(structure_issues[:5])
        else:
            issue_text = f"module attribute '{attr_name}' was not found"
        return None, False, (
            f"Requested fastapi_module '{requested}' exists but is not deployable ({issue_text}). "
            f"Detected deployable candidates: {suggestions}."
        )

    scored: list[tuple[int, str]] = []
    for candidate in detected:
        candidate_module, _ = candidate.split(":", 1)
        scored.append((_requested_module_score(module_name, candidate_module), candidate))
    scored.sort(key=lambda item: item[0], reverse=True)

    best_score, best_candidate = scored[0]
    # If there is only one deployable candidate, prefer it even when token overlap is low.
    if len(detected) == 1:
        return best_candidate, True, None

    if best_score < 60:
        suggestions = ", ".join(candidate for _, candidate in scored[:5])
        return None, False, (
            f"Requested fastapi_module '{requested}' does not match files in the repository. "
            f"Detected candidates: {suggestions}."
        )

    return best_candidate, True, None


def _fastapi_module_richness_score(text: str) -> int:
    normalized = (text or "").lower()
    score = 0

    route_decorators = len(re.findall(r"@\s*[A-Za-z_][A-Za-z0-9_]*\.(get|post|put|patch|delete|options|head)\s*\(", text))
    score += min(route_decorators * 8, 40)

    if "include_router(" in normalized:
        score += 22
    if "add_api_route(" in normalized:
        score += 16
    if "mount(" in normalized:
        score += 10
    if "add_middleware(" in normalized:
        score += 8
    if "on_event(" in normalized or "lifespan=" in normalized:
        score += 8

    if "stub" in normalized or "placeholder" in normalized or "todo" in normalized:
        score -= 20
    if "pass" in normalized and route_decorators == 0:
        score -= 8

    return score



def _iter_remote_python_files(sftp: paramiko.SFTPClient, remote_root: str) -> list[str]:
    root = PurePosixPath(remote_root)
    pending = [root]
    results: list[str] = []
    while pending:
        current = pending.pop()
        for entry in sftp.listdir_attr(current.as_posix()):
            name = entry.filename
            child = current / name
            if stat.S_ISDIR(entry.st_mode):
                if name in SKIP_DIRS:
                    continue
                pending.append(child)
                continue
            if name.endswith(".py"):
                results.append(child.as_posix())
    return results


def _detect_requirements_file(sftp: paramiko.SFTPClient, remote_project_dir: str) -> str | None:
    for rel_path in COMMON_REQUIREMENTS_FILES:
        file_path = str(PurePosixPath(remote_project_dir) / rel_path)
        if _remote_exists(sftp, file_path):
            return rel_path
    return None


def _detect_frontend_project(sftp: paramiko.SFTPClient, remote_project_dir: str) -> dict[str, str] | None:
    package_project = _detect_frontend_package_project(sftp, remote_project_dir)
    if package_project:
        return package_project
    return _detect_static_frontend_project(sftp, remote_project_dir)


def _detect_frontend_package_project(sftp: paramiko.SFTPClient, remote_project_dir: str) -> dict[str, str] | None:
    discovered_packages = _iter_remote_named_files(sftp, remote_project_dir, "package.json")
    candidates = list(dict.fromkeys([
        *COMMON_FRONTEND_PACKAGE_CANDIDATES,
        *discovered_packages,
    ]))
    best_match: tuple[int, str] | None = None
    for rel_path in candidates:
        file_path = str(PurePosixPath(remote_project_dir) / rel_path)
        if not _remote_exists(sftp, file_path):
            continue
        try:
            package = json.loads(_read_remote_text(sftp, file_path))
        except json.JSONDecodeError:
            continue
        package_dir = str(PurePosixPath(rel_path).parent)
        normalized_package_dir = "." if package_dir in {"", "."} else package_dir
        if not _looks_like_frontend_package(
            sftp,
            remote_project_dir,
            package,
            rel_path=rel_path,
            package_dir=normalized_package_dir,
        ):
            continue
        score = _score_frontend_dir(normalized_package_dir)
        if best_match is None or score > best_match[0]:
            best_match = (score, normalized_package_dir)

    if best_match is None:
        return None
    return {
        "mode": "build",
        "package_dir": best_match[1],
    }


def _looks_like_frontend_package(
    sftp: paramiko.SFTPClient,
    remote_project_dir: str,
    package: Any,
    *,
    rel_path: str,
    package_dir: str,
) -> bool:
    if not isinstance(package, dict):
        return False
    scripts = package.get("scripts")
    if not isinstance(scripts, dict) or not str(scripts.get("build") or "").strip():
        return False
    if rel_path != "package.json":
        return True

    dependencies: set[str] = set()
    for key in ("dependencies", "devDependencies"):
        raw = package.get(key)
        if not isinstance(raw, dict):
            continue
        dependencies.update(str(name).strip() for name in raw.keys())
    frontend_markers = {
        "@angular/core",
        "@vitejs/plugin-react",
        "@sveltejs/kit",
        "astro",
        "lit",
        "nuxt",
        "parcel",
        "next",
        "react",
        "react-dom",
        "solid-js",
        "svelte",
        "vite",
        "vue",
        "webpack",
    }
    if any(marker in dependencies for marker in frontend_markers):
        return True
    return _directory_looks_like_frontend_source(sftp, remote_project_dir, package_dir)


def _detect_static_frontend_project(sftp: paramiko.SFTPClient, remote_project_dir: str) -> dict[str, str] | None:
    discovered_indexes = _iter_remote_named_files(sftp, remote_project_dir, "index.html")
    discovered_dirs = [
        str(PurePosixPath(path).parent) if str(PurePosixPath(path).parent) not in {"", "."} else "."
        for path in discovered_indexes
    ]
    candidates = list(dict.fromkeys([
        *COMMON_STATIC_FRONTEND_DIR_CANDIDATES,
        *discovered_dirs,
    ]))
    best_match: tuple[int, str] | None = None
    for dir_name in candidates:
        normalized_dir = "." if dir_name in {"", "."} else dir_name
        index_path = str(PurePosixPath(remote_project_dir) / normalized_dir / "index.html")
        if not _remote_exists(sftp, index_path):
            continue
        html = _read_remote_text(sftp, index_path)
        if not _looks_like_html_document(html):
            continue
        score = _score_static_frontend_candidate(sftp, remote_project_dir, normalized_dir, html)
        if best_match is None or score > best_match[0]:
            best_match = (score, normalized_dir)
    if best_match is None:
        return None
    return {
        "mode": "static",
        "source_dir": best_match[1],
    }


def _looks_like_html_document(text: str) -> bool:
    normalized = text.strip().lower()
    if "<html" in normalized or "<body" in normalized or "<head" in normalized:
        return True
    return "<!doctype html" in normalized


def _read_remote_text(sftp: paramiko.SFTPClient, path: str) -> str:
    with sftp.open(path, "rb") as handle:
        return handle.read().decode("utf-8", errors="replace")


def _iter_remote_named_files(sftp: paramiko.SFTPClient, remote_root: str, file_name: str) -> list[str]:
    root = PurePosixPath(remote_root)
    pending = [root]
    results: list[str] = []
    while pending:
        current = pending.pop()
        for entry in sftp.listdir_attr(current.as_posix()):
            name = entry.filename
            child = current / name
            if stat.S_ISDIR(entry.st_mode):
                if name in SKIP_DIRS:
                    continue
                pending.append(child)
                continue
            if name == file_name:
                results.append(PurePosixPath(child).relative_to(root).as_posix())
    return results


def _directory_looks_like_frontend_source(sftp: paramiko.SFTPClient, remote_project_dir: str, rel_dir: str) -> bool:
    normalized_dir = "." if rel_dir in {"", "."} else rel_dir
    for marker in COMMON_FRONTEND_SOURCE_MARKERS:
        candidate = str(PurePosixPath(remote_project_dir) / normalized_dir / marker)
        if _remote_exists(sftp, candidate):
            return True
    return False


def _score_frontend_dir(rel_dir: str) -> int:
    normalized = "." if rel_dir in {"", "."} else rel_dir
    parts = [part.lower() for part in PurePosixPath(normalized).parts if part not in {"", "."}]
    score = 20 - len(parts)
    if normalized == ".":
        score += 4
    if any(part in FRONTEND_DIR_HINTS for part in parts):
        score += 6
    if any(part in NON_FRONTEND_HTML_DIR_HINTS for part in parts):
        score -= 6
    return score


def _score_static_frontend_candidate(
    sftp: paramiko.SFTPClient,
    remote_project_dir: str,
    rel_dir: str,
    html: str,
) -> int:
    score = _score_frontend_dir(rel_dir)
    normalized_html = html.lower()
    if "<script" in normalized_html:
        score += 3
    if "<link" in normalized_html or "<style" in normalized_html:
        score += 2

    dir_path = PurePosixPath(remote_project_dir) / ("." if rel_dir in {"", "."} else rel_dir)
    try:
        entries = sftp.listdir_attr(dir_path.as_posix())
    except OSError:
        return score

    asset_bonus = 0
    for entry in entries:
        if stat.S_ISDIR(entry.st_mode) and entry.filename.lower() == "assets":
            asset_bonus += 2
            continue
        suffix = PurePosixPath(entry.filename).suffix.lower()
        if suffix in {".css", ".js", ".mjs", ".ts", ".tsx", ".jsx"}:
            asset_bonus += 1
    return score + asset_bonus


def _directory_contains_python_code(sftp: paramiko.SFTPClient, directory: str, depth: int = 2) -> bool:
    if depth < 0:
        return False
    try:
        entries = sftp.listdir_attr(directory)
    except OSError:
        return False

    for entry in entries:
        name = entry.filename
        if not name or name.startswith("."):
            continue
        if stat.S_ISDIR(entry.st_mode):
            if name in SKIP_DIRS:
                continue
            if _directory_contains_python_code(sftp, str(PurePosixPath(directory) / name), depth - 1):
                return True
            continue
        if name.endswith(".py"):
            return True
    return False


def _detect_pythonpath_entries(
    sftp: paramiko.SFTPClient,
    remote_project_dir: str,
    fastapi_module: str | None,
) -> list[str]:
    entries = ["/app"]
    candidate_dirs: list[str] = []

    module_name = ""
    if isinstance(fastapi_module, str) and fastapi_module.strip():
        module_name = fastapi_module.split(":", 1)[0].strip()
    if module_name and "." in module_name:
        candidate_dirs.append(module_name.split(".", 1)[0])

    try:
        top_level_entries = sftp.listdir_attr(remote_project_dir)
    except OSError:
        top_level_entries = []

    for entry in top_level_entries:
        name = entry.filename
        if not name or name.startswith("."):
            continue
        if not stat.S_ISDIR(entry.st_mode):
            continue
        if name in SKIP_DIRS:
            continue
        if name not in candidate_dirs and name in {"backend", "app", "api", "server", "src"}:
            candidate_dirs.append(name)

    for rel_dir in candidate_dirs:
        remote_dir = str(PurePosixPath(remote_project_dir) / rel_dir)
        if not _directory_contains_python_code(sftp, remote_dir):
            continue
        app_path = f"/app/{rel_dir}"
        if app_path not in entries:
            entries.append(app_path)

    return entries


def _render_dockerfile(
    *,
    fastapi_module: str,
    requirements_file: str | None,
    pythonpath_entries: list[str] | None = None,
    frontend_package_dir: str | None = None,
    frontend_static_dir: str | None = None,
) -> str:
    install_line = (
        f"RUN pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir -r {requirements_file}"
        if requirements_file
        else "RUN pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir fastapi uvicorn[standard]"
    )
    lines: list[str] = []
    if frontend_package_dir:
        frontend_prefix = "" if frontend_package_dir in {"", "."} else f"{frontend_package_dir}/"
        frontend_source = "." if frontend_package_dir in {"", "."} else f"{frontend_package_dir}/"
        lines.extend(
            [
                "FROM node:20-slim AS frontend-builder",
                "",
                "WORKDIR /frontend",
                "",
                f"COPY {frontend_prefix}package*.json /frontend/",
                "RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi",
                f"COPY {frontend_source} /frontend/",
                (
                    "RUN npm run build && rm -rf /frontend-out && "
                    "if [ -d dist ]; then cp -R dist /frontend-out; "
                    "elif [ -d build ]; then cp -R build /frontend-out; "
                    "else echo 'Frontend build output not found (expected dist or build)' >&2; exit 1; fi"
                ),
                "",
            ]
        )
    elif frontend_static_dir:
        frontend_source = "." if frontend_static_dir in {"", "."} else f"{frontend_static_dir}/"
        lines.extend(
            [
                "FROM python:3.12-slim AS frontend-static",
                "",
                "WORKDIR /frontend-static",
                "",
                f"COPY {frontend_source} /frontend-static/",
                "",
            ]
        )
    lines.extend(
        [
            "FROM python:3.12-slim",
            "",
            "WORKDIR /app",
            "",
            "ENV PYTHONDONTWRITEBYTECODE=1",
            "ENV PYTHONUNBUFFERED=1",
            f'ENV PYTHONPATH="{":".join(pythonpath_entries or ["/app"])}"',
            "",
            "COPY . /app",
        ]
    )
    if frontend_package_dir:
        lines.append("COPY --from=frontend-builder /frontend-out /app/.mcp-frontend")
    elif frontend_static_dir:
        lines.append("COPY --from=frontend-static /frontend-static /app/.mcp-frontend")
    lines.extend(
        [
            install_line,
            "",
            "EXPOSE 8000",
            f'CMD ["uvicorn", "{fastapi_module}", "--host", "0.0.0.0", "--port", "8000"]',
            "",
        ]
    )
    return "\n".join(lines)


def _render_frontend_wrapper(*, fastapi_module: str) -> str:
    module_name, app_name = fastapi_module.split(":", 1)
    return "\n".join(
        [
            "from importlib import import_module",
            "from pathlib import Path",
            "import sys",
            "from urllib.parse import unquote",
            "",
            "from fastapi import HTTPException, Request",
            "from fastapi.responses import FileResponse",
            "from starlette.middleware.base import BaseHTTPMiddleware",
            "",
            f'MODULE_NAME = "{module_name}"',
            f'APP_NAME = "{app_name}"',
            "APP_DIR = Path(__file__).resolve().parent",
            "MODULE_ROOT = MODULE_NAME.split('.', 1)[0] if '.' in MODULE_NAME else ''",
            "if str(APP_DIR) not in sys.path:",
            "    sys.path.insert(0, str(APP_DIR))",
            "if MODULE_ROOT:",
            "    candidate_root = APP_DIR / MODULE_ROOT",
            "    if candidate_root.is_dir() and str(candidate_root) not in sys.path:",
            "        sys.path.insert(0, str(candidate_root))",
            "FRONTEND_DIR = Path(__file__).resolve().parent / '.mcp-frontend'",
            "API_PREFIXES = {",
            "    'auth',",
            "    'chat',",
            "    'docs',",
            "    'health',",
            "    'internal',",
            "    'mcp',",
            "    'memory',",
            "    'openapi.json',",
            "    'redoc',",
            "    'tool',",
            "    'tools',",
            "}",
            "",
            "module = import_module(MODULE_NAME)",
            "app = getattr(module, APP_NAME)",
            "",
            "def _frontend_index() -> Path:",
            "    index_file = FRONTEND_DIR / 'index.html'",
            "    if not index_file.exists():",
            "        raise HTTPException(status_code=404, detail='Frontend build missing from deployment image.')",
            "    return index_file",
            "",
            "def _should_serve_frontend(full_path: str) -> bool:",
            "    first_segment = full_path.split('/', 1)[0]",
            "    if first_segment in API_PREFIXES:",
            "        return False",
            "    return True",
            "",
            "class FrontendFallbackMiddleware(BaseHTTPMiddleware):",
            "    async def dispatch(self, request: Request, call_next):",
            "        path = unquote(request.url.path or '/')",
            "        normalized = path.lstrip('/')",
            "        if request.method not in {'GET', 'HEAD'} or not _should_serve_frontend(normalized):",
            "            return await call_next(request)",
            "",
            "        if normalized in {'', '/'}:",
            "            return FileResponse(_frontend_index())",
            "",
            "        candidate = (FRONTEND_DIR / normalized).resolve()",
            "        if candidate.is_file() and candidate.is_relative_to(FRONTEND_DIR):",
            "            return FileResponse(candidate)",
            "        return FileResponse(_frontend_index())",
            "",
            "app.add_middleware(FrontendFallbackMiddleware)",
            "",
        ]
    )


def _render_static_frontend_app() -> str:
    return "\n".join(
        [
            "from pathlib import Path",
            "from urllib.parse import unquote",
            "",
            "from fastapi import FastAPI, HTTPException, Request",
            "from fastapi.responses import FileResponse",
            "from starlette.middleware.base import BaseHTTPMiddleware",
            "",
            "app = FastAPI(title='MCP Static Frontend')",
            "FRONTEND_DIR = Path(__file__).resolve().parent / '.mcp-frontend'",
            "API_PREFIXES = {'docs', 'health', 'openapi.json', 'redoc'}",
            "",
            "def _frontend_index() -> Path:",
            "    index_file = FRONTEND_DIR / 'index.html'",
            "    if not index_file.exists():",
            "        raise HTTPException(status_code=404, detail='Frontend build missing from deployment image.')",
            "    return index_file",
            "",
            "def _should_serve_frontend(full_path: str) -> bool:",
            "    first_segment = full_path.split('/', 1)[0]",
            "    return first_segment not in API_PREFIXES",
            "",
            "@app.get('/health')",
            "async def health() -> dict[str, str]:",
            "    return {'status': 'ok'}",
            "",
            "class FrontendFallbackMiddleware(BaseHTTPMiddleware):",
            "    async def dispatch(self, request: Request, call_next):",
            "        path = unquote(request.url.path or '/')",
            "        normalized = path.lstrip('/')",
            "        if request.method not in {'GET', 'HEAD'} or not _should_serve_frontend(normalized):",
            "            return await call_next(request)",
            "",
            "        if normalized in {'', '/'}:",
            "            return FileResponse(_frontend_index())",
            "",
            "        candidate = (FRONTEND_DIR / normalized).resolve()",
            "        if candidate.is_file() and candidate.is_relative_to(FRONTEND_DIR):",
            "            return FileResponse(candidate)",
            "        return FileResponse(_frontend_index())",
            "",
            "app.add_middleware(FrontendFallbackMiddleware)",
            "",
        ]
    )


def _ensure_remote_dir(sftp: paramiko.SFTPClient, remote_dir: str) -> None:
    current = PurePosixPath(remote_dir)
    parts = current.parts
    prefix = PurePosixPath(parts[0]) if parts and parts[0] == "/" else PurePosixPath(".")
    for part in parts[1:] if prefix.as_posix() == "/" else parts:
        prefix = prefix / part
        try:
            sftp.stat(prefix.as_posix())
        except OSError:
            sftp.mkdir(prefix.as_posix())


def _write_remote_text(sftp: paramiko.SFTPClient, path: str, content: str) -> None:
    _ensure_remote_dir(sftp, str(PurePosixPath(path).parent))
    with sftp.open(path, "wb") as handle:
        handle.write(content.encode("utf-8"))


def _get_existing_container_port(ssh: paramiko.SSHClient, docker_command: str, container_name: str) -> int | None:
    script = f"""
set -e
{docker_command} inspect -f '{{{{(index (index .NetworkSettings.Ports "8000/tcp") 0).HostPort}}}}' {shlex.quote(container_name)}
"""
    exit_code, stdout, _ = _run_remote(ssh, script, check=False)
    if exit_code != 0 or not stdout.strip():
        return None
    try:
        return int(stdout.strip())
    except ValueError:
        return None


def _find_open_remote_port(ssh: paramiko.SSHClient, *, start: int, end: int) -> int:
    script = f"""
python3 - <<'PY'
import socket

for port in range({start}, {end} + 1):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("0.0.0.0", port))
        except OSError:
            continue
        print(port)
        raise SystemExit(0)
raise SystemExit(1)
PY
"""
    _, stdout, _ = _run_remote(ssh, script)
    try:
        return int(stdout.strip())
    except ValueError as exc:
        raise RuntimeError("Could not allocate a free remote port for deployment.") from exc


def _build_and_run_container(
    *,
    ssh: paramiko.SSHClient,
    docker_command: str,
    remote_project_dir: str,
    dockerfile_path: str,
    image_name: str,
    container_name: str,
    host_port: int,
) -> None:
    # WRONG-APP FIX: Remove the old container AND image before rebuilding.
    # Without this, `docker build` reuses cached layers from the previous image,
    # meaning a redeployment with new source code can still serve the old app.
    # --no-cache ensures every layer is rebuilt from scratch using the fresh git checkout.
    script = f"""
set -euo pipefail
# Stop and remove the old container before rebuilding so its port is free
{docker_command} rm -f {shlex.quote(container_name)} > /dev/null 2>&1 || true
# Remove the old image to prevent Docker cache from serving stale code
{docker_command} rmi -f {shlex.quote(image_name)} > /dev/null 2>&1 || true
# Build fresh with --no-cache so new source code is always compiled into the image
{docker_command} build --no-cache -t {shlex.quote(image_name)} -f {shlex.quote(dockerfile_path)} {shlex.quote(remote_project_dir)}
{docker_command} run -d --name {shlex.quote(container_name)} --restart unless-stopped -p {host_port}:8000 {shlex.quote(image_name)}
"""
    try:
        _run_remote(ssh, script)
        return
    except RuntimeError as exc:
        detail = str(exc)
        if not _looks_like_disk_pressure_error(detail):
            raise

    gc_result = _reclaim_remote_docker_disk_space(ssh=ssh, docker_command=docker_command)
    retry_script = f"""
set -euo pipefail
{docker_command} rm -f {shlex.quote(container_name)} > /dev/null 2>&1 || true
{docker_command} rmi -f {shlex.quote(image_name)} > /dev/null 2>&1 || true
{docker_command} build --no-cache -t {shlex.quote(image_name)} -f {shlex.quote(dockerfile_path)} {shlex.quote(remote_project_dir)}
{docker_command} run -d --name {shlex.quote(container_name)} --restart unless-stopped -p {host_port}:8000 {shlex.quote(image_name)}
"""
    try:
        _run_remote(ssh, retry_script)
    except RuntimeError as retry_exc:
        raise RuntimeError(
            f"Deployment build failed after Docker disk cleanup retry. {retry_exc}. "
            f"Disk reclaim summary: {gc_result.get('summary') or 'unknown'}"
        ) from retry_exc


def _wait_for_fastapi(
    *,
    ssh: paramiko.SSHClient,
    docker_command: str,
    container_name: str,
    host_port: int,
) -> None:
    script = f"""
python3 - <<'PY'
import time
import urllib.error
import urllib.request

urls = [
    "http://127.0.0.1:{host_port}/health",
    "http://127.0.0.1:{host_port}/docs",
    "http://127.0.0.1:{host_port}/openapi.json",
    "http://127.0.0.1:{host_port}/",
]
for _ in range(30):
    for url in urls:
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                if response.status < 500:
                    raise SystemExit(0)
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                raise SystemExit(0)
        except Exception:
            continue
    time.sleep(2)
raise SystemExit(1)
PY
"""
    exit_code, _, error_text = _run_remote(ssh, script, check=False)
    if exit_code == 0:
        return

    _, _, logs = _run_remote(
        ssh,
        f"{docker_command} logs --tail 80 {shlex.quote(container_name)}",
        check=False,
    )
    detail = (
        logs
        or error_text
        or (
            f"Container {container_name} did not become reachable on host port {host_port}. "
            "Tried /health, /docs, /openapi.json, and /."
        )
    )
    raise RuntimeError(detail)


def _looks_like_disk_pressure_error(message: str) -> bool:
    lowered = (message or "").lower()
    if not lowered:
        return False
    markers = (
        "no space left on device",
        "enospc",
        "write /frontend/node_modules",
        "failed to copy files",
        "no such file or directory while writing layer",
    )
    return any(marker in lowered for marker in markers)


def _reclaim_remote_docker_disk_space(*, ssh: paramiko.SSHClient, docker_command: str) -> dict[str, Any]:
    script = f"""
set +e
echo "[before]"
{docker_command} system df 2>&1 || true
echo
echo "[prune]"
{docker_command} container prune -f 2>&1 || true
{docker_command} image prune -af 2>&1 || true
{docker_command} builder prune -af 2>&1 || true
{docker_command} volume prune -f 2>&1 || true
echo
echo "[after]"
{docker_command} system df 2>&1 || true
"""
    exit_code, stdout, stderr = _run_remote(ssh, script, check=False)
    combined = "\n".join(part for part in [stdout.strip(), stderr.strip()] if part).strip()
    if len(combined) > 6000:
        combined = combined[-6000:]
    summary = "Docker prune attempted (container/image/builder/volume)."
    if exit_code != 0 and not combined:
        summary = "Docker prune attempt returned non-zero exit code with no output."
    return {
        "attempted": True,
        "ok": exit_code == 0,
        "summary": summary,
        "details": combined,
    }
