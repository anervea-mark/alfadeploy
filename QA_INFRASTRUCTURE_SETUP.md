# QA Infrastructure Setup Guide

## Overview
The MCP QA system has two modes:
1. **qa_power_scan** — HTTP-based crawling (no browser required)
2. **Full Test Execution** — Browser-based testing with Playwright (requires browser binaries)

---

## Smart Logic Checking

The QA system is **critically intelligent** — it doesn't just check if things *look* right, it verifies they're *actually working*:

### Red Flag Detection (Catches Incomplete Implementations)
Automatically detects and fails tests that have:
- **Debug code** — console.log, debugger, hardcoded test data
- **Skeleton/Stub implementations** — "coming soon", "not implemented", disabled features
- **Mock data** — placeholder, test data, dummy values instead of real backend data
- **Console errors** — uncaught exceptions indicating broken logic

**Example:** A button might visually appear pressed (PASS), but if console shows `TypeError: data is undefined`, the QA system will fail it with an explanation.

### Logic Chain Verification
For each test step, the system verifies:
- Does the action have an observable effect?
- Is data actually being processed?
- Is the feature really implemented or just stubbed?

**Example:** If test says "submit form" but logs show no success/error/processing message, it fails—indicating the submission didn't actually work.

### Action-Result Pairing
The system tracks if actions connect to results:
- Click → state change?
- Form submit → success/error message?
- Data entry → processing feedback?

If an action exists with no corresponding result, the test is flagged as logically broken.

---

## qa_power_scan (HTTP-based)
✅ **No special setup required** — uses pure HTTP requests via `httpx`

This mode:
- Crawls pages via HTTP GET
- Extracts security headers, accessibility issues, performance metrics
- Validates API endpoints
- Works on any remote infrastructure

Example:
```json
{
  "url": "https://mario.anervea.live",
  "max_pages": 8,
  "crawl_paths": ["/"],
  "api_checks": []
}
```

---

## Full Test Execution (Browser-based)
❌ **Requires Playwright browser binaries** on the execution environment

### Automatic Self-Healing
The QA service automatically detects missing browser binaries and attempts to install them:

1. When Playwright launch fails with "executable doesn't exist" or "browser not found"
2. Service auto-runs: `python -m playwright install chromium --with-deps`
3. Retries the launch
4. Logs success/failure to test results

### Manual Setup (if auto-healing fails)

**On Linux/Docker:**
```bash
pip install playwright
python -m playwright install chromium --with-deps
```

**What gets installed:**
- Chromium browser binary (~400MB)
- System dependencies (fonts, libraries)

**On CI/CD or Docker containers:**
```dockerfile
RUN pip install playwright && \
    python -m playwright install chromium --with-deps
```

### Why It Fails
- Fresh runner/container without browser binaries
- Missing system dependencies (on minimal images)
- No write permissions to install location
- Timeout during installation

### Debugging Playwright Issues

If auto-healing fails, check:

1. **Space:** `playwright install chromium` needs ~500MB
2. **Permissions:** Write access to Python environment
3. **Dependencies:** On Linux, may need: `libglib2.0-0 libnss3 libnspr4 libdbus-1-3 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 libxcb1 libxkbcommon0 libpango-1.0-0 libcairo2 libasound2 libatspi2.0-0 libxrandr2 libgbm1`
4. **Timeout:** Installation can take 2-3 minutes

### Environment Variable: PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD

If you want qa_power_scan ONLY (skip browser checks):
```bash
export PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1
```

This prevents Playwright from trying to download browsers at all. Use when:
- Running on minimal containers (only HTTP crawling needed)
- Bandwidth/space constraints
- Browser tests not required

---

## Which Tool to Use?

### Use `qa_power_scan` when:
- ✅ Testing API responses, headers, accessibility from HTTP perspective
- ✅ Checking for security headers (CSP, HSTS, etc.)
- ✅ Running on infrastructure with no browser support
- ✅ Fast, lightweight QA checks

### Use Full Test Execution when:
- ✅ Need to click buttons, fill forms, interact with DOM
- ✅ Testing JavaScript-heavy features
- ✅ Taking screenshots of actual rendered UI
- ✅ Browser automation required

---

## Anervea MCP Server Setup

If you're seeing Playwright errors on the Anervea runner:

1. **SSH into the runner**
2. **Install browsers once:**
   ```bash
   python -m playwright install chromium --with-deps
   ```
3. **Verify installation:**
   ```bash
   python -c "from playwright.sync_api import sync_playwright; sync_playwright().__enter__().chromium.launch()"
   ```

After this, the auto-healing should not trigger on future runs.

---

## Smart QA Validation (Catches Fake Implementations)

### How It Works
Each test execution passes through THREE verification stages:

#### 1. **Red Flag Detection** (Pre-Analysis)
Before Claude Vision evaluates, the system scans logs for:
- Debug artifacts: `console.log`, `debugger`, `// TODO`, `// FIXME`
- Incomplete code: `coming soon`, `not implemented`, `stub`
- Mock/test data: "test data", "placeholder", "dummy", hardcoded values
- Console errors: TypeErrors, ReferenceErrors, connection failures

#### 2. **Logic Chain Analysis** (Action-Result Verification)
For every test step, the system verifies:
- **Action executed?** (Click, submit, type detected in steps)
- **Result observed?** (Success, error, or processing feedback in logs)
- **Mismatch detection?** (Action without observable effect = broken logic)

#### 3. **Claude Vision Evaluation** (Screenshot + Context Analysis)
Vision model receives:
- Screenshot of rendered page
- All console/execution logs
- Explicit checklist of 10 questions about correctness

### Failure Examples

**Scenario 1: Visually looks correct, but incomplete**
```
Test: Submit form for data processing
Steps: Enter value, submit, wait for result
Expected: Data processed and result shown

Vision check: ✓ PASS (form looks complete, no errors visible)
Logic check: ✗ FAIL (no processing/success message in logs)
Red flags: "Mock data" string detected in actual_result field

FINAL RESULT: FAIL
Reason: Suspicious PASS—implementation uses placeholder data, no real processing
```

**Scenario 2: Debug code visible**
```
Test: Create account
Console logs: "DEBUG: user_id=null, using test_user_123"
Red flags: "Mock data" detected
Vision check: ✓ PASS (account page loads)

FINAL RESULT: FAIL
Reason: Debug artifacts in logs—test user, not real implementation
```

**Scenario 3: Logic chain broken**
```
Test: Click buy button, complete purchase
Steps: "click checkout", "click place order"
Logs: "❌ Checkout button not found" (from step logs)

FINAL RESULT: FAIL
Reason: Action failed to execute—button not clickable
```

### Integration

Results are always in this format:
```json
{
  "status": "PASS" or "FAIL",
  "actual_result": "What was actually visible/observed",
  "remarks": "Ability to Reproduce | Severity | Root cause",
  "console_summary": "Any errors/warnings from browser",
  "logic_analysis": "Action chain verification"
}
```

---

## Fallback Strategy

If Playwright installation absolutely cannot complete:
- Auto-healing will log the error
- Test will be marked as ERROR
- Alternative: Use qa_power_scan instead (no browser needed)

