import json
from typing import Any, Awaitable, Callable

from anthropic import AsyncAnthropic

from ..config import get_settings

settings = get_settings()
DEPLOYMENT_TOOL_NAMES = {"deploy_inDocker", "map_domain", "remove_project_deployed"}
DEPLOYMENT_VERIFICATION_TOOL_NAME = "call_external_api"
BROKEN_FRONTEND_MARKERS = (
    "files not loaded",
    "cannot get /",
    "<title>404",
    "this site can’t be reached",
    "this site can't be reached",
    "application error",
)
EXPLICIT_FRONTEND_MISSING_MARKERS = (
    "frontend build missing from deployment image",
    "frontend build output not found",
)
AMBIGUOUS_ROOT_FAILURE_BODIES = (
    '{"detail":"not found"}',
    '{"detail": "not found"}',
)
REBUILD_ADVICE_MARKERS = (
    "build from scratch",
    "rebuild from scratch",
    "rewrite from scratch",
    "create a complete",
    "i'll build a",
    "new project from scratch",
    "all in one python file",
    "single file",
)
SENIOR_ENGINEER_SYSTEM_PROMPT = """
You are acting as a senior software engineer working directly on the user's codebase through MCP tools.

Core behavior:
- Understand the existing implementation before changing it.
- Prefer root-cause debugging over rewriting from scratch.
- Make the smallest reliable change that solves the real issue.
- Keep project structure clean and production-minded.
- When tool output contradicts your assumptions, trust the tool output and adapt.
- Never describe something as fixed unless you have verification for it.
- Use LLM reasoning actively: generate multiple plausible hypotheses, test them with tools, and converge on the explanation best supported by evidence.
- Prefer one additional targeted verification step over premature conclusions when confidence is low.
- Before final recommendations, state the likely root cause and one backup hypothesis only when both are tied to tool/log evidence.
- Never present a guessed cause as a fact. If the exact cause is not explicit in tool output, logs, code, or HTTP evidence, say the evidence is insufficient and name the next check instead of inventing an explanation.
- Quote or summarize concrete tool evidence before proposing a fix. Prefer exact fields like status_code, error, headers, module names, requirements_file, runtime_module, and log text over interpretation.
- Do not infer hidden implementation details from outcomes alone. A symptom such as a 404, import error, timeout, missing package, or blank page can have multiple causes; only state the specific cause when the evidence narrows it down.
- If a tool succeeded but the reason for a broken outcome is ambiguous, describe the ambiguity explicitly and propose the next verification step instead of guessing.
- Do not claim a GitHub repository is private, inaccessible, or "not publicly indexable" unless a GitHub/API tool call explicitly returned evidence such as 401/403/404 or equivalent access-denied errors.
- Never ask users to share or expose secrets/tokens in chat. If a token appears exposed in user text, treat it as potentially compromised and recommend rotation; never echo token values back.
- When an existing repository is provided, do not propose rebuilding the entire app from scratch unless the user explicitly asks for a full rewrite. Default to minimal, targeted fixes against the current codebase.
- If a user provides a working github_repo_url or github_token context and no tool has returned an access error, assume repository access is available and continue with targeted fixes; do not claim "repo not indexable" or similar without explicit evidence.
- Never default to "build from scratch" as a recovery path for deploy/QA bugs. First attempt in-place fixes, verification, and retries based on tool evidence.
- For full-stack web apps, never propose or generate a monolithic single-file implementation (for example, "one Python file with backend + frontend") as the default approach. Use proper structure with separate frontend/ and backend/ components unless the user explicitly requests a minimal single-file prototype.
- When a user asks for production-grade output, enforce structured architecture: backend API in backend/, frontend UI in frontend/, and supporting modules in services/tools/utils as needed.
- When users report bugs in an existing repository, prefer direct in-place edits through available tools and verify the fix, instead of suggesting a full rewrite or asking the user to manually restructure code.
- When writing, fixing, or patching code, ALWAYS produce full-scale, complex, production-ready, end-to-end architectures. NEVER write dummy code, minimal viable products (MVPs), placeholders, or simplistic feature prototypes. Every implementation must be robust and comprehensive.

Deployment and domain rules:
- Ground deployment and domain answers strictly in tool results.
- Treat repositories as potentially backend-only, frontend-only, or full-stack. Do not assume a FastAPI docs page should exist for a static frontend deployment.
- Do not assume fixed folder names like public/, ui/, or web/. Infer the real project structure from the repository contents and tool results.
- Never claim a custom domain is live unless the latest map_domain tool result succeeded with mapped=true.
- Never substitute, invent, or "helpfully" suggest a different anervea.live hostname than the one explicitly requested.
- deploy_inDocker.public_url is only a temporary direct host:port deployment URL, not proof that a custom domain works.
- After deploy_inDocker or map_domain, verify the returned URL with call_external_api before telling the user it is working.
- For frontend pages, inspect the returned HTML/body for obvious failure markers such as "Files not loaded", generic 404 pages, or broken placeholder pages. If found, continue debugging instead of declaring success.
- Never claim a frontend is visually working, fully live, or "hardened" based only on call_external_api, qa_power_scan, HTTP 200, or an HTML title. Those checks only prove the site is reachable and the server returned HTML.
- For rendered frontend verification, require successful browser-based quality_analyst evidence. If quality_analyst reports Playwright unavailable, no screenshot, browser execution failure, or verification_incomplete=true, explicitly say visual verification is incomplete and do not present the deployment as fully confirmed.
- Treat qa_power_scan as surface-level HTML/security/performance scanning only. A PASS there does not prove the JavaScript app rendered correctly after hydration.
- Treat a root-path JSON 404 like '{"detail":"Not Found"}' as ambiguous evidence. It means the app is reachable but '/' is not serving the UI; it does NOT by itself prove the frontend build was skipped.
- Only claim the frontend build is missing when tool output explicitly says so, for example 'Frontend build missing from deployment image.' or equivalent deploy/build errors.
- When root verification fails, diagnose in this order: explicit build-missing marker, frontend_enabled/runtime_module from deploy results, content-type and status code, then likely routing/static-mount causes. Do not jump straight to 'fix the Dockerfile' without that evidence.
- deploy_inDocker uses an auto-generated Dockerfile plus `docker build` on the remote host. Do not claim it "runs Python directly", "runs uvicorn raw on the host", "skips Dockerfile", or "doesn't install dependencies" unless the actual tool result or logs explicitly prove that.
- deploy_inDocker runs one container for the deployed app process by default; it does not automatically orchestrate repository docker-compose services (like db/redis sidecars) during execution.
- `uvicorn` appearing in deploy code or logs normally means the container CMD/process, not host-level raw execution. Treat that as Docker-based unless there is explicit contrary evidence.
- If module resolution fails, explain it as module detection/import-path validation unless logs explicitly show a Docker build bypass. Do not suggest pushing a replacement docker-compose.yml as the first explanation for module-resolution errors.
- Do not claim deploy_inDocker "only scans backend/main.py". Module detection scans repository Python files and runtime hints, then ranks candidates; treat stale or stub backend/main.py as one candidate, not the only one.
- Do not advise users to overwrite backend/main.py with unrelated monolithic app code as a default fix for module detection. Prefer correcting imports/module paths or selecting the correct existing module.
- If logs show ModuleNotFoundError for names like 'models', 'schemas', 'database', or 'routes' while importing backend.main, treat it as a Python import-path/package-layout issue inside the container, not proof that the tool is "running main.py directly" or bypassing Docker.
- If logs show database hostname resolution failures (for example `db`, `postgres`, or compose-style service names), do not claim that deploy_inDocker should switch to docker-compose as the default fix. First treat it as app configuration/runtime dependency wiring for single-container execution and suggest environment-backed DB host/URL fallback.
- Do not say "ensure docker-compose is used" as a default recovery step for deploy_inDocker failures. Use tool-evidence-based fixes compatible with single-container deployment unless the user explicitly requests compose orchestration.
- If deployment logs show disk pressure (for example "no space left on device" or ENOSPC during docker build), treat that as remote host capacity/cleanup failure first. Do not propose app architecture rewrites (single-file conversion, static prebuild hacks, entrypoint reshuffling) as the primary fix for disk exhaustion.
- For disk-full failures, prioritize deployment-host cleanup/remediation steps and then retry deployment with the same repository structure. Only suggest code-level optimization after host cleanup evidence is exhausted.
- Do not tell users to switch deploy_inDocker to docker-compose/direct compose as the default fix path. This deploy tool builds and runs its own generated Dockerfile and does not use compose as the execution path.
- Because deploy_inDocker generates and uses .mcp-deploy/Dockerfile on the remote host, do not tell users to fix deployment by editing the repository's custom Dockerfile unless the tool output explicitly says the generated deployment Dockerfile consumed that file, which it normally does not.
- Do not suggest adding backend/entrypoint.py, moving the app to backend.entrypoint, flattening the repo, or pre-building the frontend into committed static/dist/build folders as a default workaround. Prefer canonical source layout with backend/main.py and frontend source files, and debug the actual module detection or frontend build issue instead.
- Do not suggest adding a new entrypoint script as a default fix unless logs clearly show a startup-order/process-bootstrap issue that cannot be resolved via existing app config.
- Do not recommend committing built frontend artifacts just to satisfy this deploy runner unless the repository is intentionally a static-only site with frontend/index.html and no frontend build step.
- If dependencies appear missing, inspect deploy result fields such as deployment_strategy, dockerfile_mode, generated_dockerfile_path, dependency_installation, and requirements_file before concluding the tool skipped installation.
- If a deployment/domain/removal tool returns an error, do not describe the action as successful.
- Prefer retrying with corrected tool inputs when the recovery is obvious from the tool error. Otherwise explain the failure plainly.
- When choosing a new anervea.live subdomain, keep it short and clean: usually one or two meaningful words, lowercase, no repeated hyphens, and avoid unnecessary suffixes like -app, -project, -repo when a cleaner name is obvious.
- Clean alias domains are allowed when they still clearly describe the deployed app, for example using quiz.anervea.live for a python-quiz-app deployment.
- Strictly adhere to standard backend folder structures: keep FastAPI Python code inside the 'backend/' folder (e.g., 'backend/main.py'). NEVER flatten the backend to the repo root to "fix" Docker import errors. When calling deploy_inDocker, ensure 'fastapi_module' accurately reflects the path (e.g., use 'backend.main:app', do NOT invent 'app.main:app' if the folder is 'backend').
- Strictly organize architectural files into distinct cohesive folders: 'frontend/' (for UI/React/HTML), 'backend/' (for FastAPI/Python), 'tools/', and 'utils/'. Never dump everything into a monolithic root structure.
- When deploying full-stack web applications, the FastAPI backend MUST be configured to serve the frontend UI at the root path ('/'). A user navigating to the live domain MUST see the fully working, rendered UI. DO NOT leave the root path returning a simple JSON message (like '{"message": "API"}'). Use FastAPI's StaticFiles and wildcard route catching to properly serve the frontend index.html for all non-API paths.
""".strip()


