"""
post2/handler.py — Implements the request.post2 command for FlareSolverr.

request.post2 uses one route for each browser/verification/API lifecycle.
Retryable verification failures can start a fresh lifecycle on the next configured
route, up to three attempts total. Ambiguous target POSTs are retried only when
the caller explicitly declares them retry_safe.
"""
import hashlib
import json
import logging
import os
import re
import threading
import time
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import requests as stdlib_requests
from selenium.common.exceptions import NoSuchShadowRootException, StaleElementReferenceException
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from dtos import STATUS_OK, STATUS_ERROR, V1RequestBase, V1ResponseBase
from post2 import db
import utils


# ──────────────────────────────────────────────
# Concurrency controls & timeouts
# ──────────────────────────────────────────────
# Global limit on simultaneous browser instances (configurable via env).
# Reduce MAX_BROWSERS on small instances; each Chrome needs ~200-300 MB.
_MAX_BROWSERS = int(os.environ.get("MAX_BROWSERS", "3")) 
_browser_semaphore = threading.Semaphore(_MAX_BROWSERS)

# Timeout for the internal CF-challenge solve (ms).
# Deliberately decoupled from req.maxTimeout — CF challenges need time;
# the outer client can have a shorter timeout and retry independently.
# Render free containers are slow: 120 s gives Chrome a realistic window.
_CF_SOLVE_TIMEOUT_MS = int(os.environ.get("CF_SOLVE_TIMEOUT_MS", "180000")) # 180s = 3 min
_TURNSTILE_VERIFY_TIMEOUT_SECONDS = int(
    os.environ.get("TURNSTILE_VERIFY_TIMEOUT_SECONDS", "90")
)
_POST2_MAX_ATTEMPTS = 3  # Initial route lifecycle plus exactly two retries.
# Per-URL coalescing: only one inflight solve per base_url
_url_locks: dict[str, threading.Lock] = {}
_url_locks_guard = threading.Lock()


def _get_url_lock(base_url: str) -> threading.Lock:
    """Return (or create) a per-URL lock for coalescing concurrent solves."""
    with _url_locks_guard:
        if base_url not in _url_locks:
            _url_locks[base_url] = threading.Lock()
        return _url_locks[base_url]


class _Post2AttemptError(RuntimeError):
    """A failed browser/verification stage, before a successful target POST."""

    def __init__(self, message: str, *, retryable: bool = True,
                 status_code: int = 0, body=None):
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code
        self.body = body


# ──────────────────────────────────────────────
# Public entry point
# ──────────────────────────────────────────────

def cmd_request_post2(req: V1RequestBase) -> V1ResponseBase:
    """Handle the request.post2 command."""
    start_ts = int(time.time() * 1000)

    # ── Validate required fields ──────────────────────────────────────────
    if not req.base_url:
        return _error_response("Request parameter 'base_url' is mandatory.", start_ts)
    if not req.post_endpoint:
        return _error_response("Request parameter 'post_endpoint' is mandatory.", start_ts)
    if req.post_json_body is None:
        return _error_response("Request parameter 'post_json_body' is mandatory.", start_ts)

    base_url = req.base_url.rstrip("/") + "/"
    post_url = urljoin(base_url, req.post_endpoint)
    try:
        routes = _outbound_routes(req.proxy)
    except ValueError as exc:
        return _error_response(str(exc), start_ts)
    if type(req.retry_safe) is not bool:
        return _error_response("'retry_safe' must be a boolean.", start_ts)

    # Parse the JSON body (accepts string or dict)
    try:
        if isinstance(req.post_json_body, str):
            json_body = json.loads(req.post_json_body)
        else:
            json_body = req.post_json_body
    except (json.JSONDecodeError, TypeError) as e:
        return _error_response(f"'post_json_body' is not valid JSON: {e}", start_ts)

    logging.info(f"[post2] base_url={base_url}  post_url={post_url}")

    # Prefer a previously verified route instead of starting every request on a
    # rejected route. Ordering never allows cookies to move between routes.
    if len(routes) > 1:
        routes.sort(key=lambda route: db.get(_session_cache_key(base_url, route)) is None)

    for attempt in range(_POST2_MAX_ATTEMPTS):
        proxy = routes[attempt % len(routes)]
        route_key = _session_cache_key(base_url, proxy)
        route_label = route_key.rsplit("#proxy=", 1)[-1][:12] if proxy else "direct"
        logging.info("[post2] Attempt %s/%s route=%s", attempt + 1, _POST2_MAX_ATTEMPTS, route_label)
        try:
            resp_data, status_code, error = _post_on_route(
                base_url, post_url, json_body, req.verification, proxy,
                retry_safe=req.retry_safe,
            )
            # A lost response to a mutating POST can mean it already committed.
            # Only callers that know their operation is safe may replay it.
            retryable = req.retry_safe and (
                (status_code == 0 and not _permanent_transport_error(error))
                or status_code in (500, 502, 503, 504)
            )
        except _Post2AttemptError as exc:
            resp_data, status_code, error = exc.body, exc.status_code, str(exc)
            retryable = exc.retryable

        res = _post_response(resp_data, status_code, error, start_ts)
        res.attempts = attempt + 1
        if not retryable or attempt + 1 == _POST2_MAX_ATTEMPTS:
            return res
        logging.warning("[post2] Attempt %s failed (HTTP %s); retrying a fresh route lifecycle", attempt + 1, status_code)
        time.sleep(attempt + 1)


