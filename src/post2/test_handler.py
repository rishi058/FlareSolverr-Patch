import unittest
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, call, patch

from requests.cookies import RequestsCookieJar
from selenium.common.exceptions import NoSuchShadowRootException
from selenium.webdriver.common.by import By

from dtos import V1RequestBase
from post2 import handler


class RequestPost2VerificationTests(unittest.TestCase):
    def setUp(self):
        # Navigation is covered separately; preserve the stage boundary here.
        self.enterContext(patch.object(
            handler, "_navigate_for_verification", side_effect=lambda driver, url: driver.get(url),
        ))
        self.enterContext(patch.object(handler.db, "remove_if_current", return_value=True))

    @patch.object(handler.db, "get", return_value=None)
    @patch.object(handler, "_solve_and_cache")
    @patch.object(handler, "_verify_and_cache")
    @patch.object(handler, "_do_post")
    def test_cold_cache_calls_api_then_native_verification_without_standard_bootstrap(
        self, do_post, verify, solve, db_get
    ):
        verified = {"cookies": [{"name": "pass", "value": "ok"}], "headers": {}}
        verify.return_value = verified
        do_post.side_effect = [
            ({"code": "VERIFY_REQUIRED"}, 403, None),
            ({"files": ["video"]}, 200, None),
        ]
        recipe = {"trigger": {"field": "code", "equals": "VERIFY_REQUIRED"}}

        response = handler.cmd_request_post2(V1RequestBase({
            "base_url": "https://protected.example/", "post_endpoint": "api/file",
            "post_json_body": {}, "verification": recipe,
        }))

        self.assertEqual(response.status, "ok")
        self.assertEqual(response.target_url_response["body"], {"files": ["video"]})
        solve.assert_not_called()
        verify.assert_called_once_with("https://protected.example/", recipe, None)
        self.assertEqual(do_post.call_args_list[0].args[2]["cookies"], [])
        self.assertIs(do_post.call_args_list[1].args[2], verified)

    @patch.object(handler.db, "get", return_value=None)
    @patch.object(handler, "_solve_and_cache")
    @patch.object(handler, "_verify_and_cache")
    @patch.object(handler, "_do_post", return_value=({"files": []}, 200, None))
    def test_cold_cache_does_not_open_browser_when_api_accepts_request(
        self, do_post, verify, solve, db_get
    ):
        response = handler.cmd_request_post2(V1RequestBase({
            "base_url": "https://protected.example/", "post_endpoint": "api/file",
            "post_json_body": {}, "verification": {"trigger": {"status_code": 403}},
        }))

        self.assertEqual(response.status, "ok")
        solve.assert_not_called()
        verify.assert_not_called()
        do_post.assert_called_once()

    @patch.object(handler.db, "get", return_value=None)
    @patch.object(handler, "_solve_and_cache", return_value={"cookies": [], "headers": {}})
    @patch.object(handler, "_do_post", return_value=({"files": []}, 200, None))
    def test_standard_bootstrap_is_preserved_without_verification_recipe(self, do_post, solve, db_get):
        response = handler.cmd_request_post2(V1RequestBase({
            "base_url": "https://protected.example/", "post_endpoint": "api/file", "post_json_body": {},
        }))

        self.assertEqual(response.status, "ok")
        solve.assert_called_once_with("https://protected.example/", None)

    @patch.object(handler.db, "remove")
    @patch.object(handler.db, "get", return_value=None)
    @patch.object(handler, "_solve_and_cache", return_value={"cookies": [], "headers": {}})
    @patch.object(handler, "_do_post", side_effect=[("Access denied", 403, None), ({"files": []}, 200, None)])
    def test_nonmatching_403_keeps_standard_challenge_fallback(self, do_post, solve, db_get, db_remove):
        response = handler.cmd_request_post2(V1RequestBase({
            "base_url": "https://protected.example/", "post_endpoint": "api/file", "post_json_body": {},
            "verification": {"trigger": {"field": "code", "equals": "VERIFY_REQUIRED"}},
            "retry_safe": True,
        }))

        self.assertEqual(response.status, "ok")
        solve.assert_called_once_with("https://protected.example/", None)
        self.assertEqual(do_post.call_count, 2)

    def test_detects_verification_challenge(self):
        recipe = {
            "trigger": {
                "status_code": 403,
                "field": "gate",
                "equals": "VERIFY",
            }
        }
        self.assertTrue(handler._requires_verification({"gate": "VERIFY"}, 403, recipe))
        self.assertFalse(handler._requires_verification({"gate": "OTHER"}, 403, recipe))
        self.assertFalse(handler._requires_verification({"gate": "VERIFY"}, 200, recipe))

    @patch.object(handler.db, "get")
    @patch.object(handler, "_verify_and_cache")
    @patch.object(handler, "_do_post")
    def test_verifies_and_retries_original_post(self, do_post, verify_and_cache, db_get):
        initial_session = {
            "cookies": [],
            "headers": {"User-Agent": "test"},
            "cached_at": 1,
        }
        verified_session = {
            "cookies": [{"name": "tdl_pass", "value": "pass"}],
            "headers": {"User-Agent": "test"},
        }
        db_get.return_value = initial_session
        verify_and_cache.return_value = verified_session
        do_post.side_effect = [
            ({"success": False, "code": "CHALLENGE_REQUIRED"}, 403, None),
            ({"errno": 0, "list": [{"server_filename": "video.mp4"}]}, 200, None),
        ]

        response = handler.cmd_request_post2(V1RequestBase({
            "cmd": "request.post2",
            "base_url": "https://protected.example/",
            "post_endpoint": "api/resource",
            "post_json_body": {"resource": "example"},
            "verification": {
                "trigger": {
                    "status_code": 403,
                    "field": "code",
                    "equals": "CHALLENGE_REQUIRED",
                },
                "endpoint": "api/session/verify",
                "site_key": "test-site-key",
                "token_field": "token",
                "success_field": "success",
            },
        }))

        self.assertEqual(response.status, "ok")
        self.assertEqual(response.target_url_response["status_code"], 200)
        self.assertEqual(do_post.call_count, 2)
        verify_and_cache.assert_called_once_with(
            "https://protected.example/",
            {
                "trigger": {
                    "status_code": 403,
                    "field": "code",
                    "equals": "CHALLENGE_REQUIRED",
                },
                "endpoint": "api/session/verify",
                "site_key": "test-site-key",
                "token_field": "token",
                "success_field": "success",
            },
            None,
        )

    def test_merges_verification_response_cookies(self):
        response_cookies = Mock()
        response_cookies.__iter__ = Mock(return_value=iter([
            SimpleNamespace(
                name="tdl_pass",
                value="verified",
                path="/api",
                secure=True,
                domain="teraboxdl.site",
                expires=123,
            )
        ]))

        result = handler._merge_response_cookies(
            [{"name": "cf_clearance", "value": "clear"}],
            response_cookies,
        )

        self.assertEqual({cookie["name"] for cookie in result}, {"cf_clearance", "tdl_pass"})
        self.assertEqual(next(cookie for cookie in result if cookie["name"] == "tdl_pass")["value"], "verified")

    def test_finds_shadow_root_and_legacy_frames(self):
        driver = Mock()
        legacy_frame = Mock()
        shadow_frame = Mock()
        plain_host = Mock()
        type(plain_host).shadow_root = PropertyMock(side_effect=NoSuchShadowRootException())
        shadow_host = Mock()
        shadow_host.shadow_root.find_elements.return_value = [shadow_frame]
        driver.find_elements.side_effect = [[legacy_frame], [plain_host, shadow_host], []]

        self.assertEqual(handler._find_turnstile_frames(driver), [legacy_frame, shadow_frame])
        self.assertEqual(driver.find_elements.call_args_list[1].args, (
            By.CSS_SELECTOR, "#flaresolverr-turnstile div"
        ))

    @patch.object(handler.time, "sleep")
    @patch.object(handler, "ActionChains")
    @patch.object(handler, "_find_turnstile_frames")
    def test_clicks_checkbox_position_when_checkbox_dom_is_hidden(
        self, find_frames, action_chains, sleep
    ):
        driver = Mock()
        driver.execute_script.side_effect = [
            {"native": True}, {"token": "verified-token"},
        ]
        driver.find_elements.return_value = []
        frame = Mock(id="shadow-frame", size={"width": 300, "height": 65})
        find_frames.return_value = [frame]
        actions = action_chains.return_value
        actions.move_to_element_with_offset.return_value = actions
        actions.click.return_value = actions

        self.assertEqual(handler._wait_for_turnstile_token(driver, "caller-key"), "verified-token")
        actions.move_to_element_with_offset.assert_called_once_with(frame, -120, 0)
        self.assertEqual(driver.execute_script.call_count, 2)

    @patch.object(handler.db, "put")
    @patch.object(handler.stdlib_requests, "post")
    @patch.object(handler, "_wait_for_turnstile_token", return_value="fresh-token")
    @patch.object(handler.utils, "get_webdriver")
    def test_verification_filters_only_caller_supplied_urls(
        self, get_webdriver, get_token, post, db_put
    ):
        driver = get_webdriver.return_value
        driver.execute_cdp_cmd.return_value = {"cookies": [{"name": "clearance", "value": "clear"}]}
        driver.execute_script.side_effect = ["browser-agent", None]
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"verified": True}
        post.return_value.cookies = RequestsCookieJar()
        post.return_value.cookies.set("pass", "fresh", path="/api")

        recipe = {
            "endpoint": "session/check", "site_key": "caller-key",
            "token_field": "challenge_token", "success_field": "verified",
            "body": {"purpose": "download"},
            "blocked_urls": ["*://ads.example/*"],
        }
        proxy = {"url": "socks5h://127.0.0.1:18550"}
        session = handler._verify_and_cache("https://protected.example/", recipe, proxy)

        driver.assert_has_calls([
            call.execute_cdp_cmd("Network.enable", {}),
            call.execute_cdp_cmd("Network.setBlockedURLs", {"urls": recipe["blocked_urls"]}),
        ])
        driver.get.assert_called_once_with("https://protected.example/")
        get_token.assert_called_once_with(driver, "caller-key")
        get_webdriver.assert_called_once_with(
            {"url": "socks5://127.0.0.1:18550"}, page_load_strategy="none",
        )
        self.assertEqual(post.call_args.args[0], "https://protected.example/session/check")
        self.assertEqual(post.call_args.kwargs["proxies"], {
            "http": "socks5h://127.0.0.1:18550", "https": "socks5h://127.0.0.1:18550",
        })
        self.assertEqual(post.call_args.kwargs["json"], {
            "purpose": "download", "challenge_token": "fresh-token"
        })
        self.assertEqual({cookie["name"] for cookie in session["cookies"]}, {"clearance", "pass"})
        db_put.assert_called_once()
        driver.quit.assert_called_once()

    @patch.object(handler.time, "sleep")
    @patch.object(handler, "ActionChains")
    @patch.object(handler, "_find_turnstile_frames")
    def test_does_not_click_placeholder_frame_before_it_is_rendered(
        self, find_frames, action_chains, sleep
    ):
        driver = Mock()
        driver.execute_script.side_effect = [
            {"native": True}, {"native": True}, {"token": "token"},
        ]
        driver.find_elements.return_value = []
        frame = Mock(id="frame")
        type(frame).size = PropertyMock(side_effect=[
            {"width": 1, "height": 1}, {"width": 300, "height": 65},
        ])
        find_frames.return_value = [frame]

        self.assertEqual(handler._wait_for_turnstile_token(driver, "key"), "token")
        action_chains.return_value.move_to_element_with_offset.assert_called_once_with(frame, -120, 0)

    def test_page_owned_verification_does_not_render_a_second_widget(self):
        driver = Mock()
        driver.execute_script.return_value = {"response": {"status": 200, "body": {"success": True}}}

        self.assertIsNone(handler._wait_for_turnstile_token(driver, "key"))
        driver.execute_script.assert_called_once()

    def test_client_error_is_reported_without_waiting_for_timeout(self):
        driver = Mock()
        driver.execute_script.return_value = {"error": "600010"}

        with self.assertRaisesRegex(RuntimeError, "error 600010"):
            handler._wait_for_turnstile_token(driver, "key")

    @patch.object(handler.time, "sleep")
    @patch.object(handler, "_find_turnstile_frames", return_value=[])
    def test_pending_page_handshake_does_not_return_its_one_use_token(self, find_frames, sleep):
        driver = Mock()
        driver.execute_script.side_effect = [
            {"token": "one-use-token", "pending": True, "native": True},
            {"response": {"status": 200, "body": {"success": True}}},
        ]

        self.assertIsNone(handler._wait_for_turnstile_token(driver, "key"))
        self.assertEqual(driver.execute_script.call_count, 2)

    @patch.object(handler.time, "monotonic", return_value=100)
    @patch.object(handler.time, "sleep")
    @patch.object(handler, "ActionChains")
    @patch.object(handler, "_find_turnstile_frames", return_value=[])
    def test_fallback_render_still_works_on_pages_without_a_native_widget(
        self, find_frames, action_chains, sleep, monotonic
    ):
        driver = Mock()
        driver.execute_script.side_effect = [
            {"available": True}, {"available": True}, True, {"token": "fallback-token"},
        ]

        def advance(_):
            monotonic.return_value += 5

        sleep.side_effect = advance

        self.assertEqual(handler._wait_for_turnstile_token(driver, "key"), "fallback-token")
        render_call = driver.execute_script.call_args_list[2]
        self.assertIn("'error-callback'", render_call.args[0])
        self.assertEqual(render_call.args[1], "key")
        action_chains.return_value.move_by_offset.assert_called_once_with(1, 1)

    @patch.object(handler.db, "put")
    @patch.object(handler.stdlib_requests, "post")
    @patch.object(handler, "_wait_for_turnstile_token", return_value=None)
    @patch.object(handler.utils, "get_webdriver")
    def test_page_verification_keeps_api_cookies_without_replaying_token(
        self, get_webdriver, get_token, post, db_put
    ):
        driver = get_webdriver.return_value
        driver.execute_cdp_cmd.return_value = {"cookies": [
            {"name": "pass", "value": "verified", "path": "/api", "httpOnly": True, "expires": 1234},
        ]}
        driver.execute_script.side_effect = [
            "browser-agent", {"status": 200, "body": {"verified": True}},
        ]
        recipe = {
            "endpoint": "api/check", "site_key": "key",
            "token_field": "token", "success_field": "verified",
        }

        session = handler._verify_and_cache("https://protected.example/", recipe)

        self.assertEqual(session["cookies"][0]["name"], "pass")
        self.assertEqual(session["cookies"][0]["expiry"], 1234)
        driver.execute_cdp_cmd.assert_any_call("Network.getCookies", {
            "urls": ["https://protected.example/", "https://protected.example/api/check"],
        })
        post.assert_not_called()
        db_put.assert_called_once()

    @patch.object(handler.time, "sleep")
    @patch.object(handler.db, "get", return_value={"cookies": [], "headers": {}, "cached_at": 1})
    @patch.object(handler, "_verify_and_cache", return_value=None)
    @patch.object(handler, "_do_post", return_value=({"code": "VERIFY_REQUIRED"}, 403, None))
    def test_failed_verification_is_not_reported_as_ok(self, do_post, verify, db_get, sleep):
        response = handler.cmd_request_post2(V1RequestBase({
            "base_url": "https://protected.example/", "post_endpoint": "api/file",
            "post_json_body": {},
            "verification": {"trigger": {"field": "code", "equals": "VERIFY_REQUIRED"}},
        }))

        self.assertEqual(response.status, "error")
        self.assertEqual(response.target_url_response["status_code"], 403)
        self.assertEqual(response.target_url_response["body"], {"code": "VERIFY_REQUIRED"})
        self.assertIn("verification failed", response.message)
        self.assertEqual(do_post.call_count, 3)
        self.assertEqual(verify.call_count, 3)
        self.assertEqual(response.attempts, 3)

    def test_native_console_rejection_is_reported_without_waiting_for_dom_error(self):
        driver = Mock()
        driver.execute_script.return_value = {"native": True}
        driver.get_log.return_value = [{"message": '[Cloudflare Turnstile] Error: 600010.'}]

        with self.assertRaises(handler._Post2AttemptError) as caught:
            handler._wait_for_turnstile_token(driver, "key")

        self.assertTrue(caught.exception.retryable)
        self.assertIn("600010", str(caught.exception))
        driver.execute_script.assert_called_once()

    def test_native_invalid_site_key_does_not_request_another_route(self):
        driver = Mock()
        driver.execute_script.return_value = {"native": True}
        driver.get_log.return_value = [{"message": '[Cloudflare Turnstile] Error: 110100.'}]

        with self.assertRaises(handler._Post2AttemptError) as caught:
            handler._wait_for_turnstile_token(driver, "key")

        self.assertFalse(caught.exception.retryable)

    def test_unavailable_browser_logs_do_not_break_native_verification(self):
        driver = Mock()
        driver.get_log.side_effect = NotImplementedError
        self.assertIsNone(handler._native_turnstile_error(driver))

    @patch.object(handler.db, "get")
    @patch.object(handler, "_verify_and_cache")
    @patch.object(handler, "_do_post")
    def test_reuses_verification_refreshed_by_concurrent_request(
        self, do_post, verify_and_cache, db_get
    ):
        initial_session = {
            "cookies": [],
            "headers": {"User-Agent": "test"},
            "cached_at": 1,
        }
        refreshed_session = {
            "cookies": [{"name": "pass", "value": "refreshed"}],
            "headers": {"User-Agent": "test"},
            "cached_at": 2,
        }
        db_get.side_effect = [initial_session, refreshed_session]
        do_post.side_effect = [
            ({"gate": "VERIFY"}, 403, None),
            ({"result": "ok"}, 200, None),
        ]

        response = handler.cmd_request_post2(V1RequestBase({
            "cmd": "request.post2",
            "base_url": "https://protected.example/",
            "post_endpoint": "api/resource",
            "post_json_body": {"resource": "example"},
            "verification": {
                "trigger": {
                    "status_code": 403,
                    "field": "gate",
                    "equals": "VERIFY",
                },
                "endpoint": "api/session/verify",
                "site_key": "test-site-key",
                "token_field": "token",
            },
        }))

        self.assertEqual(response.target_url_response["status_code"], 200)
        verify_and_cache.assert_not_called()
        self.assertIs(do_post.call_args_list[1].args[2], refreshed_session)

    def test_sessions_are_isolated_by_proxy_without_storing_credentials_in_key(self):
        base = "https://protected.example/"
        proxy = {"url": "http://proxy.example:8080", "username": "user", "password": "secret"}
        key = handler._session_cache_key(base, proxy)

        self.assertEqual(handler._session_cache_key(base, None), base)
        self.assertNotEqual(key, base)
        self.assertNotIn("secret", key)
        self.assertNotEqual(key, handler._session_cache_key(base, {"url": "http://other.example:8080"}))

    def test_proxy_adapters_preserve_remote_dns_and_authentication(self):
        proxy = {"url": "socks5h://127.0.0.1:18550"}
        self.assertEqual(handler._browser_proxy(proxy), {"url": "socks5://127.0.0.1:18550"})
        self.assertEqual(handler._request_proxies({"url": "socks5://127.0.0.1:18550"})["https"], proxy["url"])
        self.assertIsNone(handler._browser_proxy(None))
        self.assertIsNone(handler._request_proxies(None))

        proxy = {"url": "http://user:p%40ss@proxy.example:8080"}
        self.assertEqual(handler._browser_proxy(proxy), {
            "url": "http://proxy.example:8080", "username": "user", "password": "p@ss",
        })
        self.assertEqual(handler._request_proxies({
            "url": "http://proxy.example:8080", "username": "user", "password": "p@ss",
        })["https"], proxy["url"])

    @patch.object(handler.db, "get", return_value={"cookies": [], "headers": {}, "cached_at": 1})
    @patch.object(handler, "_do_post", return_value=({"files": []}, 200, None))
    def test_configured_outbound_proxy_and_request_override(self, do_post, db_get):
        from os import environ

        with patch.dict(environ, {"POST2_OUTBOUND_PROXY_URL": "socks5h://127.0.0.1:18550"}):
            for explicit in (None, {"url": "http://other.example:8080"}):
                expected = explicit or {"url": "socks5h://127.0.0.1:18550"}
                response = handler.cmd_request_post2(V1RequestBase({
                    "base_url": "https://protected.example/", "post_endpoint": "api/file",
                    "post_json_body": {}, "proxy": explicit,
                }))
                self.assertEqual(response.status, "ok")
                self.assertEqual(do_post.call_args.args[3], expected)
                db_get.assert_called_with(handler._session_cache_key("https://protected.example/", expected))

    @patch.object(handler.stdlib_requests, "post")
    def test_metadata_post_uses_configured_proxy(self, post):
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"files": []}
        proxy = {"url": "socks5://127.0.0.1:18550"}

        result = handler._do_post("https://protected.example/api/file", {}, {"cookies": [], "headers": {}}, proxy)

        self.assertEqual(result, ({"files": []}, 200, None))
        self.assertEqual(post.call_args.kwargs["proxies"]["https"], "socks5h://127.0.0.1:18550")

    @patch.object(handler.db, "put")
    @patch.object(handler.db, "get", return_value={"cached_at": 1})
    def test_initial_browser_solve_uses_same_proxy_and_isolated_cache(self, db_get, db_put):
        import sys

        solve = Mock(return_value=SimpleNamespace(status="ok", solution=SimpleNamespace(
            userAgent="browser-agent", cookies=[], headers={},
        )))
        proxy = {"url": "socks5h://127.0.0.1:18550"}
        with patch.dict(sys.modules, {"flaresolverr_service": SimpleNamespace(_cmd_request_get=solve)}):
            handler._solve_and_cache("https://protected.example/", proxy)

        self.assertEqual(solve.call_args.args[0].proxy, {"url": "socks5://127.0.0.1:18550"})
        self.assertEqual(db_put.call_args.args[0], handler._session_cache_key("https://protected.example/", proxy))


class VerificationNavigationTests(unittest.TestCase):
    @patch.object(handler, "WebDriverWait")
    def test_navigation_waits_for_document_without_full_page_load(self, wait):
        driver = Mock()
        driver.execute_cdp_cmd.return_value = {}
        driver.execute_script.return_value = True
        wait.return_value.until.side_effect = lambda predicate: predicate(driver)

        handler._navigate_for_verification(driver, "https://protected.example/")

        driver.execute_cdp_cmd.assert_called_once_with("Page.navigate", {"url": "https://protected.example/"})
        driver.get.assert_not_called()
        self.assertIn("document.readyState", driver.execute_script.call_args.args[0])

    @patch.object(handler, "WebDriverWait")
    def test_navigation_error_is_not_misreported_as_widget_timeout(self, wait):
        driver = Mock()
        driver.execute_cdp_cmd.return_value = {"errorText": "net::ERR_PROXY_CONNECTION_FAILED"}

        with self.assertRaisesRegex(RuntimeError, "Verification navigation failed"):
            handler._navigate_for_verification(driver, "https://protected.example/")
        wait.assert_not_called()


if __name__ == "__main__":
    unittest.main()
