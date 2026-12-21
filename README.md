### PATCH VERSION OF FLARESOLVER

[Original FlareSolverr](https://github.com/FlareSolverr/FlareSolverr)

Adds `request.post2` for JSON APIs with configurable browser verification, cached
cookies, and consistent outbound-proxy routing. Verification is attempted using
the site's normal flow; successful verification is not guaranteed for every site
or exit IP.

---

## API Documentation

All endpoints are exposed on `http://localhost:8191` by default.

---

### `GET /`

Returns the server status and current User-Agent.

**Response**
```json
{
  "msg": "FlareSolverr is ready!",
  "version": "3.x.x",
  "userAgent": "Mozilla/5.0 ..."
}
```

---

### `GET /health`

Healthcheck endpoint.

**Response**
```json
{ "status": "ok" }
```

---

### `POST /v1`

Main command endpoint. All commands are routed through this endpoint via the `cmd` field.

**Common request fields**

| Field | Type | Required | Description |
|---|---|---|---|
| `cmd` | string | ✅ | Command to execute (see below) |
| `maxTimeout` | int (ms) | ❌ | Max wait time in milliseconds (default: 60000) |
| `session` | string | ❌ | Named session ID to reuse a persistent browser |
| `session_ttl_minutes` | int | ❌ | TTL for the named session |
| `proxy` | object | ❌ | `{ "url": "...", "username": "...", "password": "..." }` |
| `cookies` | list | ❌ | Cookies to inject before the request |

---

#### `request.get`

Fetches a URL, solving any Cloudflare challenge automatically.

**Additional fields**

| Field | Type | Required | Description |
|---|---|---|---|
| `url` | string | ✅ | URL to fetch |
| `returnOnlyCookies` | bool | ❌ | Return only cookies, skip response body |
| `returnScreenshot` | bool | ❌ | Include a base64 screenshot in the response |
| `waitInSeconds` | int | ❌ | Wait N seconds before returning |
| `disableMedia` | bool | ❌ | Block images, CSS, and fonts to speed up load |
| `tabs_till_verify` | int | ❌ | Number of Tab presses to reach the Turnstile checkbox |

**Request**
```json
{
  "cmd": "request.get",
  "url": "https://example.com",
  "maxTimeout": 60000
}
```

**Response**
```json
{
  "status": "ok",
  "message": "Challenge solved!",
  "startTimestamp": 1720000000000,
  "endTimestamp":   1720000005000,
  "version": "3.x.x",
  "solution": {
    "url": "https://example.com/",
    "status": 200,
    "headers": {},
    "response": "<html>...</html>",
    "cookies": [{ "name": "cf_clearance", "value": "...", ... }],
    "userAgent": "Mozilla/5.0 ...",
    "turnstile_token": null
  }
}
```

---

#### `request.post`

Submits a form POST through the browser (URL-encoded form data), solving any CF challenge.

**Additional fields**

| Field | Type | Required | Description |
|---|---|---|---|
| `url` | string | ✅ | Target URL |
| `postData` | string | ✅ | URL-encoded form body, e.g. `field1=value1&field2=value2` |

**Request**
```json
{
  "cmd": "request.post",
  "url": "https://example.com/login",
  "postData": "username=foo&password=bar",
  "maxTimeout": 60000
}
```

**Response** — same shape as `request.get`.

---

#### `request.post2` ⭐ (Patch Feature)

Makes a **JSON POST** and optionally completes a caller-configured verification
handshake. Site-specific endpoints, site keys, and success conditions belong to
the caller's recipe, not hardcoded provider logic in this service.

**Caching behaviour**
- Sessions contain cookies and User-Agent and are stored in `/config/post2_db.json`.
- Cache entries and verification locks are isolated by base URL **and outbound
  proxy configuration**, so different routes do not reuse each other's cookies.
- With a `verification` recipe and no cached session, the API is tried **first**.
  A matching verification response opens the browser; an accepted API request
  does not need a browser. This avoids an unnecessary homepage bootstrap.
- The page's native widget and verification request are preferred. If the page
  submits its token, the service observes that response rather than replaying
  the one-use token. A fallback widget is used only if no native widget appears.
- Verification navigation waits for the document, not every third-party frame
  or advertisement to finish loading. Its browser uses `pageLoadStrategy=none`
  so ChromeDriver does not add an implicit full-page wait to CDP commands; the
  readiness check accepts only an HTTP(S) document, not Chrome's new-tab page.
  API-scoped cookies are collected as well
  as homepage cookies, including HttpOnly cookies with `Path=/api`.
- Successful verification caches the session, then retries the original POST.
  Concurrent requests can reuse a session refreshed by another request.
- Without a recipe, or for a nonmatching `403`, the standard Cloudflare
  bootstrap/retry path remains available.
- The cache has **no proactive expiry scheduler or automatic proxy rotation**.
  An expired/rejected session is refreshed when the target requests verification.
  A fixed VPN slot can change IP on failover; old cookies may then be rejected.

**Additional fields**

| Field | Type | Required | Description |
|---|---|---|---|
| `base_url` | string | ✅ | Site home URL where the CF challenge is solved (e.g. `https://example.com`) |
| `post_endpoint` | string | ✅ | Path/endpoint to POST to, relative to `base_url` (e.g. `api/data`) |
| `post_json_body` | dict \| string | ✅ | JSON body for the POST — either a dict or a JSON-encoded string |
| `verification` | object | No | Optional verification recipe described below |
| `proxy` | object | No | Forward proxy used for browser, verification, and target requests |

**Request**
```json
{
  "cmd": "request.post2",
  "base_url": "https://example.com",
  "post_endpoint": "api/data",
  "post_json_body": { "key": "value" }
}
```

**Verification recipe example**

```json
{
  "cmd": "request.post2",
  "base_url": "https://teraboxdl.site/",
  "post_endpoint": "api/proxy",
  "post_json_body": {"url": "https://www.terabox.com/s/1example"},
  "verification": {
    "trigger": {
      "status_code": 403,
      "field": "code",
      "equals": "CHALLENGE_REQUIRED"
    },
    "endpoint": "api/verify",
    "site_key": "<site Turnstile key>",
    "token_field": "token",
    "success_status": 200,
    "success_field": "success",
    "success_value": true,
    "blocked_urls": ["*://ads.example/*"]
  }
}
```

| Recipe field | Meaning |
|---|---|
| `trigger.status_code` | Optional target HTTP status that must match |
| `trigger.field`, `trigger.equals` | Optional top-level JSON field/value that must match |
| `endpoint` | Verification endpoint, resolved relative to `base_url` |
| `site_key` | Site-provided Turnstile key, used when fallback rendering is needed |
| `token_field` | JSON field for a token submitted by the service |
| `body` | Optional additional static verification fields |
| `success_status` | Expected verification status; default `200` |
| `success_field`, `success_value` | Optional JSON success condition; expected value defaults to `true` |
| `blocked_urls` | Optional CDP URL patterns blocked in the verification browser before navigation |

The native-page observer currently follows browser `fetch` calls to the configured
verification URL. Custom/XHR-only verification flows are not automatically
supported. Blocking URLs must not block scripts or resources required by the
verification widget.

**Success Response**
```json
{
  "status": "ok",
  "message": "OK",
  "startTimestamp": 1720000000000,
  "endTimestamp":   1720000003000,
  "version": "3.x.x",
  "time_taken": "3 sec",
  "target_url_response": {
    "status_code": 200,
    "body": { "result": "..." },
    "error": null
  }
}
```

**Error Response**
```json
{
  "status": "error",
  "message": "Browser verification failed; see service logs for details.",
  "time_taken": "5 sec",
  "target_url_response": {
    "status_code": 403,
    "body": {"code": "CHALLENGE_REQUIRED", "error": "Verification required"},
    "error": "Browser verification failed; see service logs for details."
  }
}
```

HTTP 200 from `/v1` alone does **not** establish success. Inspect the top-level
`status` and `message`, then `target_url_response.status_code`. On verification
failure, the body can contain the original target 403 response. Do not unwrap
that old body and discard the proxy's failure message. Display safe, generic
errors to end users; retain technical diagnostics in backend logs.

### Public HTTPS proxy configuration

The browser and Python POSTs must use the same forward proxy. For the deployed
phone-proxy service, use its **HTTPS CONNECT endpoint**, not a `/fetch` URL:

```json
{
  "url": "https://forward-proxy.141.148.151.172.sslip.io:443",
  "username": "vpn-sticky-1",
  "password": "<RELAY_KEY>"
}
```

Supply this as `proxy`, or configure the `request.post2` runtime default:

```text
POST2_OUTBOUND_PROXY_URL=https://vpn-sticky-1:<URL_ENCODED_RELAY_KEY>@forward-proxy.141.148.151.172.sslip.io:443
```

Keep real credentials in runtime secrets, not source, examples, or build-time
arguments. Incoming request bodies are logged, so server-side proxy configuration
is preferable when it avoids sending credentials in each request.

An explicit request proxy takes precedence. The legacy `PROXY_URL` controller
setting can also populate a missing request proxy before `request.post2` runs;
avoid conflicting global settings. Remove old explicit
`socks5h://vpn-pool:...` overrides when switching to the public endpoint.

HTTP CONNECT and SOCKS5 routes are supported. Requests use SOCKS5 remote DNS,
matching Chromium's routing. Public HTTPS clients do not need to join the VPN
service's Docker network. The hosted `/vpn-sticky-N/fetch` API is a fetch relay,
not a browser forward proxy. Its CONNECT hostname, authentication, and TLS setup
are documented in the [proxy-service README](https://github.com/rishi058/proxy-service#https-forward-proxy-for-chromium-and-curl).

Pin the route while its verified session is in use. Round-robin selection,
cookie-expiry-based rotation, and choosing another healthy sticky slot on failure
are **not implemented automatically** by this patch. Do not use per-request
rotation and assume existing verification cookies will remain valid.

### Validation and current limitations

- `python -m unittest src.post2.test_handler -v` with `PYTHONPATH=src`: 25 tests
  passed for the API-first/navigation change.
- An isolated ARM64 VPS run using the public HTTPS sticky proxy retrieved two
  share links with HTTP 200, `errno: 0`, and one reused verification session.
- Public HTTPS proxy authentication, fixed egress, and Chromium connectivity were
  tested separately; these do not guarantee destination verification succeeds.
- After deploying `fda8f67`, the bot-facing API retest on 2026-12-21 still failed:
  its browser/WebDriver connection hit a 120-second read timeout during
  verification. The non-blocking navigation hotfix addresses that implicit wait.
  A production-equivalent warmed-browser test subsequently retrieved metadata,
  but another fresh-browser attempt timed out waiting for verification.
  **Production TeraBox scraping is not confirmed consistently resolved.**

The document wait and widget polling limits are stage-specific, not a global
deadline. WebDriver startup/CDP commands have separate connection timeouts. A
healthy `/health` endpoint does not prove that a verification browser is working.
Keep certificate verification enabled; investigate proxy TLS and destination
challenge failures as separate stages.

---

#### `sessions.create`

Creates (or retrieves) a named persistent browser session.

**Request**
```json
{
  "cmd": "sessions.create",
  "session": "my-session"
}
```

**Response**
```json
{
  "status": "ok",
  "message": "Session created successfully.",
  "session": "my-session"
}
```

---

#### `sessions.list`

Lists all active session IDs.

**Request**
```json
{ "cmd": "sessions.list" }
```

**Response**
```json
{
  "status": "ok",
  "message": "",
  "sessions": ["my-session", "other-session"]
}
```

---

#### `sessions.destroy`

Destroys a named session and closes its browser.

**Request**
```json
{
  "cmd": "sessions.destroy",
  "session": "my-session"
}
```

**Response**
```json
{
  "status": "ok",
  "message": "The session has been removed."
}
```

---

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `HOST` | `0.0.0.0` | Server bind address |
| `PORT` | `8191` | Server port |
| `LOG_LEVEL` | `info` | Logging level (`debug`, `info`, `warning`, `error`) |
| `LOG_FILE` | — | Optional path to write log file |
| `LOG_HTML` | `false` | Log full page HTML in debug mode |
| `HEADLESS` | `true` | Run Chrome in headless mode |
| `DISABLE_MEDIA` | `false` | Block images/CSS/fonts globally |
| `PROXY_URL` | — | Legacy controller default when the request has no proxy |
| `PROXY_USERNAME` | — | Proxy username |
| `PROXY_PASSWORD` | — | Proxy password |
| `MAX_BROWSERS` | `3` | Max simultaneous headless Chrome instances for `request.post2` |
| `CF_SOLVE_TIMEOUT_MS` | `180000` | Timeout (ms) for CF challenge solve in `request.post2` (default 3 min) |
| `TURNSTILE_VERIFY_TIMEOUT_SECONDS` | `90` | Native/fallback widget polling timeout; document wait is capped at 30 seconds |
| `POST2_OUTBOUND_PROXY_URL` | — | Runtime outbound proxy for `request.post2` when no request/controller proxy is set; URI may include encoded credentials |
| `POST2_DB_PATH` | `/config/post2_db.json` | Path to the session cache file for `request.post2` |
