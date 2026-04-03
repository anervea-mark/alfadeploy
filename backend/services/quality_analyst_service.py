"""
Quality Analyst Service  — Production Grade
============================================
• Visits a real website using Playwright (headless Chromium)
• Runs in a ThreadPoolExecutor to avoid FastAPI async-loop conflict
• Executes test steps precisely (click, wait, scroll, type, verify)
• Captures before/after screenshots per test case
• Evaluates PASS/FAIL HONESTLY using Claude Vision (strict prompt)
• Generates a formatted PDF report (Excel-style table)
• Stores the full report so feedback_mechanism can retrieve it
• On FAIL + github_repo_url → triggers github_integretion with QA_REPORT.md
"""

from __future__ import annotations

import base64
import concurrent.futures
import io
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse
from uuid import uuid4

import httpx

from ..config import get_settings
from .local_mcp_service import run_local_mcp_tool, store_message_record

settings = get_settings()

# Directory to store generated PDF reports
REPORTS_DIR = Path(__file__).resolve().parents[2] / "data" / "qa_reports"
REPORTS_DIR.mkdir(parents=True, exist_ok=True)
PLAYWRIGHT_BROWSERS_DIR = Path(__file__).resolve().parents[2] / "data" / "playwright-browsers"
PLAYWRIGHT_BROWSERS_DIR.mkdir(parents=True, exist_ok=True)

PLAYWRIGHT_MISSING_PATTERNS = (
    "executable doesn't exist",
    "playwright install",
    "chromium_headless_shell",
    "browser executable",
    "failed to launch",
    "not found",
    "missing",
    # 
)
BLACK_SCREEN_STYLE_PATTERNS = (
    "background:#000",
    "background: #000",
    "background:black",
    "background: black",
    "background-color:#000",
    "background-color: #000",
    "background-color:black",
    "background-color: black",
)


# ============================================================================
# Data models
# ============================================================================

@dataclass
class TestCaseResult:
    test_case_id: str
    module: str
    test_scenario: str
    prerequisite: str
    test_steps: str
    expected_result: str
    actual_result: str = ""
    status: str = "NOT_RUN"      # PASS | FAIL | ERROR | NOT_RUN
    remarks: str = ""
    fix_applied: str = ""        # Populated after github rewrite
    console_logs: list[str] = field(default_factory=list) # DOM/Network errors for patching
    screenshot_b64: str = ""     # base64 PNG – excluded from JSON storage


@dataclass
class QualityReport:
    report_id: str = field(default_factory=lambda: str(uuid4()))
    run_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    url: str = ""
    total: int = 0
    passed: int = 0
    failed: int = 0
    errors: int = 0
    not_run: int = 0
    pass_rate: float = 0.0
    overall_status: str = "NOT_RUN"   # PASSED | FAILED | ERROR
    results: list[TestCaseResult] = field(default_factory=list)
    github_push: dict[str, Any] = field(default_factory=dict)
    excel_path: str = ""                 # Absolute path to generated Excel


# ============================================================================
# URL extraction
# ============================================================================

def _parse_prerequisite_url(prerequisite: str, fallback: str) -> str:
    matches = re.findall(r"https?://[^\s,)>\]]+", prerequisite)
    return matches[0].rstrip(".,)") if matches else fallback


# ============================================================================
# Claude Vision — STRICT evaluation (no sugar-coating)
# ============================================================================

_VISION_SYSTEM = """You are a CRITICAL, senior QA analyst and code reviewer using REAL browser testing.
You will be given a screenshot taken AFTER executing test steps on a live website.

YOUR JOB: Determine honestly whether the feature is TRULY implemented and working correctly.

VISUAL CHECKS (must follow ALL):
1. Base your verdict ONLY on what is actually visible in the screenshot.
2. If the core content area (e.g., game canvas, data table, main panel) appears blank, empty, unrendered, or stuck → FAIL.
3. If the page shows a clear error message, spinner, or missing components → FAIL.
4. If the expected element/text/state is functionally and visually complete → YES to visual check.

LOGIC CORRECTNESS CHECKS (Ask these questions):
5. Does the data shown look REAL or like MOCK/PLACEHOLDER data? (e.g., "test", "sample", "placeholder", "null", hardcoded values)
   - If mock: FAIL (feature not truly implemented)
6. Are there DEBUG artifacts visible? (e.g., console logs, debug info, dump data, stack traces visible on UI)
   - If yes: FAIL (not production-ready)
7. Does the feature actually RESPOND to the test steps? Or is the state UNCHANGED?
   - If unchanged: FAIL (feature not working)
8. Is this a STUB/SKELETON implementation? (e.g., "coming soon", disabled button, greyed out, no data processing)
   - If yes: FAIL (feature not shipped)
9. Can you verify the logic chain? (e.g., form submitted → data processed → result displayed)
   - If broken chain: FAIL (incomplete implementation)

BROWSER CONSOLE ERRORS:
10. If BROWSER CONSOLE ERRORS are provided, use them to explain the technical failure.
    - Errors indicate broken logic → FAIL
    - Even if UI looks OK but errors exist → FAIL (hidden bug)
    - if cons

FINAL VERDICT:
- PASS: Visual check YES AND all logic/debug checks OK AND no console errors
- FAIL: Any of above checks fail, OR visual OK but suspicious mock/debug artifacts, OR logic chain broken, OR feature just appears done but isn't really

REMARKS FORMAT (required):
Include: Ability to Reproduce (Always/Intermittently) | Severity (Low/Medium/High/Critical) | Root cause

Be specific and skeptical. Don't accept fake implementations.

Reply with JSON ONLY (no markdown):
{"status": "PASS" or "FAIL", "actual_result": "exact description of what is visible + any suspicious patterns", "remarks": "simple explanation with Ability to Reproduce, Severity, and root cause"}"""


def _detect_incomplete_implementation(
    console_logs: list[str] | None = None,
    step_logs: list[str] | None = None,
) -> tuple[bool, str]:
    """
    Detect red flags indicating feature is NOT truly implemented.
    Returns (has_red_flags, details_string)
    """
    all_logs = []
    if console_logs:
        all_logs.extend(console_logs)
    if step_logs:
        all_logs.extend(step_logs)
    
    combined = "\n".join(all_logs).lower()
    
    red_flags = []
    
    # Debug artifact detection
    debug_patterns = [
        "console.log", "debugger", "debug:", "todo:", "fixme:",
        "stub implementation", "not implemented", "coming soon",
        "mock data", "test data", "placeholder", "dummy",
        "hard[- ]coded", "temp[- ]fix", "temporary", "hack:",
    ]
    for pattern in debug_patterns:
        if pattern in combined:
            red_flags.append(f"Debug artifact: '{pattern}' detected")
    
    # Incomplete/skeleton indicators
    skeleton_patterns = [
        "undefined", "null", "not found", "not ready", "disabled",
        "greyed out", "coming soon", "under construction", "wip",
        "work in progress",
    ]
    for pattern in skeleton_patterns:
        if pattern in combined and "status" in combined:  # Avoid false positives
            red_flags.append(f"Skeleton indicator: '{pattern}' found")
    
    # Logic broken indicators
    error_types = [
        "uncaught error", "exception", "typeerror", "referenceerror",
        "syntaxerror", "failed to", "error:", "failed parsing",
        "connection refused", "timeout", "404 not found", "500",
    ]
    error_count = sum(1 for pattern in error_types if pattern in combined)
    if error_count > 0:
        red_flags.append(f"{error_count} error type(s) detected in logs")
    
    details = " | ".join(red_flags) if red_flags else "No red flags detected"
    return len(red_flags) > 0, details