def _outbound_routes(explicit: dict | None) -> list:
    """Resolve an ordered pool; invalid configuration must not fall back direct."""
    if explicit is not None:
        routes = [explicit]
    elif os.environ.get("POST2_OUTBOUND_PROXY_URLS", "").strip():
        try:
            urls = json.loads(os.environ["POST2_OUTBOUND_PROXY_URLS"])
        except (ValueError, TypeError):
            raise ValueError("POST2_OUTBOUND_PROXY_URLS must be a nonempty JSON array of proxy URLs.") from None
        if not isinstance(urls, list) or not urls or any(not isinstance(url, str) for url in urls):
            raise ValueError("POST2_OUTBOUND_PROXY_URLS must be a nonempty JSON array of proxy URLs.")
        routes = [{"url": url} for url in dict.fromkeys(urls)]
    elif os.environ.get("POST2_OUTBOUND_PROXY_URL"):
        routes = [{"url": os.environ["POST2_OUTBOUND_PROXY_URL"]}]
    else:
        return [None]

    for route in routes:
        if not isinstance(route, dict) or not isinstance(route.get("url"), str):
            raise ValueError("'proxy' must be an object containing a proxy URL.")
        try:
            parsed = urlsplit(route["url"])
            valid = parsed.scheme in ("http", "https", "socks5", "socks5h") and parsed.hostname
            port = parsed.port
        except ValueError:
            valid, port = False, None
        if not valid or port == 0:
            raise ValueError("Proxy URLs require a supported scheme, hostname, and valid port.")
        if ("username" in route) != ("password" in route):
            raise ValueError("Proxy username and password must be supplied together.")
    return routes


def _post_on_route(base_url: str, post_url: str, json_body, verification: dict | None,
                   proxy: dict | None, *, retry_safe: bool = False):
    """One route lifecycle: at most one browser refresh, never recursive retries."""
    cache_key = _session_cache_key(base_url, proxy)
    session = db.get(cache_key)
    if session is None and verification:
        # Let the API request decide whether its configured verification flow
        # is needed. A standard page-challenge solve cannot complete an
        # application-owned handshake and can time out before this API is called.
        session = {"cookies": [], "headers": {"User-Agent": utils.USER_AGENT or ""}}
        logging.info(f"[post2] No verified session for {base_url}; trying API before browser verification")

    if session is None:
        # Coalesced solve: per-URL lock ensures only one browser solve
        url_lock = _get_url_lock(cache_key)
        with url_lock:
            # Double-check: another thread may have just solved & cached it
            session = db.get(cache_key)
            if session is None:
                logging.info(f"[post2] Cache MISS for {base_url} — solving CF challenge...")
                _browser_semaphore.acquire()
                try:
                    session = _solve_and_cache(base_url, proxy)
                finally:
                    _browser_semaphore.release()
                if session is None:
                    raise _Post2AttemptError("Failed to solve the browser challenge.")

    # ── Step 2: Make the JSON POST ────────────────────────────────────────
    resp_data, status_code, error = _do_post(post_url, json_body, session, proxy)

    # ── Step 3: Complete the site's Turnstile verification when required ─
    # Some sites allow the initial Cloudflare page request but protect their
    # API with a second Turnstile-backed handshake. The caller describes that
    # handshake; its response cookies are cached before retrying the request.
    needs_verification = verification and _requires_verification(resp_data, status_code, verification)
    if needs_verification or (status_code == 403 and retry_safe):
        failed_session = session
        url_lock = _get_url_lock(cache_key)
        with url_lock:
            latest_session = db.get(cache_key)
            # Each DB write has a unique revision, not a millisecond timestamp.
            if latest_session is not None and latest_session != failed_session:
                session = latest_session
            else:
                # Compare-and-remove preserves a refresh performed by a peer.
                db.remove_if_current(cache_key, failed_session)
                _browser_semaphore.acquire()
                try:
                    if needs_verification:
                        session = _verify_and_cache(base_url, verification, proxy)
                    else:
                        session = _solve_and_cache(base_url, proxy)
                except _Post2AttemptError as exc:
                    exc.status_code, exc.body = status_code, resp_data
                    raise
                finally:
                    _browser_semaphore.release()

        if session is not None:
            resp_data, status_code, error = _do_post(post_url, json_body, session, proxy)
        else:
            raise _Post2AttemptError(
                "Browser verification failed; see service logs for details.",
                status_code=status_code, body=resp_data,
            )

        if (status_code == 403 and retry_safe) or (verification and _requires_verification(resp_data, status_code, verification)):
            db.remove_if_current(cache_key, session)
            raise _Post2AttemptError(
                "Target still requires verification after refreshing the session.",
                status_code=status_code, body=resp_data,
            )

    return resp_data, status_code, error


