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
  Concurrent requests can reuse a session refreshed by another request. Cache
  writes have unique revisions, and conditional eviction cannot delete a newer
  session when a delayed request rejects an older one.
- Without a recipe, a cold session uses the standard Cloudflare bootstrap. A
  nonmatching target `403` is replayed after bootstrap only when `retry_safe` is
  `true`; it must not silently repeat a potentially mutating operation.
- Retryable browser/verification failures allow **two automatic retries: three
  route lifecycles maximum**, with one- and two-second pauses. A configured proxy
  pool advances to another route; a singleton retries that same route. Each
  lifecycle uses one proxy for its browser, verification, and target requests.
- Transient target POST transport failures and HTTP `500/502/503/504` are retried
  only with `retry_safe: true`. This is appropriate for read-only metadata or
  idempotent operations, not arbitrary writes: a lost response can mean a POST
  already committed. Successful empty bodies and permanent provider/input errors
  do not cause retries. Proxy-authentication and certificate errors fail fast.
- Native Turnstile console errors are reported promptly instead of waiting for a
  token from a widget that already failed. Invalid site keys/domain configuration
  fail without retrying; transient challenge failures can try another route.
- There is **no proactive expiry scheduler or VPN control-plane discovery**.
  Expired/rejected sessions refresh on demand. A fixed VPN slot can change IP;
  old cookies may then be rejected even though its proxy URL did not change.

**Additional fields**

| Field | Type | Required | Description |
|---|---|---|---|
| `base_url` | string | ✅ | Site home URL where the CF challenge is solved (e.g. `https://example.com`) |
| `post_endpoint` | string | ✅ | Path/endpoint to POST to, relative to `base_url` (e.g. `api/data`) |
| `post_json_body` | dict \| string | ✅ | JSON body for the POST — either a dict or a JSON-encoded string |
| `verification` | object | No | Optional verification recipe described below |
| `proxy` | object | No | Forward proxy used for browser, verification, and target requests |
| `retry_safe` | boolean | No | Default `false`; allow replay after an ambiguous target POST transport failure or transient server error only for read-only/idempotent operations |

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
  "retry_safe": true,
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
  "attempts": 1,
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
  "attempts": 3,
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

For automatic failover, set **`POST2_OUTBOUND_PROXY_URLS`** to a JSON array of
public forward-proxy URLs in the service's runtime secrets:

```text
POST2_OUTBOUND_PROXY_URLS=["https://vpn-sticky-1:<URL_ENCODED_RELAY_KEY>@forward-proxy.141.148.151.172.sslip.io:443","https://vpn-sticky-2:<URL_ENCODED_RELAY_KEY>@forward-proxy.141.148.151.172.sslip.io:443","https://vpn-sticky-3:<URL_ENCODED_RELAY_KEY>@forward-proxy.141.148.151.172.sslip.io:443"]
```

Prefer at least three healthy routes with distinct observed exits. The proxy
inventory can help choose them, but different sticky slots may share an exit and
their health does not establish that the destination will accept them. The solver
does not hardcode VPN slot names, read the VPN service's private network, or rotate
a proxy during verification. A previously cached route is preferred on subsequent
requests; cookies never move to another route. An invalid or empty JSON array
fails closed, rather than silently using direct VPS egress.

Keep real credentials in runtime secrets, not source, examples, or build-time
arguments. Incoming request bodies are logged, so server-side proxy configuration
is preferable when it avoids sending credentials in each request.

Precedence is explicit request `proxy`, then `POST2_OUTBOUND_PROXY_URLS`, then
`POST2_OUTBOUND_PROXY_URL`, then direct if none is configured. An explicit request
proxy is a singleton and disables pool selection for that request. The legacy `PROXY_URL` controller
setting can also populate a missing request proxy before `request.post2` runs;
avoid conflicting global settings. Remove old explicit
`socks5h://vpn-pool:...` overrides when switching to the public endpoint.

HTTP CONNECT and SOCKS5 routes are supported. Requests use SOCKS5 remote DNS,
matching Chromium's routing. Public HTTPS clients do not need to join the VPN
service's Docker network. The hosted `/vpn-sticky-N/fetch` API is a fetch relay,
not a browser forward proxy. Its CONNECT hostname, authentication, and TLS setup
are documented in the [proxy-service README](https://github.com/rishi058/proxy-service#https-forward-proxy-for-chromium-and-curl).

Chromium receives a credential-free `--proxy-server` before launch, so an
authenticated proxy cannot temporarily fall back to direct egress while its auth
extension starts. The Manifest V3 extension uses asynchronous authentication and
stays on disk until the browser quits. Proxy credentials are not supplied to an
origin server's HTTP-auth challenge.

Keep the selected sticky route stable while its verified session is in use. The
pool is an explicit configured list, not a health/IP-reputation oracle. Automatic
round-robin or cookie-expiry-based VPN rotation is not implemented. Do not use
per-connection rotation and assume existing verification cookies remain valid.

### Validation and current limitations

- `PYTHONPATH=src python -m unittest src.post2.test_handler src.post2.test_retries
  src.post2.test_db src.test_utils_proxy -v`: 52 focused tests passed.
- A failing VPS run exposed different exits: Python used the configured VPN while
  the fresh browser's first navigation used direct VPS egress. An uninstrumented
  native challenge also logged `600010` and a tunnel error. `600010` is a generic
  challenge failure, not proof that a particular IP is flagged.
- After correcting startup routing and Manifest V3 authentication, three fresh
  ARM64 VPS browsers on separate sticky routes each matched Python's observed
  egress. This checks routing, not destination acceptance.
- In a disposable VPS HTTP-server test, an injected unavailable first proxy
  failed, then real metadata retrieval succeeded on attempt 2 in 28.88 seconds.
  The second share link reused the verified route on attempt 1 in 2.13 seconds.
  Both returned target HTTP 200, `errno: 0`, and download/stream URLs.
- A final-candidate repeat of that unavailable-proxy test succeeded on attempt 2
  in 35.92 seconds, followed by a cached success in 2.20 seconds.
- An all-unavailable pool stopped after exactly 3 attempts, returned an error,
  and did not fall back to direct traffic.
- A separately injected native `600010` rejection on the first route recovered
  using real browser verification on the next route: metadata in 32.93 seconds,
  then the second share link using the cached route in 2.78 seconds. The injected
  failure tests recovery behavior; it is not a claim that an exit was flagged.
- These candidate-code checks used isolated containers and a separate session
  database. They did not overwrite or restart the production application.

These changes address confirmed routing/authentication defects and add bounded
recovery. They do **not** guarantee that Cloudflare accepts every browser or VPN
exit. Deploy the changed service and configure the pool before expecting the new
behavior from the production endpoint. The bot's read-only metadata request also
sets `retry_safe: true`; deploy that caller change for target-transport failover.

The document wait and widget polling limits are stage-specific, not a global
deadline, and `request.post2` does not currently apply the common `maxTimeout`
field as an end-to-end budget. Up to three attempts can take several minutes;
set the caller/reverse-proxy read timeout accordingly. WebDriver startup/CDP
commands have separate connection timeouts. A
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