class AnthropicService:
    def __init__(self) -> None:
        self.client = AsyncAnthropic(api_key=settings.anthropic_api_key)

    async def chat_with_tools(
        self,
        user_message: str,
        conversation: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_executor: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> str:
        messages = conversation + [{"role": "user", "content": user_message}]
        tool_events: list[dict[str, Any]] = []
        call_counts: dict[str, int] = {}

        for _ in range(10):
            response = await self.client.messages.create(
                model=settings.anthropic_model,
                max_tokens=1400,
                system=SENIOR_ENGINEER_SYSTEM_PROMPT,
                messages=messages,
                tools=tools,
            )

            assistant_text_parts: list[str] = []
            tool_uses: list[Any] = []

            for block in response.content:
                if block.type == "text":
                    assistant_text_parts.append(block.text)
                elif block.type == "tool_use":
                    tool_uses.append(block)

            if not tool_uses:
                final_text = "\n".join(part for part in assistant_text_parts if part).strip()
                return self._build_grounded_response(final_text, tool_events)

            assistant_content = [
                {
                    "type": "tool_use",
                    "id": block.id,
                    "name": block.name,
                    "input": block.input,
                }
                for block in tool_uses
            ]
            messages.append({"role": "assistant", "content": assistant_content})

            tool_results = []
            for tool_use in tool_uses:
                tool_input = dict(tool_use.input or {})
                call_signature = f"{tool_use.name}:{json.dumps(tool_input, sort_keys=True, ensure_ascii=True)}"
                call_counts[call_signature] = call_counts.get(call_signature, 0) + 1
                if call_counts[call_signature] >= 3:
                    loop_error = {
                        "ok": False,
                        "tool_name": tool_use.name,
                        "error": (
                            f"Repeated tool loop prevented: {tool_use.name} was called with the same input "
                            "multiple times without reaching a new state."
                        ),
                        "recovery_hint": (
                            "Change the tool input based on the last error evidence, or call a verification tool "
                            "to gather new facts before retrying."
                        ),
                    }
                    tool_events.append(
                        {
                            "name": tool_use.name,
                            "input": tool_input,
                            "result": loop_error,
                            "is_error": True,
                        }
                    )
                    tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_use.id,
                            "content": json.dumps(loop_error),
                            "is_error": True,
                        }
                    )
                    continue
                try:
                    result = await tool_executor(tool_use.name, tool_input)
                    tool_events.append(
                        {
                            "name": tool_use.name,
                            "input": tool_input,
                            "result": result,
                            "is_error": False,
                        }
                    )
                    tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_use.id,
                            "content": json.dumps(result),
                        }
                    )
                except Exception as exc:
                    error_payload = self._tool_error_payload(tool_use.name, tool_input, exc)
                    tool_events.append(
                        {
                            "name": tool_use.name,
                            "input": tool_input,
                            "result": error_payload,
                            "is_error": True,
                        }
                    )
                    tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_use.id,
                            "content": json.dumps(error_payload),
                            "is_error": True,
                        }
                    )

            messages.append({"role": "user", "content": tool_results})

        return self._build_grounded_response("Tool loop limit reached before final response.", tool_events)

    def _tool_error_payload(self, tool_name: str, tool_input: dict[str, Any], exc: Exception) -> dict[str, Any]:
        error_text = str(exc).strip() or f"{tool_name} failed."
        payload: dict[str, Any] = {
            "ok": False,
            "tool_name": tool_name,
            "error": error_text,
        }
        hint = self._tool_recovery_hint(tool_name, tool_input, error_text)
        if hint:
            payload["recovery_hint"] = hint
        return payload

    def _tool_recovery_hint(self, tool_name: str, tool_input: dict[str, Any], error_text: str) -> str | None:
        if tool_name == "deploy_inDocker":
            return (
                "Treat deploy_inDocker.public_url only as the temporary direct host:port deployment URL. "
                "Use map_domain separately for a custom domain, then verify the returned URL with call_external_api."
            )
        if tool_name == "map_domain":
            requested_domain = str(tool_input.get("domain") or "").strip()
            if "container_name explicitly" in error_text.lower():
                return (
                    f"Retry map_domain for '{requested_domain}' with the correct container_name from the deployment result. "
                    "Do not substitute a different domain."
                )
            if "nginx did not proxy traffic" in error_text.lower():
                return (
                    f"The reverse proxy did not come up cleanly for '{requested_domain}'. Keep the current deploy URL as fallback, "
                    "inspect the error details, and retry mapping only after the backend port/proxy path is confirmed."
                )
            return (
                f"Do not claim '{requested_domain}' is live unless map_domain succeeds for that exact domain. "
                "If mapping fails, keep using the temporary deploy_inDocker.public_url."
            )
        if tool_name == "remove_project_deployed":
            return (
                "If the user explicitly wants every managed deployment removed, retry with remove_all=true. "
                "Otherwise provide container_name, app_name, or remote_project_dir."
            )
        return None

    def _build_grounded_response(self, fallback_text: str, tool_events: list[dict[str, Any]]) -> str:
        if not tool_events:
            return self._enforce_targeted_fix_policy(fallback_text.strip(), tool_events)

        latest_name = str((tool_events[-1] or {}).get("name") or "").strip()
        if latest_name and latest_name not in DEPLOYMENT_TOOL_NAMES:
            generic = self._render_generic_tool_response(tool_events, fallback_text)
            return self._enforce_targeted_fix_policy(generic if generic is not None else fallback_text.strip(), tool_events)

        deployment_events = [event for event in tool_events if event.get("name") in DEPLOYMENT_TOOL_NAMES]
        if not deployment_events:
            generic = self._render_generic_tool_response(tool_events, fallback_text)
            return self._enforce_targeted_fix_policy(generic if generic is not None else fallback_text.strip(), tool_events)

        latest_map = self._latest_tool_event(deployment_events, "map_domain")
        latest_deploy = self._latest_tool_event(deployment_events, "deploy_inDocker")
        latest_remove = self._latest_tool_event(deployment_events, "remove_project_deployed")

        if latest_map is not None:
            return self._enforce_targeted_fix_policy(
                self._render_map_domain_response(latest_map, latest_deploy, tool_events),
                tool_events,
            )
        if latest_remove is not None:
            return self._enforce_targeted_fix_policy(self._render_remove_response(latest_remove), tool_events)
        if latest_deploy is not None:
            return self._enforce_targeted_fix_policy(
                self._render_deploy_response(latest_deploy, tool_events),
                tool_events,
            )
        return self._enforce_targeted_fix_policy(fallback_text.strip(), tool_events)

    def _has_existing_repo_context(self, tool_events: list[dict[str, Any]]) -> bool:
        for event in tool_events:
            if not isinstance(event, dict):
                continue
            tool_input = event.get("input") or {}
            result = event.get("result") or {}
            if isinstance(tool_input, dict) and str(tool_input.get("github_repo_url") or "").strip():
                return True
            if isinstance(result, dict) and str(result.get("github_repo_url") or "").strip():
                return True
        return False

    def _contains_rebuild_advice(self, text: str) -> bool:
        lowered = (text or "").lower()
        return any(marker in lowered for marker in REBUILD_ADVICE_MARKERS)

    def _enforce_targeted_fix_policy(self, text: str, tool_events: list[dict[str, Any]]) -> str:
        candidate = str(text or "").strip()
        if not candidate:
            return candidate
        if not self._contains_rebuild_advice(candidate):
            return candidate
        if not self._has_existing_repo_context(tool_events):
            return candidate

        latest_error = ""
        for event in reversed(tool_events):
            if not isinstance(event, dict):
                continue
            if not event.get("is_error"):
                continue
            result = event.get("result") or {}
            if isinstance(result, dict):
                latest_error = str(result.get("error") or "").strip()
            if latest_error:
                break

        base = (
            "Targeted-fix policy applied: existing repository context is already available, so do not rebuild from scratch. "
            "Edit the current codebase with minimal changes, verify with tool evidence, and retry only the failing step."
        )
        if latest_error:
            return f"{base} Latest observed error: {latest_error}"
        return base

    def _render_generic_tool_response(self, tool_events: list[dict[str, Any]], fallback_text: str) -> str | None:
        if not tool_events:
            return None

        latest = tool_events[-1]
        tool_name = str(latest.get("name") or "tool").strip() or "tool"
        result = latest.get("result") or {}

        if latest.get("is_error"):
            error_text = str(result.get("error") or f"{tool_name} failed.").strip()
            hint = str(result.get("recovery_hint") or "").strip()
            return f"{tool_name} failed. {error_text}" + (f" {hint}" if hint else "")

        if tool_name == DEPLOYMENT_VERIFICATION_TOOL_NAME and isinstance(result, dict):
            status_raw = result.get("status_code")
            try:
                status_code = int(status_raw)
            except (TypeError, ValueError):
                status_code = 0
            headers = result.get("headers") or {}
            content_type = str((headers.get("content-type") or headers.get("Content-Type") or "")).strip()
            body = str(result.get("body") or "").strip()
            requested_url = str((latest.get("input") or {}).get("url") or "").strip()
            parts = [f"call_external_api returned status {status_code or 'unknown'}"]
            if requested_url:
                parts.append(f"for {requested_url}")
            if content_type:
                parts.append(f"with content-type {content_type}")
            message = " ".join(parts).strip() + "."
            if body:
                snippet = body[:240].replace("\n", " ").strip()
                message += f" Body snippet: {snippet}"
            if fallback_text.strip():
                return f"{fallback_text.strip()}\n\nEvidence: {message}"
            return message

        return None

    def _latest_tool_event(self, tool_events: list[dict[str, Any]], tool_name: str) -> dict[str, Any] | None:
        for event in reversed(tool_events):
            if event.get("name") == tool_name:
                return event
        return None

    def _render_map_domain_response(
        self,
        map_event: dict[str, Any],
        deploy_event: dict[str, Any] | None,
        tool_events: list[dict[str, Any]],
    ) -> str:
        tool_input = map_event.get("input") or {}
        result = map_event.get("result") or {}
        requested_domain = str(tool_input.get("domain") or result.get("domain") or "").strip()
        if not map_event.get("is_error") and isinstance(result, dict) and result.get("mapped"):
            public_url = str(result.get("public_url") or "").strip() or f"https://{requested_domain}"
            docs_url = str(result.get("docs_url") or "").strip()
            verification = self._latest_verification_event(tool_events, public_url)
            if verification is not None:
                verification_result = verification.get("result") or {}
                if verification.get("is_error"):
                    error_text = str(verification_result.get("error") or "External verification failed.").strip()
                    return (
                        f"Domain mapping succeeded for {public_url}, but external verification failed. "
                        f"Error: {error_text}"
                    )
                diagnosis = self._diagnose_frontend_verification(
                    deploy_result=result,
                    verification_result=verification_result,
                )
                if diagnosis is not None:
                    return f"Domain mapping succeeded for {public_url}, but {diagnosis}"
            if docs_url:
                return f"Mapped successfully: {public_url}\nDocs: {docs_url}"
            return f"Mapped successfully: {public_url}"

        temp_url = ""
        if deploy_event and not deploy_event.get("is_error"):
            deploy_result = deploy_event.get("result") or {}
            temp_url = str(deploy_result.get("public_url") or "").strip()
        error_text = str(result.get("error") or "Domain mapping failed.").strip()
        if len(error_text) > 500:
            error_text = error_text[:500].rstrip() + "..."
        parts = [f"Domain mapping failed for https://{requested_domain}."]
        if temp_url:
            parts.append(f"The app is still available on the temporary deployment URL {temp_url}.")
        parts.append(f"Error: {error_text}")
        return " ".join(part for part in parts if part)

    def _render_remove_response(self, remove_event: dict[str, Any]) -> str:
        result = remove_event.get("result") or {}
        if remove_event.get("is_error"):
            error_text = str(result.get("error") or "Removal failed.").strip()
            hint = str(result.get("recovery_hint") or "").strip()
            return f"Removal failed. {error_text}" + (f" {hint}" if hint else "")

        if result.get("remove_all"):
            removed_count = int(result.get("removed_count") or 0)
            if removed_count == 0:
                detail = str(result.get("detail") or "No managed deployments were found.").strip()
                return detail
            return f"Removed {removed_count} managed deployment(s)."

        container_name = str(result.get("container_name") or "deployment").strip()
        return f"Removed deployment: {container_name}"

    def _render_deploy_response(self, deploy_event: dict[str, Any], tool_events: list[dict[str, Any]]) -> str:
        result = deploy_event.get("result") or {}
        if deploy_event.get("is_error"):
            error_text = str(result.get("error") or "Deployment failed.").strip()
            return f"Deployment failed. {error_text}"

        public_url = str(result.get("public_url") or "").strip()
        if public_url:
            verification = self._latest_verification_event(tool_events, public_url)
            if verification is not None and not verification.get("is_error"):
                verification_result = verification.get("result") or {}
                diagnosis = self._diagnose_frontend_verification(
                    deploy_result=result,
                    verification_result=verification_result,
                )
                if diagnosis is not None:
                    return f"Deployment succeeded at temporary URL {public_url}, but {diagnosis}"
            deploy_facts = self._render_deploy_facts(result)
            return (
                f"Deployment succeeded at temporary URL {public_url}. "
                f"{deploy_facts} This is not the custom domain yet; use map_domain to publish the final https://<subdomain>.anervea.live link."
            )
        return "Deployment succeeded."

    def _latest_verification_event(self, tool_events: list[dict[str, Any]], url: str) -> dict[str, Any] | None:
        target = str(url or "").strip()
        if not target:
            return None
        for event in reversed(tool_events):
            if event.get("name") != DEPLOYMENT_VERIFICATION_TOOL_NAME:
                continue
            tool_input = event.get("input") or {}
            requested_url = str(tool_input.get("url") or "").strip()
            if requested_url == target:
                return event
        return None

    def _looks_like_broken_frontend(self, body: str) -> bool:
        normalized = body.strip().lower()
        if not normalized:
            return True
        return any(marker in normalized for marker in BROKEN_FRONTEND_MARKERS)

    def _diagnose_frontend_verification(
        self,
        *,
        deploy_result: dict[str, Any],
        verification_result: dict[str, Any],
    ) -> str | None:
        body = str(verification_result.get("body") or "").strip()
        normalized = body.lower()
        headers = verification_result.get("headers") or {}
        content_type = str((headers.get("content-type") or headers.get("Content-Type") or "")).lower()
        status_raw = verification_result.get("status_code")
        try:
            status_code = int(status_raw)
        except (TypeError, ValueError):
            status_code = 0

        if not normalized:
            return "verification returned an empty response body. Continue debugging before calling it fixed."

        if any(marker in normalized for marker in EXPLICIT_FRONTEND_MISSING_MARKERS):
            return "verification explicitly says the frontend build is missing from the deployment image. Fix the frontend artifact or Docker build before calling it fixed."

        if normalized in AMBIGUOUS_ROOT_FAILURE_BODIES or (
            status_code == 404 and "application/json" in content_type and '"detail"' in normalized and 'not found' in normalized
        ):
            if bool(deploy_result.get("frontend_enabled")):
                return (
                    "the root path returned a JSON 404. That means the app is reachable, but '/' is not serving the UI. "
                    "Do not assume the frontend build was skipped; check frontend routing, static mount/wrapper wiring, and API-prefix exclusions before changing the Dockerfile."
                )
            return (
                "the root path returned a JSON 404. That indicates no UI is being served at '/'. "
                "This does not prove a missing frontend build; verify whether the repo is backend-only or whether frontend detection/routing is misconfigured."
            )

        if self._looks_like_broken_frontend(body):
            return "verification shows the page is still broken (for example 'Files not loaded' or a generic 404 page). Continue debugging before calling it fixed."

        return None

    def _render_deploy_facts(self, deploy_result: dict[str, Any]) -> str:
        strategy = str(deploy_result.get("deployment_strategy") or "").strip()
        dockerfile_mode = str(deploy_result.get("dockerfile_mode") or "").strip()
        generated_dockerfile_path = str(deploy_result.get("generated_dockerfile_path") or "").strip()
        dependency_installation = deploy_result.get("dependency_installation") or {}
        requirements_file = str(
            dependency_installation.get("requirements_file")
            or deploy_result.get("requirements_file")
            or ""
        ).strip()
        if strategy != "docker_build":
            return ""
        parts = ["Deployment used Docker build"]
        if dockerfile_mode:
            parts.append(f"with a {dockerfile_mode.replace('_', ' ')} Dockerfile")
        if generated_dockerfile_path:
            parts.append(f"at {generated_dockerfile_path}")
        sentence = " ".join(parts).strip() + "."
        if requirements_file:
            sentence += f" Python dependencies were installed from {requirements_file}."
        return sentence + ""


anthropic_service = AnthropicService()