def _post_response(body, status_code: int, error: str | None, start_ts: int) -> V1ResponseBase:
    res = V1ResponseBase({})
    res.time_taken = f"{round((time.time() * 1000 - start_ts) / 1000)} sec"
    successful = not error and 200 <= status_code < 300
    res.status = STATUS_OK if successful else STATUS_ERROR
    res.message = "OK" if successful else error or f"Target returned HTTP {status_code}."
    res.target_url_response = {
        "status_code": status_code, "body": body,
        "error": None if successful else res.message,
    }
    return res


def _safe_error(error) -> str:
    return re.sub(r"(?i)((?:https?|socks5h?)://)[^/@\s]+@", r"\1[REDACTED]@", str(error))


def _permanent_transport_error(error) -> bool:
    message = str(error or "").lower()
    return any(marker in message for marker in (
        "407 proxy authentication", "certificate_verify_failed", "invalidproxyurl", "invalid proxy url",
        "err_invalid_auth_credentials", "err_proxy_auth_unsupported",
        "err_cert_authority_invalid", "err_cert_common_name_invalid", "err_cert_date_invalid",
    ))


# ──────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────

def _session_cache_key(base_url: str, proxy: dict | None) -> str:
    """Isolate cookies and in-flight verification by outbound route."""
    if not proxy:
        return base_url
    digest = hashlib.sha256(json.dumps(proxy, sort_keys=True).encode()).hexdigest()
    return f"{base_url}#proxy={digest}"


def _browser_proxy(proxy: dict | None) -> dict | None:
    if not proxy:
        return None
    result = dict(proxy)
    parsed = urlsplit(result["url"])
    if parsed.username is not None:
        result.setdefault("username", unquote(parsed.username))
        result.setdefault("password", unquote(parsed.password or ""))
        parsed = parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[1])
    if parsed.scheme == "socks5h":
        parsed = parsed._replace(scheme="socks5")
    result["url"] = urlunsplit(parsed)
    return result


def _request_proxies(proxy: dict | None) -> dict | None:
    if not proxy:
        return None
    parsed = urlsplit(proxy["url"])
    if "username" in proxy and "password" in proxy:
        host = parsed.netloc.rsplit("@", 1)[-1]
        username = quote(str(proxy["username"]), safe="")
        password = quote(str(proxy["password"]), safe="")
        parsed = parsed._replace(netloc=f"{username}:{password}@{host}")
    # Use remote DNS, matching Chromium's SOCKS5 behaviour.
    if parsed.scheme == "socks5":
        parsed = parsed._replace(scheme="socks5h")
    url = urlunsplit(parsed)
    return {"http": url, "https": url}


