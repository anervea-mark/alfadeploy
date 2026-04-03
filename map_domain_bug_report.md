# `map_domain` — Full Bug Audit & Fix Plan

## Root Cause of the Current Failure

```
HTTPS endpoint for neon-dash.anervea.live did not become reachable in time.
Tried /docs, /, /health, /openapi.json.
```

After certbot sets up TLS and rewrites nginx, `_wait_for_public_proxy` runs a 60-retry bash
curl loop. Several issues cause the loop to exit(1) even though the domain is actually working.

---

## Bug Inventory (7 bugs found)

### BUG 1 — CRITICAL: Post-certbot reachability check is too strict / too short [lines 938–983]

After certbot rewrites the nginx config and `_reload_nginx` is called, there's a race:
nginx may still be reloading when the first curl probe fires. Additionally certbot inserts
a `return 301 https://...` in the HTTP block, so HTTP probes get 301. The script
treats 301 as success (which it should), but some systems take > 2 s to fully bind port 443.
The loop does 60 iterations × 2 s = 120 s, but between the `for path` inner loop and the
2 s sleep, the effective gap per path is only ~0.3 s. The real fix: after `_reload_nginx`
add a short `sleep 3` before the HTTPS probing loop, AND increase per-retry sleep for HTTPS.
Also: `curl` without `-L` gets a 301 from port 80 — which the script correctly treats as
success, but the `--resolve` flag routes to 127.0.0.1 which must be correct for port 443.

**Real failure mode:** On fresh certbot runs, nginx binds port 443 with the new cert 
*after* systemctl reload returns. SSL handshake fails until the process finishes (~3–5 s).
The probe loop doesn't sleep enough between the reload and first probe.

---

### BUG 2 — HIGH: certbot missing `--keep-until-expiring` causes rate-limit crashes on retries [line 933]

```python
sudo certbot --nginx --non-interactive --agree-tos --redirect -m {email} -d {domain}
```

On second `map_domain` call for the same domain, certbot finds an existing valid cert and
re-requests it unnecessarily. Let's Encrypt enforces rate limits (5 duplicate certs/week).
`--keep-until-expiring` makes certbot skip re-issuance when cert is still valid.

Also missing: `--preferred-challenges http` — defaults to TLS-ALPN-01 which can fail 
if nginx hasn't fully started or port 443 is briefly unavailable.

---

### BUG 3 — HIGH: DNS propagation check runs from MCP server's local resolver, not from remote server [lines 1044–1099]

```python
last_resolved = sorted(set(socket.gethostbyname_ex(domain)[2]))
```

This uses the MCP backend's ISP DNS cache. Let's Encrypt validates from THEIR servers.
If the MCP server's ISP caches the old record, `matches_target` can be True locally
while LE's servers still see the old IP — certbot challenge then fails.
Alternatively the MCP server may show the correct IP but the remote SSH server hasn't
propagated yet for the nginx local-loopback check.

Fix: Also verify DNS from a well-known public resolver (8.8.8.8) via direct socket.

---

### BUG 4 — MEDIUM: `enable_https=False` is silently ignored, always enforces HTTPS [lines 307–314]

```python
if not enable_https:
    steps.append({"step": "https_policy", "status": "ok",
                  "detail": "HTTPS is enforced... Ignoring enable_https=False."})
```

The code logs a notice but then runs certbot anyway. If a user passes `enable_https=False`
to work around a cert issue, the tool still crashes on HTTPS setup. This is a UX trap.

---

### BUG 5 — MEDIUM: Local proxy wait races with nginx reload [lines 906–927]

`_write_nginx_site` → `_reload_nginx` → `_wait_for_local_proxy` all run sequentially,
but `sudo systemctl reload nginx` is asynchronous: it sends SIGHUP to nginx master and 
returns before workers have swapped config. The first Python urllib probe can hit the
OLD nginx config (which has no `server_name` matching the domain) and return a 400/444,
causing `raise SystemExit(1)` → `RuntimeError`.

---

### BUG 6 — MEDIUM: `_reload_nginx` uses `&&` — nginx -t stderr treated as failure [line 903]

```python
_run_remote(ssh, "sudo nginx -t && sudo systemctl reload nginx")
```

On Ubuntu 22.04 with some configs, `nginx -t` prints warnings to stderr; if exit code
is non-zero for any reason, the `&&` short-circuits and nginx is never reloaded. 
`_run_remote` with `check=True` would then raise on the combined command.

Better: run `nginx -t` separately, then `systemctl reload nginx` separately.

---

### BUG 7 — LOW: Debug snapshot truncated at wrong end [line 1000]

```python
return detail[:4000]
```

The snapshot order is: `[nginx-test]`, `[listeners]`, `[certbot]`. The certbot output
showing WHY the cert failed appears last and is cut off. Should be `detail[-4000:]` or
restructure to put certbot output first.

---

## Summary Table

| # | Bug | Severity | Cause of Current Failure |
|---|-----|----------|--------------------------|
| 1 | Post-certbot HTTPS probe too fast / wrong timing | **CRITICAL** | YES — direct cause |
| 2 | certbot missing `--keep-until-expiring` | **HIGH** | On retries |
| 3 | DNS check uses local resolver not public DNS | **HIGH** | Can cause false DNS pass |
| 4 | `enable_https=False` silently ignored | **MEDIUM** | Confusing on failure |
| 5 | Local proxy wait races nginx reload | **MEDIUM** | Intermittent |
| 6 | nginx reload via `&&` fragile | **MEDIUM** | Intermittent |
| 7 | Debug snapshot truncated at beginning | **LOW** | Hides certbot error |

---

## All Fixes — Applied in docker_deploy_service.py

1. `_wait_for_public_proxy`: add 5 s initial sleep after nginx reload; increase curl retries; add `-L` flag to follow 301 redirect
2. `_obtain_tls_certificate`: add `--keep-until-expiring --preferred-challenges http`
3. `_wait_for_dns_propagation`: also check against 8.8.8.8 via raw socket UDP
4. `enable_https=False`: return an HTTP-only result without running certbot
5. `_wait_for_local_proxy`: add 3 s sleep before first probe
6. `_reload_nginx`: split into two separate remote calls
7. Debug snapshot: use `detail[-4000:]` so certbot output is preserved