def _analyze_action_effect(
    test_steps: str,
    step_logs: list[str],
) -> tuple[bool, str]:
    """
    Verify that actions described in test steps actually had an observable effect.
    Returns (logic_is_sound, explanation)
    
    Checks if:
    - Form submitted → acknowledged in logs
    - Click performed → state changed in logs
    - Data entered → processing/result in logs
    """
    steps_lower = test_steps.lower()
    logs_lower = "\n".join(step_logs).lower()
    
    issues = []
    
    # Check for action-result pairs
    action_keywords = ["click", "submit", "send", "type", "enter", "fill", "delete", "save"]
    result_indicators = ["success", "loaded", "submitted", "error", "response", "processed", "found", "created"]
    
    has_action = any(keyword in steps_lower for keyword in action_keywords)
    has_result = any(indicator in logs_lower for indicator in result_indicators)
    
    if has_action and not has_result:
        issues.append("Action described but no observable result/feedback in logs")
    
    # Check for state changes
    if "click" in steps_lower or "submit" in steps_lower:
        if "❌" in "\n".join(step_logs):  # Failure indicator
            issues.append("Action failed to execute")
    
    # Check for actual data transfer
    if "type" in steps_lower or "enter" in steps_lower:
        if "navigat" not in logs_lower and "loaded" not in logs_lower and "success" not in logs_lower:
            issues.append("Data entry without clear processing result")
    
    is_sound = len(issues) == 0
    explanation = " | ".join(issues) if issues else "Logic chain appears complete"
    return is_sound, explanation


def _extract_visible_text(html: str) -> str:
    without_scripts = re.sub(r"<script\b[^>]*>.*?</script>", " ", html, flags=re.IGNORECASE | re.DOTALL)
    without_styles = re.sub(r"<style\b[^>]*>.*?</style>", " ", without_scripts, flags=re.IGNORECASE | re.DOTALL)
    without_tags = re.sub(r"<[^>]+>", " ", without_styles)
    return re.sub(r"\s+", " ", without_tags).strip()


def _looks_like_black_screen_html(html: str) -> tuple[bool, str]:
    normalized = (html or "").lower()
    if not normalized:
        return False, ""

    visible_text = _extract_visible_text(html)
    has_canvas = "<canvas" in normalized
    black_background = any(pattern in normalized for pattern in BLACK_SCREEN_STYLE_PATTERNS)
    loading_only = any(token in visible_text.lower() for token in {"loading", "please wait", "initializing"})
    has_bundle_script = bool(re.search(r"<script[^>]+(?:src=|type=\"module\")", normalized))

    if has_canvas and black_background and len(visible_text) <= 20:
        return True, "Canvas-only page with black background and no meaningful visible text detected"
    if black_background and len(visible_text) == 0 and has_bundle_script:
        return True, "Black-background shell with JS bundle but no visible content detected"
    if black_background and loading_only and len(visible_text) <= 32:
        return True, "Black-background page appears stuck in loading state"
    return False, ""