def _solve_and_cache(base_url: str, proxy: dict | None = None) -> dict | None:
    """
    Directly invoke FlareSolverr's internal request.get handler to solve the
    CF challenge (no HTTP round-trip — works on Render / any platform).
    Persists full session data (cookies, headers incl. User-Agent)
    to db.json and returns a session dict.
    Raises a classified attempt error on browser/bootstrap failure.

    Uses _CF_SOLVE_TIMEOUT_MS (env: CF_SOLVE_TIMEOUT_MS, default 120 s)
    instead of the outer request's maxTimeout — CF challenges need their own
    window independent of what the client specified.
    """
    # Lazy import to avoid circular dependency
    # (flaresolverr_service imports post2.handler at module level)
    from flaresolverr_service import _cmd_request_get

    try:
        # Build a minimal V1RequestBase for request.get
        internal_req = V1RequestBase({
            "cmd": "request.get",
            "url": base_url,
            "maxTimeout": _CF_SOLVE_TIMEOUT_MS,
            "returnOnlyCookies": False,  # we want headers too
            "proxy": _browser_proxy(proxy),
        })
        res = _cmd_request_get(internal_req)
    except Exception as e:
        logging.error("[post2] Error solving CF challenge for %s: %s", base_url, _safe_error(e))
        raise _Post2AttemptError(
            "Browser bootstrap failed; see service logs for details.",
            retryable=not _permanent_transport_error(e),
        ) from e

    if res.status != STATUS_OK:
        logging.error("[post2] CF challenge failed for %s: %s", base_url, _safe_error(res.message))
        raise _Post2AttemptError(
            "Browser bootstrap failed; see service logs for details.",
            retryable=not _permanent_transport_error(res.message),
        )

    solution = res.solution
    if solution is None:
        logging.error(f"[post2] No solution returned for {base_url}")
        return None

    user_agent = solution.userAgent or ""
    cookies = solution.cookies or []        # list of Selenium cookie dicts
    headers = solution.headers or {}        # response headers (if available)
    # Merge User-Agent into headers so everything lives in one place
    headers["User-Agent"] = user_agent
    # NOTE: cf_clearance is already inside `cookies` as a dict with
    #       {"name": "cf_clearance", "value": "...", ...}
    #       No need to extract it separately — it's saved with all cookies.

    cache_key = _session_cache_key(base_url, proxy)
    db.put(cache_key, cookies, headers)
    logging.info(f"[post2] Challenge solved for {base_url}, full session cached.")

    # Return the persisted record so its revision can distinguish this session
    # from a verification refresh performed by a concurrent request.
    return db.get(cache_key)


def _requires_verification(response_data, status_code: int, verification: dict) -> bool:
    """Evaluate a caller-supplied trigger against the target response."""
    trigger = verification.get("trigger") or {}
    expected_status = trigger.get("status_code")
    if expected_status is not None and status_code != expected_status:
        return False

    field = trigger.get("field")
    if field is None:
        return expected_status is not None
    if not isinstance(response_data, dict):
        return False
    return response_data.get(field) == trigger.get("equals")


