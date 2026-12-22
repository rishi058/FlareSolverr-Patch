import os
import sys
import unittest
from unittest.mock import Mock, call, patch

from dtos import V1RequestBase
from post2 import handler


BASE_URL = "https://protected.example/"


def request(**overrides):
    data = {
        "cmd": "request.post2",
        "base_url": BASE_URL,
        "post_endpoint": "api/resource",
        "post_json_body": {"resource": "example"},
    }
    data.update(overrides)
    return V1RequestBase(data)


class RequestPost2RetryTests(unittest.TestCase):
    def test_attempt_limit_and_all_failures_report_last_attempt(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(handler, "_post_on_route", return_value=({"failed": True}, 503, None)) as post, \
                patch.object(handler.time, "sleep") as sleep:
            response = handler.cmd_request_post2(request(retry_safe=True))

        self.assertEqual(response.status, "error")
        self.assertEqual(response.attempts, 3)
        self.assertEqual(response.target_url_response, {
            "status_code": 503, "body": {"failed": True}, "error": "Target returned HTTP 503.",
        })
        self.assertEqual(post.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])

    def test_pool_fails_over_in_order_and_does_not_log_proxy_urls(self):
        pool = [
            "http://alice:one@proxy-a.example:8080",
            "http://bob:two@proxy-b.example:8080",
            "http://carol:three@proxy-c.example:8080",
        ]
        with patch.dict(os.environ, {"POST2_OUTBOUND_PROXY_URLS": '["' + '", "'.join(pool) + '"]'}, clear=True), \
                patch.object(handler, "_post_on_route", side_effect=[
                    handler._Post2AttemptError("route failed"),
                    handler._Post2AttemptError("route failed"),
                    ({"ok": True}, 200, None),
                ]) as post, \
                patch.object(handler.time, "sleep"), \
                self.assertLogs(level="WARNING") as logs:
            response = handler.cmd_request_post2(request())

        self.assertEqual(response.status, "ok")
        self.assertEqual(response.attempts, 3)
        self.assertEqual([call.args[4]["url"] for call in post.call_args_list], pool)
        output = "\n".join(logs.output) + response.message
        for secret in (*pool, "alice", "bob", "carol", "one", "two", "three"):
            self.assertNotIn(secret, output)

    def test_single_explicit_proxy_is_used_for_both_retries(self):
        proxy = {"url": "socks5h://one.proxy.example:1080"}
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(handler, "_post_on_route", side_effect=[
                    handler._Post2AttemptError("retry one"),
                    handler._Post2AttemptError("retry two"),
                    ({"done": True}, 200, None),
                ]) as post, \
                patch.object(handler.time, "sleep") as sleep:
            response = handler.cmd_request_post2(request(proxy=proxy))

        self.assertEqual(response.attempts, 3)
        self.assertEqual([call.args[4] for call in post.call_args_list], [proxy, proxy, proxy])
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])

    def test_explicit_proxy_overrides_malformed_pool_configuration(self):
        proxy = {"url": "https://chosen.proxy.example:8443"}
        with patch.dict(os.environ, {"POST2_OUTBOUND_PROXY_URLS": "not json"}, clear=True), \
                patch.object(handler, "_post_on_route", return_value=({"ok": True}, 200, None)) as post:
            response = handler.cmd_request_post2(request(proxy=proxy))

        self.assertEqual(response.status, "ok")
        post.assert_called_once()
        self.assertEqual(post.call_args.args[4], proxy)

    def test_bad_proxy_pools_fail_closed_before_any_route_call(self):
        invalid_values = ("not-json", "[]", "{}", '["ftp://proxy.example:21"]')
        for value in invalid_values:
            with self.subTest(value=value), patch.dict(
                os.environ, {"POST2_OUTBOUND_PROXY_URLS": value}, clear=True
            ), patch.object(handler, "_post_on_route") as post:
                response = handler.cmd_request_post2(request())

            self.assertEqual(response.status, "error")
            post.assert_not_called()

    def test_warm_pool_route_is_preferred(self):
        routes = ["http://cold.example:8080", "http://warm.example:8080"]
        warm_key = handler._session_cache_key(BASE_URL, {"url": routes[1]})
        with patch.dict(os.environ, {"POST2_OUTBOUND_PROXY_URLS": '["' + '", "'.join(routes) + '"]'}, clear=True), \
                patch.object(handler.db, "get", side_effect=lambda key: {"cookies": []} if key == warm_key else None), \
                patch.object(handler, "_post_on_route", return_value=({"ok": True}, 200, None)) as post:
            response = handler.cmd_request_post2(request())

        self.assertEqual(response.status, "ok")
        self.assertEqual(post.call_args.args[4], {"url": routes[1]})

    def test_successful_responses_stop_immediately_including_empty_bodies(self):
        for status, body in ((200, []), (200, {}), (200, ""), (200, None), (204, None)):
            with self.subTest(status=status, body=body), patch.dict(os.environ, {}, clear=True), \
                    patch.object(handler, "_post_on_route", return_value=(body, status, None)) as post, \
                    patch.object(handler.time, "sleep") as sleep:
                response = handler.cmd_request_post2(request(retry_safe=True))

            self.assertEqual(response.status, "ok")
            self.assertEqual(response.attempts, 1)
            post.assert_called_once()
            sleep.assert_not_called()

    def test_definitive_target_errors_never_retry(self):
        cases = ((429, {"error": "provider rejected request"}), (404, {"error": "missing"}))
        for status, body in cases:
            with self.subTest(status=status), patch.dict(os.environ, {}, clear=True), \
                    patch.object(handler, "_post_on_route", return_value=(body, status, None)) as post, \
                    patch.object(handler.time, "sleep") as sleep:
                response = handler.cmd_request_post2(request(retry_safe=True))

            self.assertEqual(response.status, "error")
            self.assertEqual(response.attempts, 1)
            post.assert_called_once()
            sleep.assert_not_called()

    def test_ambiguous_transport_and_server_errors_require_retry_safe(self):
        for status, error in ((0, "connection reset"), (503, None)):
            with self.subTest(default_status=status), patch.dict(os.environ, {}, clear=True), \
                    patch.object(handler, "_post_on_route", return_value=(None, status, error)) as post:
                response = handler.cmd_request_post2(request())
            self.assertEqual(response.attempts, 1)
            post.assert_called_once()

        for status, error in ((0, "connection reset"), (500, None), (502, None), (503, None), (504, None)):
            with self.subTest(safe_status=status), patch.dict(os.environ, {}, clear=True), \
                    patch.object(handler, "_post_on_route", side_effect=[
                        (None, status, error), ({"ok": True}, 200, None),
                    ]) as post, patch.object(handler.time, "sleep") as sleep:
                response = handler.cmd_request_post2(request(retry_safe=True))
            self.assertEqual(response.status, "ok")
            self.assertEqual(response.attempts, 2)
            self.assertEqual(post.call_count, 2)
            sleep.assert_called_once_with(1)

    def test_proxy_auth_tls_and_fatal_attempt_fail_without_retry(self):
        for error in ("407 Proxy Authentication Required", "certificate_verify_failed"):
            with self.subTest(error=error), patch.dict(os.environ, {}, clear=True), \
                    patch.object(handler, "_post_on_route", return_value=(None, 0, error)) as post, \
                    patch.object(handler.time, "sleep") as sleep:
                response = handler.cmd_request_post2(request(retry_safe=True))
            self.assertEqual(response.attempts, 1)
            post.assert_called_once()
            sleep.assert_not_called()

        with patch.dict(os.environ, {}, clear=True), \
                patch.object(handler, "_post_on_route", side_effect=handler._Post2AttemptError("fatal", retryable=False)) as post:
            response = handler.cmd_request_post2(request())
        self.assertEqual(response.attempts, 1)
        post.assert_called_once()