def _claude_vision_eval(
    screenshot_b64: str,
    test_scenario: str,
    test_steps: str,
    expected_result: str,
    console_logs: list[str] | None = None,
) -> tuple[str, str, str]:
    """Returns (status, actual_result, remarks). Honest — no sugar-coating."""
    api_key = settings.anthropic_api_key
    if not api_key:
        return "ERROR", "Anthropic API key not configured.", ""
    if not screenshot_b64:
        return "ERROR", "No screenshot captured.", ""

    try:
        with httpx.Client(timeout=60.0) as client:
            resp = client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": settings.anthropic_model,
                    "max_tokens": 600,
                    "system": _VISION_SYSTEM,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": "image/png",
                                        "data": screenshot_b64,
                                    },
                                },
                                {
                                    "type": "text",
                                    "text": (
                                        f"Test Scenario: {test_scenario}\n\n"
                                        f"Steps executed:\n{test_steps}\n\n"
                                        f"Expected result: {expected_result}\n\n"
                                        f"Browser Console / JS Errors Captured During Execution:\n"
                                        f"{chr(10).join(console_logs) if console_logs else 'No errors captured.'}\n\n"
                                        "CRITICAL ANALYSIS CHECKLIST:\n"
                                        "□ Is the data shown REAL (from backend) or MOCK/PLACEHOLDER/TEST?\n"
                                        "□ Are there DEBUG artifacts visible (logs, debug info, stack traces)?\n"
                                        "□ Did the feature actually RESPOND to the test steps or is it UNCHANGED?\n"
                                        "□ Is this a STUB/SKELETON (coming soon, disabled, greyed out, no processing)?\n"
                                        "□ Can you trace the complete logic chain (input → processing → output)?\n"
                                        "□ Are there any console errors even if UI appears OK?\n\n"
                                        "Evaluate CRITICALLY what you see. Don't accept fake/incomplete implementations. Reply with JSON only."
                                    ),
                                },
                            ],
                        }
                    ],
                },
            )

        if resp.status_code != 200:
            return "ERROR", f"Vision API {resp.status_code}: {resp.text[:200]}", ""

        raw = "".join(
            b.get("text", "")
            for b in resp.json().get("content", [])
            if b.get("type") == "text"
        ).strip()

        # Strip accidental code fences
        raw = re.sub(r"^```[a-z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw).strip()

        parsed = json.loads(raw)
        status = str(parsed.get("status", "FAIL")).upper()
        if status not in {"PASS", "FAIL"}:
            status = "FAIL"
        return (
            status,
            str(parsed.get("actual_result", "")).strip(),
            str(parsed.get("remarks", "")).strip(),
        )

    except json.JSONDecodeError:
        return "ERROR", f"Vision returned non-JSON: {raw[:200]}", ""
    except Exception as exc:
        return "ERROR", f"Vision eval error: {exc}", ""


# ============================================================================
# Playwright browser — smart DOM interaction
# ============================================================================

def _smart_click(page: Any, target: str) -> None:
    """Try 10 DOM strategies to click a target. Raises on all failures."""
    escaped = re.escape(target)
    strategies = [
        # Exact role matches first (most reliable)
        lambda: page.get_by_role("tab", name=re.compile(escaped, re.I)).first.click(timeout=8_000),
        lambda: page.get_by_role("button", name=re.compile(escaped, re.I)).first.click(timeout=8_000),
        lambda: page.get_by_role("link", name=re.compile(escaped, re.I)).first.click(timeout=8_000),
        lambda: page.get_by_role("menuitem", name=re.compile(escaped, re.I)).first.click(timeout=6_000),
        lambda: page.get_by_role("option", name=re.compile(escaped, re.I)).first.click(timeout=5_000),
        # Text-based fallbacks
        lambda: page.get_by_text(target, exact=True).first.click(timeout=6_000),
        lambda: page.get_by_text(target, exact=False).first.click(timeout=6_000),
        # Attribute-based
        lambda: page.locator(f"[aria-label*='{target}' i]").first.click(timeout=5_000),
        lambda: page.locator(f"[title*='{target}' i]").first.click(timeout=5_000),
        lambda: page.locator(f"[placeholder*='{target}' i]").first.click(timeout=5_000),
        # CSS text
        lambda: page.locator(f"text={target}").first.click(timeout=5_000),
    ]
    last_exc: Exception | None = None
    for fn in strategies:
        try:
            fn()
            return
        except Exception as exc:
            last_exc = exc
    raise last_exc or RuntimeError(f"Could not click '{target}'")


def _extract_quoted(text: str) -> str | None:
    m = re.search(
        r"""['"\u2018\u2019\u201c\u201d\u2032]([^'"\u201c\u201d\u2032]+)['"\u2018\u2019\u201c\u201d\u2032]""",
        text,
    )
    return m.group(1).strip() if m else None


def _execute_steps_sync(page: Any, steps_text: str) -> list[str]:
    """
    Execute each test step precisely using Playwright sync API.
    Returns a log list of what happened at each step.
    """
    from playwright.sync_api import TimeoutError as PWTimeout  # noqa

    logs: list[str] = []
    lines = [l.strip() for l in steps_text.splitlines() if l.strip()]

    for raw_line in lines:
        # Strip "1.", "Step 2:", "2)" etc.
        step = re.sub(r"^(?:step\s*)?[\d]+[.):\-\s]+", "", raw_line, flags=re.I).strip()
        if not step:
            continue
        lower = step.lower()

        try:
            # ── CLICK / TAP / SELECT ─────────────────────────────────────────
            if re.match(r"^(click|tap|select|open|choose)\b", lower):
                target = _extract_quoted(step)
                if target:
                    page.wait_for_load_state("domcontentloaded", timeout=10_000)
                    _smart_click(page, target)
                    # Let the page settle
                    try:
                        page.wait_for_load_state("networkidle", timeout=8_000)
                    except PWTimeout:
                        page.wait_for_timeout(1_500)
                    logs.append(f"✅ Clicked: '{target}'")
                else:
                    logs.append(f"⚠️ Click step missing quoted target: {step}")

            # ── KEYBOARD (/ADVANCED CONTROLS) ─────────────────────────
            elif re.match(r"^(press|hold|repeat)\b", lower):
                key = _extract_quoted(step)
                if key:
                    if lower.startswith("press"):
                        page.keyboard.press(key)
                        page.wait_for_timeout(200)
                        logs.append(f"✅ Pressed key: '{key}'")
                    elif lower.startswith("hold"):
                        # e.g., "hold 'ArrowRight' for 1000ms"
                        duration_m = re.search(r"for\s+(\d+)\s*(ms|seconds|s)\b", step, re.I)
                        duration_ms = 1000
                        if duration_m:
                            val = int(duration_m.group(1))
                            unit = duration_m.group(2).lower()
                            duration_ms = val if unit == "ms" else val * 1000
                        
                        page.keyboard.down(key)
                        page.wait_for_timeout(duration_ms)
                        page.keyboard.up(key)
                        logs.append(f"✅ Held key: '{key}' for {duration_ms}ms")
                    elif lower.startswith("repeat"):
                        # e.g., "repeat 'Space' 3 times"
                        times_m = re.search(r"(\d+)\s*times\b", step, re.I)
                        times = int(times_m.group(1)) if times_m else 1
                        for _ in range(times):
                            page.keyboard.press(key)
                            page.wait_for_timeout(150)
                        logs.append(f"✅ Repeated key: '{key}' {times} times")
                else:
                    logs.append(f"⚠️ Keyboard step missing quoted key: {step}")

            # ── NAVIGATE / GO TO / VISIT ──────────────────────────────────
            elif re.match(r"^(navigate|go to|visit|load|open)\b", lower) and "http" in lower:
                url_m = re.search(r"https?://[^\s,)>\]]+", step)
                if url_m:
                    nav_url = url_m.group(0).rstrip(".,)")
                    page.goto(nav_url, wait_until="domcontentloaded", timeout=30_000)
                    try:
                        page.wait_for_load_state("networkidle", timeout=12_000)
                    except PWTimeout:
                        pass
                    logs.append(f"✅ Navigated: {nav_url}")
                else:
                    logs.append(f"⚠️ Navigate step has no URL: {step}")

            # ── WAIT ──────────────────────────────────────────────────────
            elif re.match(r"^wait\b", lower):
                target = _extract_quoted(step)
                if target:
                    try:
                        page.get_by_text(target, exact=False).first.wait_for(
                            state="visible", timeout=12_000
                        )
                        logs.append(f"✅ Waited for: '{target}'")
                    except PWTimeout:
                        logs.append(f"⚠️ Timeout waiting for '{target}', capturing anyway")
                elif "load" in lower or "page" in lower:
                    try:
                        page.wait_for_load_state("networkidle", timeout=10_000)
                    except PWTimeout:
                        pass
                    logs.append("✅ Waited for page load")
                else:
                    page.wait_for_timeout(2_000)
                    logs.append("✅ Waited 2s")

            # ── TYPE / FILL / ENTER ───────────────────────────────────────
            elif re.match(r"^(type|fill|enter|input|write)\b", lower):
                text_val = _extract_quoted(step)
                field_name = None
                # Try to find "into [field]" pattern
                into_m = re.search(r"\binto\b\s+(.+)", step, re.I)
                if into_m:
                    field_name = into_m.group(1).strip().strip("'\"")
                if text_val:
                    if field_name:
                        try:
                            page.get_by_placeholder(field_name).fill(text_val, timeout=5_000)
                            logs.append(f"✅ Typed '{text_val}' into placeholder '{field_name}'")
                        except Exception:
                            try:
                                page.get_by_label(field_name).fill(text_val, timeout=5_000)
                                logs.append(f"✅ Typed '{text_val}' into label '{field_name}'")
                            except Exception:
                                page.keyboard.type(text_val)
                                logs.append(f"✅ Keyboard-typed: '{text_val}'")
                    else:
                        focused = page.locator(":focus")
                        if focused.count() > 0:
                            focused.fill(text_val, timeout=5_000)
                        else:
                            page.keyboard.type(text_val)
                        logs.append(f"✅ Typed: '{text_val}'")
                else:
                    logs.append(f"⚠️ Type step missing quoted text: {step}")

            # ── SCROLL ────────────────────────────────────────────────────
            elif re.match(r"^scroll\b", lower):
                if "bottom" in lower:
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    logs.append("✅ Scrolled to bottom")
                elif "top" in lower:
                    page.evaluate("window.scrollTo(0, 0)")
                    logs.append("✅ Scrolled to top")
                else:
                    page.evaluate("window.scrollBy(0, 400)")
                    logs.append("✅ Scrolled down 400px")
                page.wait_for_timeout(600)

            # ── HOVER ─────────────────────────────────────────────────────
            elif re.match(r"^hover\b", lower):
                target = _extract_quoted(step)
                if target:
                    page.get_by_text(target, exact=False).first.hover(timeout=6_000)
                    page.wait_for_timeout(800)
                    logs.append(f"✅ Hovered: '{target}'")

            # ── CHECK / VERIFY / OBSERVE / VIEW / ASSERT ──────────────────
            # Assertion steps — screenshot captures the truth automatically
            elif re.match(r"^(check|verify|observe|view|confirm|ensure|assert|see|inspect|look|examine)\b", lower):
                page.wait_for_timeout(1_000)
                logs.append(f"📷 Assertion step (screenshot evaluates): {step}")

            # ── RELOAD / REFRESH ──────────────────────────────────────────
            elif re.match(r"^(reload|refresh)\b", lower):
                page.reload(wait_until="domcontentloaded", timeout=20_000)
                try:
                    page.wait_for_load_state("networkidle", timeout=10_000)
                except PWTimeout:
                    pass
                logs.append("✅ Page reloaded")

            # ── UNKNOWN ───────────────────────────────────────────────────
            else:
                page.wait_for_timeout(600)
                logs.append(f"ℹ️ Unrecognised step (paused 600ms): {step}")

        except PWTimeout:
            logs.append(f"⏱️ Timeout on: {step}")
        except Exception as exc:
            logs.append(f"❌ Step error [{type(exc).__name__}]: {step} — {str(exc)[:120]}")

    return logs


# ============================================================================
# Single test case runner — runs in ThreadPoolExecutor thread (no event loop)
# ============================================================================

def _run_single_test_in_thread(
    url: str,
    test_case: dict[str, Any],
    headless: bool,
) -> TestCaseResult:
    """Fully self-contained test case execution. Always runs in its own thread."""
    tc_id       = str(test_case.get("test_case_id", "UNKNOWN"))
    module      = str(test_case.get("module", ""))
    scenario    = str(test_case.get("test_scenario", ""))
    prereq      = str(test_case.get("prerequisite", ""))
    steps_text  = str(test_case.get("test_steps", ""))
    expected    = str(test_case.get("expected_result", ""))
    start_url   = _parse_prerequisite_url(prereq, url)

    try:
        from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout  # noqa
    except ImportError:
        return TestCaseResult(
            test_case_id=tc_id, module=module, test_scenario=scenario,
            prerequisite=prereq, test_steps=steps_text, expected_result=expected,
            status="ERROR",
            actual_result="Playwright not installed (pip install playwright && playwright install chromium)",
            remarks="MissingDependency",
        )

    screenshot_b64 = ""
    step_logs: list[str] = []
    console_logs: list[str] = []

    try:
        with sync_playwright() as pw:
            launch_args = [
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-setuid-sandbox",
                "--window-size=1280,900",
            ]
            browser = None
            try:
                _playwright_env()
                browser = pw.chromium.launch(headless=headless, args=launch_args)
            except Exception as launch_exc:
                error_msg = str(launch_exc).lower()
                # Detect browser binary missing (various error patterns)
                should_install_browsers = any([
                    "executable" in error_msg and ("doesn't exist" in error_msg or "not found" in error_msg),
                    "chromium" in error_msg and ("not found" in error_msg or "missing" in error_msg),
                    "playwright install" in str(launch_exc),
                    "chromium_headless_shell" in error_msg,
                    "failed to launch" in error_msg and ("browser" in error_msg or "chromium" in error_msg),
                ])
                
                if should_install_browsers:
                    # Self-heal QA runner infrastructure — install missing browser binaries
                    step_logs.append("⚠️ Playwright browser binaries missing — attempting auto-installation...")
                    install_ok, install_detail = _install_playwright_browsers()
                    if install_ok:
                        step_logs.append(f"✅ {install_detail} — retrying launch...")
                    else:
                        step_logs.append(f"⚠️ Browser installation had issues: {install_detail[:220]}")
                    browser = pw.chromium.launch(headless=headless, args=launch_args)
                else:
                    # Not a missing browser issue — re-raise
                    raise

            ctx = browser.new_context(
                viewport={"width": 1280, "height": 900},
                ignore_https_errors=True,
                user_agent=(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                ),
            )
            page = ctx.new_page()

            # ── Telemetry Capture Hooks ──────────────────────────────────
            page.on("console", lambda msg: console_logs.append(f"[{msg.type}] {msg.text}"))
            page.on("pageerror", lambda err: console_logs.append(f"[Exception] {str(err)}"))

            # ── Navigate to start URL ───────────────────────────────────
            step_logs.append(f"🌐 Navigating to: {start_url}")
            try:
                page.goto(start_url, wait_until="domcontentloaded", timeout=30_000)
                try:
                    page.wait_for_load_state("networkidle", timeout=15_000)
                except PWTimeout:
                    page.wait_for_timeout(2_000)
                step_logs.append(f"✅ Page loaded: {page.title() or start_url}")
            except PWTimeout:
                step_logs.append(f"⚠️ Load timeout for {start_url} — capturing partial state")
            except Exception as nav_exc:
                step_logs.append(f"❌ Navigation error: {nav_exc}")

            # ── Execute all test steps ──────────────────────────────────
            step_logs.extend(_execute_steps_sync(page, steps_text))

            # ── Final settle ────────────────────────────────────────────
            try:
                page.wait_for_load_state("networkidle", timeout=5_000)
            except PWTimeout:
                page.wait_for_timeout(1_500)

            # ── Screenshot ──────────────────────────────────────────────
            screenshot_bytes = page.screenshot(
                full_page=False,
                type="png",
            )
            screenshot_b64 = base64.b64encode(screenshot_bytes).decode("ascii")
            step_logs.append("📷 Screenshot captured")

            ctx.close()
            browser.close()

    except Exception as exc:
        return TestCaseResult(
            test_case_id=tc_id, module=module, test_scenario=scenario,
            prerequisite=prereq, test_steps=steps_text, expected_result=expected,
            status="ERROR",
            actual_result=f"Browser execution failed: {exc}",
            remarks=type(exc).__name__,
            screenshot_b64=screenshot_b64,
            console_logs=console_logs,
        )

    # ── Claude Vision evaluation ────────────────────────────────────────
    status, actual_result, remarks = _claude_vision_eval(
        screenshot_b64=screenshot_b64,
        test_scenario=scenario,
        test_steps=steps_text,
        expected_result=expected,
        console_logs=console_logs,
    )

    # ── Red flag detection (incomplete implementation check) ─────────────
    has_red_flags, red_flag_details = _detect_incomplete_implementation(
        console_logs=console_logs,
        step_logs=step_logs,
    )
    
    # ── Logic chain analysis (is the action actually having an effect?) ───
    logic_sound, logic_explanation = _analyze_action_effect(steps_text, step_logs)
    
    if has_red_flags and status == "PASS":
        # Claude said PASS but we detected red flags → suspicious
        # Mark as FAIL with explanation
        status = "FAIL"
        remarks = (
            f"{remarks}\n\n⚠️ SUSPICIOUS PASS: Red flags detected despite passing vision check:\n"
            f"{red_flag_details}\n"
            f"This suggests the implementation may be incomplete or using mock/debug code."
        )
    elif has_red_flags and status == "FAIL":
        # Already FAIL, but augment remarks with specific red flags
        remarks = f"{remarks}\n\nRed flags found: {red_flag_details}"
    
    if not logic_sound:
        # Logic chain broken — add to remarks
        status = "FAIL" if status == "PASS" else status
        remarks = f"{remarks}\n\n⚠️ LOGIC ISSUE: {logic_explanation}"

    # Attach step log to remarks (truncate if very long)
    step_summary = "\n".join(step_logs)
    full_remarks = f"{remarks}\n\nStep log:\n{step_summary}"

    return TestCaseResult(
        test_case_id=tc_id,
        module=module,
        test_scenario=scenario,
        prerequisite=prereq,
        test_steps=steps_text,
        expected_result=expected,
        actual_result=actual_result,
        status=status,
        remarks=full_remarks,
        screenshot_b64=screenshot_b64,
    )


def _is_missing_playwright_browser_error(message: str) -> bool:
    lowered = (message or "").lower()
    if not lowered:
        return False
    if "playwright" not in lowered and "chromium" not in lowered and "browser" not in lowered:
        return False
    return any(token in lowered for token in PLAYWRIGHT_MISSING_PATTERNS)


def _playwright_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(PLAYWRIGHT_BROWSERS_DIR))
    # Keep runtime env aligned with subprocess installs.
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(PLAYWRIGHT_BROWSERS_DIR))
    return env