def _verify_and_cache(base_url: str, verification: dict, proxy: dict | None = None) -> dict | None:
    """Solve the embedded Turnstile widget, verify it, and cache pass cookies."""
    driver = None
    endpoint = verification.get("endpoint")
    site_key = verification.get("site_key")
    token_field = verification.get("token_field")
    if not endpoint or not site_key or not token_field:
        raise _Post2AttemptError(
            "Verification requires endpoint, site_key, and token_field.", retryable=False,
        )

    verify_url = urljoin(base_url, endpoint)

    try:
        # Explicit document readiness below owns navigation timing; ChromeDriver
        # must not add its implicit full-page wait to every CDP command.
        driver = utils.get_webdriver(_browser_proxy(proxy), page_load_strategy="none")
        blocked_urls = verification.get("blocked_urls") or []
        if blocked_urls:
            # Browser-local filtering, supplied by the caller. Do not change
            # DNS or bake site-specific advertising rules into the service.
            driver.execute_cdp_cmd("Network.enable", {})
            driver.execute_cdp_cmd("Network.setBlockedURLs", {"urls": blocked_urls})
        _observe_page_verification(driver, verify_url)
        logging.info("[post2] Opening verification document for %s", base_url)
        _navigate_for_verification(driver, base_url)
        logging.info("[post2] Verification document ready for %s", base_url)
        token = _wait_for_turnstile_token(driver, site_key)

        # WebDriver's get_cookies() is scoped to the current URL. Include the
        # API endpoint to retain HttpOnly verification cookies with Path=/api.
        cookies = driver.execute_cdp_cmd(
            "Network.getCookies", {"urls": [base_url, verify_url]}
        ).get("cookies", [])
        for cookie in cookies:
            if cookie.get("expires", -1) > 0:
                cookie["expiry"] = int(cookie["expires"])
        user_agent = driver.execute_script("return navigator.userAgent;")
        page_response = driver.execute_script(
            "return window.__flaresolverrVerificationResponse || null;"
        )
        response_cookies = None
        if page_response is not None:
            # The page already submitted its one-use token. Never replay it.
            response_status = page_response["status"]
            response_data = page_response.get("body")
        else:
            if not token:
                raise RuntimeError("Verification completed without a token or page response")
            headers = _request_headers(verify_url, user_agent)
            verify_body = dict(verification.get("body") or {})
            verify_body[token_field] = token
            response = stdlib_requests.post(
                verify_url,
                headers=headers,
                cookies={cookie["name"]: cookie["value"] for cookie in cookies},
                json=verify_body,
                timeout=60,
                proxies=_request_proxies(proxy),
            )
            response_status = response.status_code
            response_cookies = response.cookies
            try:
                response_data = response.json()
            except Exception:
                response_data = None

        expected_status = verification.get("success_status", 200)
        success_field = verification.get("success_field")
        success_value = verification.get("success_value", True)
        verified = response_status == expected_status
        if success_field is not None:
            verified = (
                verified
                and isinstance(response_data, dict)
                and response_data.get(success_field) == success_value
            )

        if not verified:
            raise _Post2AttemptError(
                f"Verification endpoint rejected the challenge (HTTP {response_status}).",
                retryable=response_status in (403, 429) or response_status >= 500,
            )

        if response_cookies is not None:
            cookies = _merge_response_cookies(cookies, response_cookies)
        session = {"cookies": cookies, "headers": {"User-Agent": user_agent}}
        db.put(_session_cache_key(base_url, proxy), session["cookies"], session["headers"])
        logging.info(f"[post2] Turnstile verification completed for {base_url}")
        return db.get(_session_cache_key(base_url, proxy)) or session
    except _Post2AttemptError as exc:
        logging.error("[post2] Turnstile verification failed for %s: %s", base_url, exc)
        raise
    except Exception as exc:
        logging.error("[post2] Turnstile verification error for %s: %s", base_url, _safe_error(exc))
        raise _Post2AttemptError(
            "Browser verification failed; see service logs for details.",
            retryable=not _permanent_transport_error(exc),
        ) from exc
    finally:
        if driver is not None:
            try:
                if utils.PLATFORM_VERSION == "nt":
                    driver.close()
                driver.quit()
            except Exception:
                logging.debug("[post2] Failed to close Turnstile browser", exc_info=True)


def _navigate_for_verification(driver, base_url: str) -> None:
    """Wait for the document, not third-party frames/ads that may never finish."""
    result = driver.execute_cdp_cmd("Page.navigate", {"url": base_url})
    if result.get("errorText"):
        raise RuntimeError(f"Verification navigation failed: {result['errorText']}")
    WebDriverWait(driver, min(30, _TURNSTILE_VERIFY_TIMEOUT_SECONDS)).until(
        lambda browser: browser.execute_script(
            "return ['http:', 'https:'].includes(location.protocol) && !!document.body && document.readyState !== 'loading';"
        )
    )