class RouteSessionIsolationTests(unittest.TestCase):
    def test_each_route_uses_its_own_cached_session(self):
        route_a = {"url": "http://a.proxy.example:8080"}
        route_b = {"url": "http://b.proxy.example:8080"}
        session_a = {"cookies": [{"name": "route", "value": "a"}], "headers": {}}
        session_b = {"cookies": [{"name": "route", "value": "b"}], "headers": {}}
        sessions = {
            handler._session_cache_key(BASE_URL, route_a): session_a,
            handler._session_cache_key(BASE_URL, route_b): session_b,
        }
        with patch.object(handler.db, "get", side_effect=lambda key: sessions[key]), \
                patch.object(handler, "_do_post", return_value=({"ok": True}, 200, None)) as post:
            handler._post_on_route(BASE_URL, BASE_URL + "api/resource", {}, None, route_a)
            handler._post_on_route(BASE_URL, BASE_URL + "api/resource", {}, None, route_b)

        self.assertIs(post.call_args_list[0].args[2], session_a)
        self.assertEqual(post.call_args_list[0].args[3], route_a)
        self.assertIs(post.call_args_list[1].args[2], session_b)
        self.assertEqual(post.call_args_list[1].args[3], route_b)

    def test_stale_403_reuses_newer_revision_even_when_timestamps_match(self):
        stale = {"cookies": [], "headers": {}, "cached_at": 100, "revision": "old"}
        refreshed = {"cookies": [{"name": "pass", "value": "new"}], "headers": {}, "cached_at": 100, "revision": "new"}
        with patch.object(handler.db, "get", side_effect=[stale, refreshed]), \
                patch.object(handler.db, "remove_if_current") as remove, \
                patch.object(handler, "_solve_and_cache") as solve, \
                patch.object(handler, "_do_post", side_effect=[
                    ({"denied": True}, 403, None), ({"ok": True}, 200, None),
                ]) as post:
            body, status, error = handler._post_on_route(
                BASE_URL, BASE_URL + "api/resource", {}, None, None,
                retry_safe=True,
            )

        self.assertEqual((body, status, error), ({"ok": True}, 200, None))
        self.assertIs(post.call_args_list[1].args[2], refreshed)
        remove.assert_not_called()
        solve.assert_not_called()

    def test_nonmatching_403_does_not_replay_a_mutating_post(self):
        session = {"cookies": [], "headers": {}, "revision": "current"}
        with patch.object(handler.db, "get", return_value=session), \
                patch.object(handler, "_solve_and_cache") as solve, \
                patch.object(handler, "_verify_and_cache") as verify, \
                patch.object(handler, "_do_post", return_value=({"error": "forbidden"}, 403, None)) as post:
            result = handler._post_on_route(BASE_URL, BASE_URL + "api/resource", {}, None, None)
        self.assertEqual(result, ({"error": "forbidden"}, 403, None))
        post.assert_called_once()
        solve.assert_not_called()
        verify.assert_not_called()

    def test_permanent_browser_bootstrap_errors_preserve_no_retry_classification(self):
        for message in ("407 Proxy Authentication Required", "net::ERR_INVALID_AUTH_CREDENTIALS", "certificate_verify_failed"):
            service = Mock()
            service._cmd_request_get.side_effect = RuntimeError(message)
            with self.subTest(message=message), patch.dict(os.environ, {}, clear=True), \
                    patch.dict(sys.modules, {"flaresolverr_service": service}), \
                    patch.object(handler.db, "get", return_value=None), \
                    patch.object(handler.time, "sleep") as sleep:
                response = handler.cmd_request_post2(request())
            self.assertEqual(response.status, "error")
            self.assertEqual(response.attempts, 1)
            service._cmd_request_get.assert_called_once()
            sleep.assert_not_called()


class TurnstileRetryClassificationTests(unittest.TestCase):
    def test_native_browser_log_error_and_fatal_sitekey_codes(self):
        driver = Mock()
        driver.get_log.return_value = [{
            "message": "[Cloudflare Turnstile] Error:600010",
        }]

        self.assertEqual(handler._native_turnstile_error(driver), "600010")
        self.assertTrue(handler._turnstile_error("600010").retryable)
        for code in ("110100", "110110", "110200", "200100", "400020", "400021", "400070"):
            with self.subTest(code=code):
                self.assertFalse(handler._turnstile_error(code).retryable)


if __name__ == "__main__":
    unittest.main()