def _install_playwright_browsers() -> tuple[bool, str]:
    env = _playwright_env()
    commands = [
        [sys.executable, "-m", "playwright", "install", "chromium", "--with-deps"],
        [sys.executable, "-m", "playwright", "install", "chromium"],
    ]
    errors: list[str] = []
    for cmd in commands:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=900,
                check=False,
                env=env,
            )
        except Exception as exc:
            errors.append(f"{' '.join(cmd)} -> {exc}")
            continue

        if proc.returncode == 0:
            return True, f"Playwright browser install succeeded via: {' '.join(cmd)}"

        stderr = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        stdout = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
        detail = (stderr or stdout or "Unknown install error")[:260]
        errors.append(f"{' '.join(cmd)} -> {detail}")

    return False, " | ".join(errors[:3])


def _ensure_playwright_runtime() -> tuple[bool, str]:
    """Best-effort preflight to avoid repeated per-test Playwright infra failures."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        env = _playwright_env()
        try:
            install_pkg = subprocess.run(
                [sys.executable, "-m", "pip", "install", "playwright"],
                capture_output=True,
                timeout=600,
                check=False,
                env=env,
            )
        except Exception as install_exc:
            return False, f"Playwright package auto-install failed: {install_exc}"

        if install_pkg.returncode != 0:
            stderr = (install_pkg.stderr or b"").decode("utf-8", errors="replace").strip()
            stdout = (install_pkg.stdout or b"").decode("utf-8", errors="replace").strip()
            detail = stderr or stdout or "Unknown pip installation error"
            return False, f"Playwright package auto-install failed: {detail[:400]}"

        try:
            from playwright.sync_api import sync_playwright
        except ImportError as import_exc:
            return False, f"Playwright package install completed but import still failed: {import_exc}"

    launch_args = [
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-setuid-sandbox",
    ]

    def _probe_launch() -> None:
        _playwright_env()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=launch_args)
            browser.close()

    try:
        _probe_launch()
        return True, "Playwright runtime is ready"
    except Exception as exc:
        message = str(exc)
        if not _is_missing_playwright_browser_error(message):
            return False, f"Playwright runtime probe failed: {message}"

    install_ok, install_detail = _install_playwright_browsers()
    if not install_ok:
        return False, f"Playwright browser install failed: {install_detail}"

    try:
        _probe_launch()
        return True, install_detail
    except Exception as retry_exc:
        return False, f"Playwright browser still unavailable after install: {retry_exc}"


# ============================================================================
# Excel Report Generator
# ============================================================================

def _generate_excel_report(report: QualityReport) -> str:
    """
    Generate a professional Excel spreadsheet report format.
    Includes full enterprise QA fields.
    Returns the absolute path to the saved Excel file.
    """
    try:
        from openpyxl import Workbook
        from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        return ""

    wb = Workbook()
    ws = wb.active
    ws.title = "QA Execution Report"

    # Styles
    head_font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
    head_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid") # Slate 900
    
    subhead_font = Font(name="Calibri", size=12, bold=True, color="1E293B")
    subhead_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid") # Slate 100
    
    col_head_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    col_head_fill = PatternFill(start_color="334155", end_color="334155", fill_type="solid") # Slate 700

    pass_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid") # Green 50
    fail_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid") # Red 50
    pass_font = Font(color="166534", bold=True)
    fail_font = Font(color="991B1B", bold=True)

    border_thin = Border(left=Side(style='thin'), right=Side(style='thin'), top=Side(style='thin'), bottom=Side(style='thin'))
    align_top_wrap = Alignment(vertical="top", wrap_text=True)
    align_center = Alignment(horizontal="center", vertical="center")

    # ── 1. Header ───────────────────────────────────────────
    ws.merge_cells("A1:I1")
    cell = ws["A1"]
    cell.value = f"Enterprise Quality Assurance Report - {report.url}"
    cell.font = head_font
    cell.fill = head_fill
    cell.alignment = align_center

    ws.merge_cells("A2:I2")
    info_cell = ws["A2"]
    info_cell.value = f"Run ID: {report.report_id}  |  Execution: {report.run_at[:19].replace('T', ' ')} UTC  |  Overall: {report.overall_status}"
    info_cell.font = Font(italic=True, color="475569")
    info_cell.alignment = Alignment(horizontal="center")

    # ── 2. Summary ───────────────────────────────────────────
    ws.append(["Total Executed", "Passed", "Failed", "Errors", "Pass Rate"])
    for col in range(1, 6):
        c = ws.cell(row=4, column=col)
        c.font = subhead_font
        c.fill = subhead_fill
        c.border = border_thin
        c.alignment = align_center

    ws.append([report.total, report.passed, report.failed, report.errors, f"{report.pass_rate:.1f}%"])
    for col in range(1, 6):
        c = ws.cell(row=5, column=col)
        c.border = border_thin
        c.alignment = align_center
        if col == 5:
            c.font = pass_font if report.pass_rate == 100 else fail_font

    ws.append([]) # Empty row

    # ── 3. Test Cases Table ───────────────────────────────────
    headers = [
        "TC ID", "Module", "Scenario", "Steps", "Expected", "Actual", "Status", "Evaluator Remarks", "Telemetry / Fix"
    ]
    ws.append(headers)
    hdr_row = 7
    for col_idx, h in enumerate(headers, 1):
        c = ws.cell(row=hdr_row, column=col_idx)
        c.font = col_head_font
        c.fill = col_head_fill
        c.border = border_thin
        c.alignment = align_center

    curr_row = 8
    for r in report.results:
        formal_remarks = re.sub(r"\nStep log:.*", "", r.remarks, flags=re.DOTALL).strip()
        
        telemetry = ("\n".join(r.console_logs) + "\n") if r.console_logs else ""
        fix_info = f"Fix: {r.fix_applied}" if r.fix_applied else ""
        telemetry_fix = f"{telemetry}{fix_info}".strip()

        row_data = [
            r.test_case_id,
            r.module,
            r.test_scenario + (f"\n[Pre-req: {r.prerequisite}]" if r.prerequisite else ""),
            r.test_steps,
            r.expected_result,
            r.actual_result,
            r.status,
            formal_remarks,
            telemetry_fix
        ]
        
        ws.append(row_data)
        
        status_txt = r.status.upper()
        row_fill = pass_fill if status_txt == "PASS" else fail_fill if status_txt == "FAIL" else None
        
        for col_idx in range(1, 10):
            c = ws.cell(row=curr_row, column=col_idx)
            c.border = border_thin
            c.alignment = align_top_wrap
            if row_fill:
                c.fill = row_fill
            if col_idx == 7: # Status col
                c.font = pass_font if status_txt == "PASS" else fail_font if status_txt == "FAIL" else Font()
                c.alignment = align_center
                
        curr_row += 1

    # Adjust Column Widths
    col_widths = {
        "A": 10,  # TC ID
        "B": 15,  # Module
        "C": 25,  # Scenario
        "D": 35,  # Steps
        "E": 25,  # Expected
        "F": 35,  # Actual
        "G": 12,  # Status
        "H": 40,  # Remarks
        "I": 40,  # Telemetry
    }
    for col_letter, width in col_widths.items():
        ws.column_dimensions[col_letter].width = width

    ws.freeze_panes = "A8"

    # Save
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", report.report_id)
    excel_path = REPORTS_DIR / f"qa_report_{safe_id}.xlsx"
    wb.save(str(excel_path))
    return str(excel_path)



# ============================================================================
# Markdown report (for chat display)
# ============================================================================

_ICON = {"PASS": "✅", "FAIL": "❌", "ERROR": "⚠️", "NOT_RUN": "⬜"}


def format_report_markdown(report: QualityReport) -> str:
    """Rich markdown report for chat display — complete with fix details."""
    lines: list[str] = []
    overall_icon = (
        "✅ PASSED" if report.overall_status == "PASSED"
        else "❌ FAILED" if report.overall_status == "FAILED"
        else "⚠️ ERROR"
    )

    lines += [
        f"# 🧪 Quality Analysis Report — {overall_icon}",
        "",
        f"**Run ID:** `{report.report_id}`",
        f"**URL tested:** {report.url}",
        f"**Date:** {report.run_at[:19].replace('T', ' ')} UTC",
        "",
        "## 📊 Summary",
        "",
        "| Metric | Value |",
        "|--------|-------|",
        f"| Total Tests | **{report.total}** |",
        f"| ✅ Passed | **{report.passed}** |",
        f"| ❌ Failed | **{report.failed}** |",
        f"| ⚠️ Errors | **{report.errors}** |",
        f"| Pass Rate | **{report.pass_rate:.1f}%** |",
        "",
        "---",
        "",
        "## 📋 Detailed Test Results",
        "",
    ]

    for r in report.results:
        icon = _ICON.get(r.status, "⬜")
        lines.append(f"### {icon} `{r.test_case_id}` — {r.module}")
        lines.append(f"**Scenario:** {r.test_scenario}  ")
        if r.prerequisite:
            lines.append(f"**Prerequisite:** {r.prerequisite}  ")

        if r.test_steps:
            lines.append("**Steps Executed:**")
            for sl in r.test_steps.splitlines():
                s = sl.strip()
                if s:
                    lines.append(f"  - {s}")

        lines.append(f"**Expected:** {r.expected_result}  ")
        lines.append(f"**Actual (from screenshot):** {r.actual_result}  ")
        lines.append(f"**Status:** `{r.status}`  ")

        # Show only the Claude verdict in remarks, not the full step log
        verdict_remarks = re.sub(r"\nStep log:.*", "", r.remarks, flags=re.DOTALL).strip()
        if verdict_remarks:
            lines.append(f"**QA Verdict:** {verdict_remarks}  ")

        # Step execution log (collapsed / indented)
        step_log_m = re.search(r"Step log:\n(.*)", r.remarks, re.DOTALL)
        if step_log_m:
            lines.append("**Execution log:**")
            for log_line in step_log_m.group(1).strip().splitlines():
                lines.append(f"  > {log_line.strip()}")

        # Telemetry / Console logs
        if r.console_logs:
            lines.append("")
            lines.append("**💻 Browser Telemetry & Errors:**")
            for cl in r.console_logs:
                lines.append(f"  > `{cl.strip()}`")

        if r.fix_applied:
            lines.append(f"**🔧 Fix Applied:** {r.fix_applied}  ")

        lines.append("")

    # GitHub push section
    if report.github_push:
        lines += ["---", "", "## 🔁 GitHub Rewrite"]
        if report.github_push.get("pushed"):
            remote = report.github_push.get("remote", "")
            branch = report.github_push.get("branch", "main")
            lines += [
                "",
                f"✅ **Rewrite pushed** → `{branch}` at {remote}",
                "",
                "A `QA_REPORT.md` was included in the commit documenting all failures and fixes.",
                "",
            ]
        else:
            err = report.github_push.get("error", "Not triggered.")
            lines += ["", f"❌ Rewrite not pushed: {err}", ""]

    # Excel link
    if report.excel_path:
        lines += [
            "---",
            "",
            f"📄 **Excel Report:** `{report.excel_path}`",
            "",
        ]

    return "\n".join(lines)


# ============================================================================
# Persistence
# ============================================================================

def _store_report(report: QualityReport) -> None:
    """Persist to messages.json (screenshots + raw step logs excluded from storage)."""
    safe_results = []
    for r in report.results:
        d = asdict(r)
        d.pop("screenshot_b64", None)
        # Trim step log from stored remarks to save space
        d["remarks"] = re.sub(r"\nStep log:.*", "", d.get("remarks", ""), flags=re.DOTALL).strip()
        safe_results.append(d)

    payload = {
        "quality_report": {
            "report_id": report.report_id,
            "run_at": report.run_at,
            "url": report.url,
            "total": report.total,
            "passed": report.passed,
            "failed": report.failed,
            "errors": report.errors,
            "not_run": report.not_run,
            "pass_rate": report.pass_rate,
            "overall_status": report.overall_status,
            "results": safe_results,
            "github_push": report.github_push,
            "excel_path": report.excel_path,
        }
    }
    store_message_record(
        json.dumps(payload, ensure_ascii=True, indent=2),
        source="quality_analyst",
    )


def _load_latest_report() -> dict[str, Any] | None:
    from .local_mcp_service import load_messages  # noqa
    for record in reversed(load_messages()):
        try:
            p = json.loads(record.get("message", "{}"))
        except (json.JSONDecodeError, TypeError):
            continue
        if "quality_report" in p:
            return p["quality_report"]
    return None


def _load_report_by_id(report_id: str) -> dict[str, Any] | None:
    from .local_mcp_service import load_messages  # noqa
    for record in load_messages():
        try:
            p = json.loads(record.get("message", "{}"))
        except (json.JSONDecodeError, TypeError):
            continue
        qr = p.get("quality_report", {})
        if qr.get("report_id") == report_id:
            return qr
    return None


# ============================================================================
# Public API
# ============================================================================

def run_quality_analysis(arguments: dict[str, Any]) -> dict[str, Any]:
    """
    Orchestrate the full QA run.

    Arguments
    ---------
    url             : str   – Base URL of the website to test
    test_cases      : list  – Test case dicts (test_case_id, test_scenario,
                              test_steps, expected_result, prerequisite, module)
    headless        : bool  – Headless browser (default True)
    github_repo_url : str   – Push rewrite on failure (optional)
    files           : list  – Code files for rewrite ({path, content})
    root            : str   – Scaffold root
    directories     : list  – Extra dirs
    branch          : str   – Git branch (default 'main')
    commit_message  : str   – Custom commit message
    github_token    : str   – GitHub PAT
    """
    url = str(arguments.get("url", "")).strip()
    if not url:
        raise ValueError("url is required for quality_analyst")

    raw_tcs = arguments.get("test_cases", [])
    if not isinstance(raw_tcs, list) or not raw_tcs:
        raise ValueError("test_cases must be a non-empty list")

    headless = bool(arguments.get("headless", True))

    preflight_ok, preflight_detail = _ensure_playwright_runtime()
    if not preflight_ok:
        results: list[TestCaseResult] = []
        for tc in raw_tcs:
            if not isinstance(tc, dict):
                continue
            results.append(
                TestCaseResult(
                    test_case_id=str(tc.get("test_case_id", "UNKNOWN")),
                    module=str(tc.get("module", "")),
                    test_scenario=str(tc.get("test_scenario", "")),
                    prerequisite=str(tc.get("prerequisite", "")),
                    test_steps=str(tc.get("test_steps", "")),
                    expected_result=str(tc.get("expected_result", "")),
                    status="ERROR",
                    actual_result="QA infrastructure not ready for Playwright browser execution",
                    remarks=(
                        f"QAInfraError: PlaywrightUnavailable. {preflight_detail}. "
                        "HTTP-level fallback data is not sufficient to claim the rendered frontend is working. "
                        "Do not mark the site visually verified until browser execution succeeds."
                    ),
                )
            )

        report = QualityReport(
            url=url,
            total=len(results),
            passed=0,
            failed=0,
            errors=len(results),
            not_run=0,
            pass_rate=0.0,
            overall_status="ERROR",
            results=results,
        )
        excel_path = _generate_excel_report(report)
        report.excel_path = excel_path
        _store_report(report)

        serialisable = []
        for r in results:
            d = asdict(r)
            d.pop("screenshot_b64", None)
            serialisable.append(d)

        fallback_scan: dict[str, Any] | None = None
        try:
            fallback_scan = run_qa_power_scan({"url": url, "max_pages": 5, "crawl_paths": ["/"]})
        except Exception:
            fallback_scan = None

        chat_report = format_report_markdown(report)
        response: dict[str, Any] = {
            "report_id": report.report_id,
            "overall_status": report.overall_status,
            "url": report.url,
            "total": report.total,
            "passed": report.passed,
            "failed": report.failed,
            "errors": report.errors,
            "pass_rate": 0.0,
            "results": serialisable,
            "github_push": {},
            "excel_path": excel_path,
            "chat_report": chat_report,
            "verification_incomplete": True,
            "infra_issue": {
                "type": "playwright_unavailable",
                "detail": preflight_detail,
                "recommended_action": "Install browser runtime with: python -m playwright install chromium --with-deps",
            },
        }
        if fallback_scan is not None:
            response["fallback_scan"] = fallback_scan
        return response

    # ── Run each test case in its own thread (no async-loop conflict) ───
    results: list[TestCaseResult] = []
    for tc in raw_tcs:
        if not isinstance(tc, dict):
            continue
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as exe:
            future = exe.submit(_run_single_test_in_thread, url, tc, headless)
            try:
                result = future.result(timeout=150)
            except concurrent.futures.TimeoutError:
                result = TestCaseResult(
                    test_case_id=str(tc.get("test_case_id", "UNKNOWN")),
                    module=str(tc.get("module", "")),
                    test_scenario=str(tc.get("test_scenario", "")),
                    prerequisite=str(tc.get("prerequisite", "")),
                    test_steps=str(tc.get("test_steps", "")),
                    expected_result=str(tc.get("expected_result", "")),
                    status="ERROR",
                    actual_result="Test case timed out after 150 seconds",
                    remarks="TimeoutError",
                )
        results.append(result)

    # ── Summary ──────────────────────────────────────────────────────────
    passed  = sum(1 for r in results if r.status == "PASS")
    failed  = sum(1 for r in results if r.status == "FAIL")
    errors  = sum(1 for r in results if r.status == "ERROR")
    not_run = sum(1 for r in results if r.status == "NOT_RUN")
    total   = len(results)
    pass_rate = (passed / total * 100) if total > 0 else 0.0
    overall = "PASSED" if failed == 0 and errors == 0 else "FAILED"
    #.

    report = QualityReport(
        url=url, total=total, passed=passed, failed=failed,
        errors=errors, not_run=not_run, pass_rate=pass_rate,
        overall_status=overall, results=results,
    )

    # ── Auto-rewrite on failure ───────────────────────────────────────────
    github_repo_url = str(arguments.get("github_repo_url", "")).strip()
    files_raw = arguments.get("files", [])
    if overall == "FAILED" and github_repo_url and isinstance(files_raw, list) and files_raw:
        failed_ids = [r.test_case_id for r in results if r.status in {"FAIL", "ERROR"}]
        qa_md = format_report_markdown(report)
        rewrite_files = list(files_raw) + [
            {"path": "QA_REPORT.md", "content": qa_md}
        ]
        commit_msg = (
            str(arguments.get("commit_message", "")).strip()
            or f"QA-Fix: rewrite for [{', '.join(failed_ids)}]"
        )
        try:
            push_result = run_local_mcp_tool(
                "github_integretion",
                {
                    "files": rewrite_files,
                    "github_repo_url": github_repo_url,
                    "root": str(arguments.get("root", "generated-project")),
                    "directories": arguments.get("directories", []),
                    "replace_existing": False,
                    "commit_message": commit_msg,
                    "branch": str(arguments.get("branch", "main")),
                    "github_token": arguments.get("github_token"),
                },
            )
            if isinstance(push_result, dict):
                push_result["pushed"] = push_result.get("pushed", push_result.get("saved", False))
                report.github_push = push_result
                # Tag each failing result with fix info
                if push_result.get("pushed"):
                    remote = push_result.get("remote", "")
                    for r in results:
                        if r.status in {"FAIL", "ERROR"}:
                            r.fix_applied = f"Code rewritten and pushed to {remote} ({commit_msg})"
            else:
                report.github_push = {"pushed": False}
        except Exception as exc:
            report.github_push = {"pushed": False, "error": str(exc)}

    # ── Generate Excel ─────────────────────────────────────────────────────
    excel_path = _generate_excel_report(report)
    report.excel_path = excel_path

    # ── Persist ──────────────────────────────────────────────────────────
    _store_report(report)

    # ── Serialise results (no screenshots in JSON) ────────────────────────
    serialisable = []
    for r in results:
        d = asdict(r)
        d.pop("screenshot_b64", None)
        serialisable.append(d)

    chat_report = format_report_markdown(report)

    return {
        "report_id": report.report_id,
        "overall_status": report.overall_status,
        "url": report.url,
        "total": report.total,
        "passed": report.passed,
        "failed": report.failed,
        "errors": report.errors,
        "pass_rate": round(report.pass_rate, 1),
        "results": serialisable,
        "github_push": report.github_push,
        "excel_path": excel_path,
        "chat_report": chat_report,
    }


def run_qa_power_scan(arguments: dict[str, Any]) -> dict[str, Any]:
    """Run a broad, read-only QA scan across crawl, security, accessibility, perf, and APIs."""
    url = str(arguments.get("url", "")).strip()
    if not url:
        raise ValueError("url is required for qa_power_scan")

    if not url.startswith(("http://", "https://")):
        url = f"https://{url}"

    parsed = urlparse(url)
    if not parsed.netloc:
        raise ValueError("url must be a valid absolute URL")

    max_pages_raw = arguments.get("max_pages", 8)
    try:
        max_pages = max(1, min(int(max_pages_raw), 40))
    except (TypeError, ValueError):
        max_pages = 8

    start_paths = arguments.get("crawl_paths")
    if not isinstance(start_paths, list) or not start_paths:
        start_paths = ["/"]

    api_checks = arguments.get("api_checks") if isinstance(arguments.get("api_checks"), list) else []

    def _extract_title(html: str) -> str:
        match = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
        if not match:
            return ""
        return re.sub(r"\s+", " ", match.group(1)).strip()

    def _extract_internal_links(current_url: str, html: str, host: str) -> list[str]:
        raw_links = re.findall(r"href=[\"']([^\"'#]+)", html, re.IGNORECASE)
        resolved: list[str] = []
        seen: set[str] = set()
        for link in raw_links:
            abs_link = urljoin(current_url, link.strip())
            link_parsed = urlparse(abs_link)
            if link_parsed.scheme not in {"http", "https"}:
                continue
            if link_parsed.netloc != host:
                continue
            clean = f"{link_parsed.scheme}://{link_parsed.netloc}{link_parsed.path or '/'}"
            if link_parsed.query:
                clean = f"{clean}?{link_parsed.query}"
            if clean not in seen:
                seen.add(clean)
                resolved.append(clean)
        return resolved

    def _a11y_checks(html: str) -> dict[str, Any]:
        img_without_alt = len(re.findall(r"<img\b(?![^>]*\balt=)[^>]*>", html, re.IGNORECASE))
        input_without_name = len(
            re.findall(
                r"<input\b(?![^>]*(\baria-label=|\bname=|\bid=|\bplaceholder=|\btitle=))[^>]*>",
                html,
                re.IGNORECASE,
            )
        )
        has_lang = bool(re.search(r"<html\b[^>]*\blang=", html, re.IGNORECASE))
        has_title = bool(re.search(r"<title\b[^>]*>.*?</title>", html, re.IGNORECASE | re.DOTALL))
        has_h1 = bool(re.search(r"<h1\b[^>]*>.*?</h1>", html, re.IGNORECASE | re.DOTALL))
        return {
            "missing_html_lang": not has_lang,
            "missing_title": not has_title,
            "missing_h1": not has_h1,
            "images_missing_alt": img_without_alt,
            "inputs_without_accessible_name": input_without_name,
        }

    queue: list[str] = []
    for path in start_paths:
        if not isinstance(path, str) or not path.strip():
            continue
        queue.append(urljoin(url, path.strip()))
    if not queue:
        queue = [url]

    pages: list[dict[str, Any]] = []
    visited: set[str] = set()
    security_headers: dict[str, Any] = {}
    a11y_summary: dict[str, Any] = {}
    findings: list[dict[str, Any]] = []

    expected_security_headers = {
        "content-security-policy": "Missing CSP increases XSS risk",
        "strict-transport-security": "Missing HSTS allows HTTPS downgrade risk",
        "x-content-type-options": "Missing nosniff can allow MIME sniffing",
        "x-frame-options": "Missing clickjacking protection",
        "referrer-policy": "Missing referrer policy can leak URL data",
    }

    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        while queue and len(visited) < max_pages:
            current = queue.pop(0)
            if current in visited:
                continue
            visited.add(current)

            started = datetime.now(timezone.utc)
            try:
                resp = client.get(current)
                ended = datetime.now(timezone.utc)
                elapsed_ms = int((ended - started).total_seconds() * 1000)
                body = resp.text if resp.text else ""
                title = _extract_title(body)

                page_info = {
                    "url": current,
                    "status_code": resp.status_code,
                    "time_ms": elapsed_ms,
                    "content_type": resp.headers.get("content-type", ""),
                    "size_bytes": len(resp.content),
                    "title": title,
                }
                pages.append(page_info)

                if resp.status_code >= 500:
                    findings.append(
                        {
                            "severity": "high",
                            "type": "server_error",
                            "message": f"{current} returned {resp.status_code}",
                        }
                    )
                elif resp.status_code >= 400:
                    findings.append(
                        {
                            "severity": "medium",
                            "type": "broken_page",
                            "message": f"{current} returned {resp.status_code}",
                        }
                    )

                if not security_headers:
                    lowered_headers = {k.lower(): v for k, v in resp.headers.items()}
                    missing_headers: list[dict[str, str]] = []
                    for header, reason in expected_security_headers.items():
                        if header not in lowered_headers:
                            missing_headers.append({"header": header, "risk": reason})
                    security_headers = {
                        "present": sorted([k for k in lowered_headers.keys() if k in expected_security_headers]),
                        "missing": missing_headers,
                    }
                    for missing in missing_headers:
                        findings.append(
                            {
                                "severity": "medium",
                                "type": "security_header",
                                "message": f"Missing {missing['header']}: {missing['risk']}",
                            }
                        )

                if "text/html" in (resp.headers.get("content-type", "").lower()):
                    black_screen_like, black_screen_reason = _looks_like_black_screen_html(body)
                    if black_screen_like:
                        findings.append(
                            {
                                "severity": "high",
                                "type": "frontend_render",
                                "message": f"{current} looks like a black-screen frontend shell: {black_screen_reason}",
                            }
                        )
                    if not a11y_summary:
                        a11y_summary = _a11y_checks(body)
                        if a11y_summary.get("missing_html_lang"):
                            findings.append({"severity": "low", "type": "a11y", "message": "Missing html[lang]"})
                        if a11y_summary.get("missing_title"):
                            findings.append({"severity": "high", "type": "a11y", "message": "Missing <title>"})
                        if a11y_summary.get("missing_h1"):
                            findings.append({"severity": "low", "type": "a11y", "message": "Missing <h1>"})
                        if int(a11y_summary.get("images_missing_alt", 0)) > 0:
                            findings.append(
                                {
                                    "severity": "medium",
                                    "type": "a11y",
                                    "message": f"{a11y_summary['images_missing_alt']} image(s) missing alt text",
                                }
                            )

                    for link in _extract_internal_links(current, body, parsed.netloc):
                        if link not in visited and link not in queue and len(visited) + len(queue) < max_pages * 3:
                            queue.append(link)

            except Exception as exc:
                pages.append(
                    {
                        "url": current,
                        "status_code": None,
                        "time_ms": None,
                        "error": str(exc),
                    }
                )
                findings.append(
                    {
                        "severity": "high",
                        "type": "unreachable",
                        "message": f"{current} could not be loaded: {exc}",
                    }
                )

        api_results: list[dict[str, Any]] = []
        for check in api_checks:
            if not isinstance(check, dict):
                continue
            path = str(check.get("path") or "").strip()
            if not path:
                continue
            method = str(check.get("method") or "GET").upper()
            expected_status = check.get("expected_status")
            target = urljoin(url, path)
            try:
                api_resp = client.request(method, target, json=check.get("json") if isinstance(check.get("json"), dict) else None)
                passed = expected_status is None or api_resp.status_code == int(expected_status)
                api_results.append(
                    {
                        "name": str(check.get("name") or path),
                        "url": target,
                        "method": method,
                        "status_code": api_resp.status_code,
                        "expected_status": expected_status,
                        "passed": passed,
                    }
                )
                if not passed:
                    findings.append(
                        {
                            "severity": "medium",
                            "type": "api_mismatch",
                            "message": f"{method} {target} returned {api_resp.status_code}, expected {expected_status}",
                        }
                    )
            except Exception as exc:
                api_results.append(
                    {
                        "name": str(check.get("name") or path),
                        "url": target,
                        "method": method,
                        "status_code": None,
                        "expected_status": expected_status,
                        "passed": False,
                        "error": str(exc),
                    }
                )
                findings.append(
                    {
                        "severity": "high",
                        "type": "api_unreachable",
                        "message": f"{method} {target} failed: {exc}",
                    }
                )

    response_times = [int(p["time_ms"]) for p in pages if isinstance(p.get("time_ms"), int)]
    avg_time = round(sum(response_times) / len(response_times), 1) if response_times else None
    slow_pages = [p for p in pages if isinstance(p.get("time_ms"), int) and int(p["time_ms"]) > 2500]
    if slow_pages:
        findings.append(
            {
                "severity": "medium",
                "type": "performance",
                "message": f"{len(slow_pages)} page(s) exceeded 2500ms response time",
            }
        )

    severity_rank = {"high": 3, "medium": 2, "low": 1}
    findings_sorted = sorted(findings, key=lambda item: severity_rank.get(str(item.get("severity", "low")), 1), reverse=True)

    overall_status = "PASSED" if not any(f.get("severity") in {"high", "medium"} for f in findings_sorted) else "FAILED"

    summary = {
        "pages_scanned": len(pages),
        "api_checks": len(api_results),
        "high": sum(1 for f in findings_sorted if f.get("severity") == "high"),
        "medium": sum(1 for f in findings_sorted if f.get("severity") == "medium"),
        "low": sum(1 for f in findings_sorted if f.get("severity") == "low"),
    }

    return {
        "tool": "qa_power_scan",
        "overall_status": overall_status,
        "summary": summary,
        "performance": {
            "avg_response_ms": avg_time,
            "slow_pages": slow_pages,
        },
        "security_headers": security_headers,
        "accessibility": a11y_summary,
        "pages": pages,
        "api_results": api_results,
        "findings": findings_sorted,
        "recommendation": "Run quality_analyst with focused user journeys for failing areas and then re-run qa_power_scan.",
    }


def get_feedback_report(arguments: dict[str, Any]) -> dict[str, Any]:
    """
    Retrieve a stored quality report and return full formatted report in chat.
    Also returns the Excel path for download.
    """
    report_id = str(arguments.get("report_id", "")).strip()
    fmt = str(arguments.get("format", "markdown")).strip().lower()

    raw = _load_report_by_id(report_id) if report_id else _load_latest_report()

    if raw is None:
        return {
            "found": False,
            "chat_report": (
                "## ❌ No Quality Report Found\n\n"
                "No QA run has been completed yet. "
                "Call `quality_analyst` with a URL and test_cases to generate one."
            ),
        }

    if fmt == "json":
        return {"found": True, "chat_report": json.dumps(raw, indent=2), "report": raw}

    # Reconstruct typed objects for formatting
    results = [
        TestCaseResult(
            test_case_id=r.get("test_case_id", ""),
            module=r.get("module", ""),
            test_scenario=r.get("test_scenario", ""),
            prerequisite=r.get("prerequisite", ""),
            test_steps=r.get("test_steps", ""),
            expected_result=r.get("expected_result", ""),
            actual_result=r.get("actual_result", ""),
            status=r.get("status", "NOT_RUN"),
            remarks=r.get("remarks", ""),
            fix_applied=r.get("fix_applied", ""),
            console_logs=r.get("console_logs", []),
        )
        for r in raw.get("results", [])
    ]

    report = QualityReport(
        report_id=raw.get("report_id", ""),
        run_at=raw.get("run_at", ""),
        url=raw.get("url", ""),
        total=raw.get("total", 0),
        passed=raw.get("passed", 0),
        failed=raw.get("failed", 0),
        errors=raw.get("errors", 0),
        not_run=raw.get("not_run", 0),
        pass_rate=raw.get("pass_rate", 0.0),
        overall_status=raw.get("overall_status", "NOT_RUN"),
        results=results,
        github_push=raw.get("github_push", {}),
        excel_path=raw.get("excel_path", ""),
    )

    return {
        "found": True,
        "report_id": report.report_id,
        "overall_status": report.overall_status,
        "excel_path": report.excel_path,
        "chat_report": format_report_markdown(report),
    }