def _observe_page_verification(driver, verify_url: str) -> None:
    """Observe a page-owned fetch handshake without reading/replaying its token."""
    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": """
        (() => {
            const verifyUrl = VERIFY_URL;
            const originalFetch = window.fetch;
            window.__flaresolverrVerificationPending = false;
            window.__flaresolverrVerificationResponse = null;
            window.fetch = async function(...args) {
                const requestUrl = args[0] instanceof Request ? args[0].url : String(args[0]);
                const observed = new URL(requestUrl, location.href).href === verifyUrl;
                if (observed) window.__flaresolverrVerificationPending = true;
                try {
                    const response = await originalFetch.apply(this, args);
                    if (observed) {
                        let body = null;
                        try { body = await response.clone().json(); } catch (_) {}
                        window.__flaresolverrVerificationResponse = {status: response.status, body};
                    }
                    return response;
                } finally {
                    if (observed) window.__flaresolverrVerificationPending = false;
                }
            };
        })();
    """.replace("VERIFY_URL", json.dumps(verify_url))})


def _wait_for_turnstile_token(driver, site_key: str) -> str | None:
    """Prefer the native widget; return None when the page submits verification."""
    started = time.monotonic()
    deadline = started + _TURNSTILE_VERIFY_TIMEOUT_SECONDS
    clicked_frames = set()
    widget_rendered = False
    interaction_sent = False
    native_seen = False
    native_missing_since = None

    while time.monotonic() < deadline:
        state = driver.execute_script(
            """
            const inputs = document.querySelectorAll(
              'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]'
            );
            let token = window.__flaresolverrTurnstileToken || null;
            for (const input of inputs) {
              if (input.value) token = input.value;
            }
            return {
                token,
                response: window.__flaresolverrVerificationResponse || null,
                pending: !!window.__flaresolverrVerificationPending,
                error: window.__flaresolverrTurnstileError || null,
                native: [...inputs].some(i => !i.closest('#flaresolverr-turnstile')),
                available: typeof window.turnstile === 'object'
            };
            """
        )
        if state.get("response") is not None:
            return None
        if state.get("error"):
            raise _turnstile_error(state["error"])
        if state.get("token") and not state.get("pending"):
            return state["token"]
        # Page-owned widgets often consume their error callback and remove the
        # iframe, leaving no token/error in the DOM. Read only the vendor's
        # sanitized error code, without wrapping or changing its native API.
        native_error = _native_turnstile_error(driver)
        if native_error:
            raise _turnstile_error(native_error)

        if state.get("native"):
            native_seen = True
            native_missing_since = None
        elif native_seen and not state.get("pending"):
            if native_missing_since is None:
                native_missing_since = time.monotonic()
            elif time.monotonic() - native_missing_since >= 2:
                raise RuntimeError("Page Turnstile widget closed without completing verification")

        # Give interaction/idle-triggered page widgets time to appear. Render
        # a fallback only if the page has not provided a widget of its own.
        if state.get("available") and not native_seen and not widget_rendered and time.monotonic() - started >= 5:
            widget_rendered = bool(driver.execute_script(
                """
                const siteKey = arguments[0];
                let container = document.getElementById('flaresolverr-turnstile');
                if (!container) {
                  container = document.createElement('div');
                  container.id = 'flaresolverr-turnstile';
                  container.style.cssText =
                    'position:fixed;z-index:2147483647;top:20px;left:20px';
                  document.body.appendChild(container);
                }
                try {
                  window.turnstile.render(container, {
                    sitekey: siteKey,
                    appearance: 'always',
                    callback: token => {
                      window.__flaresolverrTurnstileToken = token;
                    },
                    'error-callback': code => {
                      window.__flaresolverrTurnstileError = String(code);
                    },
                    'timeout-callback': () => {
                      window.__flaresolverrTurnstileError = 'timeout';
                    }
                  });
                  return true;
                } catch (error) {
                  return false;
                }
                """,
                site_key,
            ))
        elif not interaction_sent and not native_seen and not widget_rendered:
            # The site loads Turnstile after the first user interaction.
            try:
                ActionChains(driver).move_by_offset(1, 1).click().perform()
            except Exception:
                driver.execute_script(
                    "window.dispatchEvent(new PointerEvent('pointerdown', {bubbles:true}));"
                )
            interaction_sent = True

        frames = _find_turnstile_frames(driver)
        for frame in frames:
            frame_id = getattr(frame, "id", str(frame))
            if frame_id in clicked_frames:
                continue
            try:
                size = frame.size
                if not frame.is_displayed() or size["width"] < 100 or size["height"] < 30:
                    continue
                driver.switch_to.frame(frame)
                checkboxes = driver.find_elements(By.CSS_SELECTOR, 'input[type="checkbox"]')
                if checkboxes:
                    checkboxes[0].click()
                else:
                    driver.switch_to.default_content()
                    # The checkbox can itself be inside a closed shadow root.
                    # Click its position near the frame's left edge rather
                    # than the frame centre (which is only label text).
                    checkbox_offset = 30 - size["width"] / 2
                    ActionChains(driver).move_to_element_with_offset(
                        frame, checkbox_offset, 0
                    ).click().perform()
                clicked_frames.add(frame_id)
            except Exception:
                logging.debug("[post2] Turnstile frame click failed", exc_info=True)
            finally:
                driver.switch_to.default_content()

        time.sleep(1)

    raise TimeoutError("Timed out waiting for a Turnstile verification token")


def _turnstile_error(code) -> _Post2AttemptError:
    code = str(code)
    if not (len(code) == 6 and code.isdigit()) and code != "timeout":
        code = "unknown"
    permanent = {"110100", "110110", "110200", "200100", "400020", "400021", "400070"}
    return _Post2AttemptError(
        f"Turnstile widget reported error {code}", retryable=code not in permanent,
    )


def _native_turnstile_error(driver) -> str | None:
    try:
        for entry in driver.get_log("browser"):
            message = entry.get("message", "")
            if "turnstile" in message.lower():
                match = re.search(r"\bError:\s*([0-9]{6})\b", message, re.IGNORECASE)
                if match:
                    return match.group(1)
    except Exception:
        # Some WebDriver implementations do not provide browser logs. Native
        # DOM/fetch observation and the existing polling timeout still apply.
        pass
    return None


def _find_turnstile_frames(driver) -> list:
    """Find both legacy iframes and the widget's shadow-root iframe."""
    selector = 'iframe[src*="challenges.cloudflare.com"], iframe[title*="Cloudflare"]'
    frames = driver.find_elements(By.CSS_SELECTOR, selector)
    # Modern Turnstile inserts its iframe into a closed shadow root. Normal
    # document selectors cannot see it, but WebDriver's shadow-root API can.
    hosts = driver.find_elements(By.CSS_SELECTOR, "#flaresolverr-turnstile div")
    for element in driver.find_elements(
        By.CSS_SELECTOR, 'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]'
    ):
        try:
            hosts.extend(element.find_element(By.XPATH, "..").find_elements(By.CSS_SELECTOR, "div"))
        except StaleElementReferenceException:
            continue
    for host in hosts:
        try:
            frames.extend(host.shadow_root.find_elements(By.CSS_SELECTOR, selector))
        except (NoSuchShadowRootException, StaleElementReferenceException):
            continue
    return list({frame.id: frame for frame in frames}.values())


def _merge_response_cookies(cookies: list, response_cookies) -> list:
    """Merge requests response cookies into Selenium-style cookie records."""
    merged = {cookie["name"]: dict(cookie) for cookie in cookies}
    for cookie in response_cookies:
        record = {
            "name": cookie.name,
            "value": cookie.value,
            "path": cookie.path or "/",
            "secure": cookie.secure,
        }
        if cookie.domain:
            record["domain"] = cookie.domain
        if cookie.expires:
            record["expiry"] = cookie.expires
        merged[cookie.name] = record
    return list(merged.values())


def _request_headers(post_url: str, user_agent: str) -> dict:
    from urllib.parse import urlparse

    parsed = urlparse(post_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    return {
        "User-Agent": user_agent,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": origin,
        "Referer": origin + "/",
    }


def _do_post(post_url: str, json_body: dict, session: dict, proxy: dict | None = None):
    """
    Make a JSON POST to post_url using the given session (userAgent + cookies).
    Returns (response_data, status_code, error_message).
    response_data is the parsed JSON if successful, or raw text otherwise.
    """
    cookies_list = session["cookies"]
    # Selenium returns cookies as list of dicts; requests needs name→value dict
    cookies_dict = {c["name"]: c["value"] for c in cookies_list}

    headers = _request_headers(post_url, session["headers"].get("User-Agent", ""))

    try:
        resp = stdlib_requests.post(
            post_url,
            headers=headers,
            cookies=cookies_dict,
            json=json_body,
            timeout=60,
            proxies=_request_proxies(proxy),
        )
        status_code = resp.status_code
        logging.info(f"[post2] POST {post_url} → HTTP {status_code}")
        try:
            return resp.json(), status_code, None
        except Exception:
            return resp.text, status_code, None
    except Exception as e:
        error = _safe_error(e)
        logging.error("[post2] Request error for %s: %s", post_url, error)
        return None, 0, error


def _error_response(message: str, start_ts: int) -> V1ResponseBase:
    res = V1ResponseBase({})
    res.status = STATUS_ERROR
    res.message = message
    elapsed_sec = round((time.time() * 1000 - start_ts) / 1000)
    res.time_taken = f"{elapsed_sec} sec"
    return res
