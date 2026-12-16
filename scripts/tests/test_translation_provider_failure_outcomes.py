"""외부 HTTP·DB 호출 없이 공급자 실패 타입과 재시도 분류를 검증한다."""

import contextlib
import io
import json
import types
import unittest

from test_gemini_fallback_contracts import load_functions


class Timeout(Exception):
    pass


class ConnectionError(Exception):
    pass


def provider_scope():
    """실제 공급자·fallback 함수를 월 설정·DB 없는 가짜 네트워크에 연결한다."""
    names = ["TranslationQuotaError", "TranslationProviderError", "retry_failure_policy",
             "reset_gemini_quota_circuit_breaker", "_normalize_literal_newlines_for_source",
             "_parse_indexed_translations", "_call_gemini", "_call_openai", "_call_openai_fallback", "_call_azure",
             "openai_automation_fallback_available", "translation_providers",
             "_translate_via_llm_with_fallback"]
    functions = load_functions(names, {
        "json": json,
        "requests": types.SimpleNamespace(Timeout=Timeout, ConnectionError=ConnectionError),
        "GEMINI_API_KEY": "fixture-only", "GEMINI_MODEL": "fixture-model",
        "OPENAI_API_KEY": "fixture-only", "OPENAI_AUTOMATION_FALLBACK_ENABLED": True,
        "TRANSLATION_PROVIDER": "gemini",
        "AZURE_TRANSLATOR_KEY": "fixture-only", "AZURE_TRANSLATOR_REGION": "fixture-region",
        "AZURE_TRANSLATOR_ENDPOINT": "https://invalid.local",
        "_chunk_translation_items": lambda lines: [lines],
        "_build_llm_prompt": lambda *_args: "fixture-prompt",
        "last_llm_provider": None,
        "_GEMINI_QUOTA_EXHAUSTED_IN_RUN": False,
        "_GEMINI_QUOTA_CIRCUIT_LOGGED": False,
        "time": types.SimpleNamespace(sleep=lambda *_args: None),
    })
    # 클래스에는 __globals__가 없으므로 같은 모듈 scope를 실제 함수에서 얻는다.
    return functions[-1].__globals__


class ProviderFailureOutcomeTests(unittest.TestCase):
    def test_gemini_http_status_is_preserved_when_fallback_is_unavailable(self):
        for status in (400, 401, 500, 502, 503, 504):
            with self.subTest(status=status):
                scope = provider_scope()
                scope["requests"].post = lambda *_args, **_kwargs: types.SimpleNamespace(
                    status_code=status, text="response=DO_NOT_LOG body_secret=NO_LOG",
                )
                output = io.StringIO()
                with contextlib.redirect_stdout(output), self.assertRaises(scope["TranslationProviderError"]) as caught:
                    scope["_translate_via_llm_with_fallback"](
                        ["Infinite Health"], "Japanese", "無限体力", [("Gemini", scope["_call_gemini"])],
                    )
                self.assertEqual(caught.exception.status_code, status)
                expected = ("deferred", "TRANSLATION_API_TEMPORARY", 1800) if status >= 500 else ("blocked", "TRANSLATION_PERMANENT", 0)
                self.assertEqual(scope["retry_failure_policy"](caught.exception), expected)
                self.assertIn(f"status={status}", output.getvalue())
                self.assertNotIn("fixture-only", output.getvalue())
                self.assertNotIn("generativelanguage.googleapis.com", output.getvalue())
                self.assertNotIn("DO_NOT_LOG", output.getvalue())
                self.assertNotIn("NO_LOG", output.getvalue())

    def test_gemini_http_quota_403_and_429_raise_quota_error_and_use_45s_timeout(self):
        for status in (403, 429):
            with self.subTest(status=status):
                scope = provider_scope()
                seen_timeouts = []

                def post(*_args, **kwargs):
                    seen_timeouts.append(kwargs.get("timeout"))
                    return types.SimpleNamespace(
                        status_code=status, text="response=DO_NOT_LOG body_secret=NO_LOG",
                    )

                scope["requests"].post = post
                output = io.StringIO()
                with contextlib.redirect_stdout(output), self.assertRaises(scope["TranslationQuotaError"]) as caught:
                    scope["_translate_via_llm_with_fallback"](
                        ["Infinite Health"], "Japanese", "無限体力", [("Gemini", scope["_call_gemini"])],
                    )
                self.assertEqual(seen_timeouts, [45])
                self.assertEqual(caught.exception.reason_code, "PROVIDER_HTTP_QUOTA")
                self.assertEqual(caught.exception.status_code, status)
                self.assertEqual(scope["retry_failure_policy"](caught.exception), ("deferred", "TRANSLATION_QUOTA", 86400))
                self.assertIn("quota_reason=PROVIDER_HTTP_QUOTA", output.getvalue())
                self.assertIn(f"status={status}", output.getvalue())
                self.assertNotIn("fixture-only", output.getvalue())
                self.assertNotIn("DO_NOT_LOG", output.getvalue())
                self.assertNotIn("NO_LOG", output.getvalue())

    def test_openai_call_uses_45s_timeout(self):
        scope = provider_scope()
        seen_timeouts = []

        def post(*_args, **kwargs):
            seen_timeouts.append(kwargs.get("timeout"))
            return types.SimpleNamespace(
                status_code=200,
                json=lambda: {"choices": [{"message": {"content": '{"line_0":"무한 체력"}'}}]},
            )

        scope["requests"].post = post
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(scope["_call_openai"](["Infinite Health"], "prompt", 0.7), ["무한 체력"])
        self.assertEqual(seen_timeouts, [45])

    def test_gemini_quota_without_fallback_remains_quota(self):
        scope = provider_scope()
        quota = scope["TranslationQuotaError"](
            "민감한 공급자 정보", reason_code="PROVIDER_HTTP_QUOTA", status_code=429,
        )
        def gemini(*_args):
            raise quota
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(scope["TranslationQuotaError"]) as caught:
            scope["_translate_via_llm_with_fallback"](
                ["HP"], "Korean", "체력", [("Gemini", gemini)],
            )
        self.assertIs(caught.exception, quota)
        self.assertEqual(scope["retry_failure_policy"](caught.exception), ("deferred", "TRANSLATION_QUOTA", 86400))
        self.assertNotIn("민감한 공급자 정보", output.getvalue())

    def test_openai_http_quota_preserves_only_fixed_reason_and_numeric_status(self):
        for status in (403, 429):
            with self.subTest(status=status):
                scope = provider_scope()
                scope["requests"].post = lambda *_args, **_kwargs: types.SimpleNamespace(
                    status_code=status, text="response=DO_NOT_LOG body_secret=NO_LOG",
                )
                output = io.StringIO()
                with contextlib.redirect_stdout(output), self.assertRaises(scope["TranslationQuotaError"]) as caught:
                    scope["_translate_via_llm_with_fallback"](
                        ["HP"], "Korean", "체력", [("OpenAI Paid", scope["_call_openai"])],
                    )
                self.assertIsInstance(caught.exception, RuntimeError)
                self.assertEqual(caught.exception.reason_code, "PROVIDER_HTTP_QUOTA")
                self.assertEqual(caught.exception.status_code, status)
                self.assertEqual(str(caught.exception), "TRANSLATION_QUOTA")
                self.assertIn("quota_reason=PROVIDER_HTTP_QUOTA", output.getvalue())
                self.assertIn(f"status={status}", output.getvalue())
                self.assertNotIn("fixture-only", output.getvalue())
                self.assertNotIn("DO_NOT_LOG", output.getvalue())
                self.assertNotIn("NO_LOG", output.getvalue())

    def test_azure_http_quota_preserves_status_without_logging_response(self):
        for status in (403, 429):
            with self.subTest(status=status):
                scope = provider_scope()
                scope["requests"].post = lambda *_args, **_kwargs: types.SimpleNamespace(
                    status_code=status, text="response=AZURE_DO_NOT_LOG",
                )
                output = io.StringIO()
                with contextlib.redirect_stdout(output), self.assertRaises(scope["TranslationQuotaError"]) as caught:
                    scope["_translate_via_llm_with_fallback"](
                        ["HP"], "German", "Gesundheit", [("Azure", scope["_call_azure"])],
                    )
                self.assertEqual(caught.exception.reason_code, "PROVIDER_HTTP_QUOTA")
                self.assertEqual(caught.exception.status_code, status)
                self.assertEqual(str(caught.exception), "TRANSLATION_QUOTA")
                self.assertIn(f"status={status}", output.getvalue())
                self.assertNotIn("AZURE_DO_NOT_LOG", output.getvalue())

    def test_real_fallback_ignores_exhausted_monthly_history_and_old_run_caps(self):
        scope = provider_scope()
        calls = []

        class ExhaustedHistory:
            def rpc(self, *_args, **_kwargs):
                raise AssertionError("이전 월 사용량 저장소에 접근해서는 안 됩니다")

        # 이전 환경 설정이나 소진된 사용량 이력이 남아도 새 공급자 경로와 무관하다.
        scope.update({
            "GEMINI_MONTHLY_MAX_CHARS": 0,
            "OPENAI_FALLBACK_MONTHLY_MAX_CHARS": 0,
            "OPENAI_FALLBACK_MAX_REQUESTS": 8,
            "OPENAI_FALLBACK_MAX_CHARS": 12000,
            "openai_fallback_requests": 8,
            "openai_fallback_chars": 12000,
            "translation_usage_db": ExhaustedHistory(),
        })

        def post(url, **_kwargs):
            if "generativelanguage.googleapis.com" in url:
                status = (402, 403, 429)[calls.count("gemini") % 3]
                calls.append("gemini")
                return types.SimpleNamespace(status_code=status)
            self.assertEqual(url, "https://api.openai.com/v1/chat/completions")
            calls.append("openai")
            return types.SimpleNamespace(status_code=200, json=lambda: {
                "choices": [{"message": {"content": '{"line_0":"번역"}'}}],
            })

        scope["requests"].post = post
        with contextlib.redirect_stdout(io.StringIO()):
            for _ in range(9):
                # 402/403/429 세 상태 모두 보조 경로로 넘어가며 옛 요청·문자 수 상한을 넘는지 검증한다.
                scope["reset_gemini_quota_circuit_breaker"]()
                self.assertEqual(scope["_translate_via_llm_with_fallback"](
                    ["a" * 1500], "Korean", "번역", scope["translation_providers"](),
                ), ["번역"])
        self.assertEqual(calls, ["gemini", "openai"] * 9)
        self.assertEqual(scope["last_llm_provider"], "OpenAI Paid Fallback")

    def test_gemini_quota_circuit_breaker_skips_gemini_on_subsequent_chunks(self):
        scope = provider_scope()
        calls = []

        def post(url, **_kwargs):
            if "generativelanguage.googleapis.com" in url:
                calls.append("gemini")
                return types.SimpleNamespace(status_code=429)
            calls.append("openai")
            return types.SimpleNamespace(status_code=200, json=lambda: {
                "choices": [{"message": {"content": '{"line_0":"무한 체력"}'}}],
            })

        scope["requests"].post = post
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            first = scope["_translate_via_llm_with_fallback"](
                ["Infinite Health"], "Korean", "무한 체력", scope["translation_providers"](),
            )
            second = scope["_translate_via_llm_with_fallback"](
                ["Infinite Stamina"], "Korean", "무한 체력", scope["translation_providers"](),
            )
            third = scope["_translate_via_llm_with_fallback"](
                ["Infinite Ammo"], "Korean", "무한 체력", scope["translation_providers"](),
            )
        self.assertEqual(first, ["무한 체력"])
        self.assertEqual(second, ["무한 체력"])
        self.assertEqual(third, ["무한 체력"])
        self.assertEqual(calls, ["gemini", "openai", "openai", "openai"])
        self.assertEqual(output.getvalue().count("[GEMINI_QUOTA_CIRCUIT_OPEN]"), 1)

        # 회로차단기 초기화 후에는 Gemini를 다시 우선 시도한다.
        scope["reset_gemini_quota_circuit_breaker"]()
        with contextlib.redirect_stdout(io.StringIO()):
            scope["_translate_via_llm_with_fallback"](
                ["Infinite Mana"], "Korean", "무한 체력", scope["translation_providers"](),
            )
        self.assertEqual(calls, ["gemini", "openai", "openai", "openai", "gemini", "openai"])

    def test_timeout_and_connection_error_remain_transient_without_payload_logging(self):
        for error_type in (Timeout, ConnectionError):
            with self.subTest(error_type=error_type.__name__):
                scope = provider_scope()
                error = error_type("https://invalid.local/?key=DO_NOT_LOG")
                scope["requests"].post = lambda *_args, **_kwargs: (_ for _ in ()).throw(error)
                output = io.StringIO()
                with contextlib.redirect_stdout(output), self.assertRaises(error_type) as caught:
                    scope["_translate_via_llm_with_fallback"](
                        ["HP"], "German", "Gesundheit", [("Gemini", scope["_call_gemini"])],
                    )
                self.assertIs(caught.exception, error)
                self.assertEqual(scope["retry_failure_policy"](caught.exception), ("deferred", "TRANSLATION_API_TEMPORARY", 1800))
                self.assertNotIn("DO_NOT_LOG", output.getvalue())

    def test_failed_gemini_still_falls_back_once_and_keeps_terminal_error(self):
        scope = provider_scope()
        calls = []
        def gemini(*_args):
            calls.append("gemini")
            raise scope["TranslationProviderError"](503)
        def openai(*_args):
            calls.append("openai")
            raise Timeout("DO_NOT_LOG")
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(Timeout):
            scope["_translate_via_llm_with_fallback"](
                ["HP"], "Spanish", "Salud", [("Gemini", gemini), ("OpenAI Paid Fallback", openai)],
            )
        self.assertEqual(calls, ["gemini", "openai"])

    def test_openai_and_azure_http_failures_use_same_typed_policy(self):
        for caller_name in ("_call_openai", "_call_azure"):
            for status in (400, 503):
                with self.subTest(caller=caller_name, status=status):
                    scope = provider_scope()
                    scope["requests"].post = lambda *_args, **_kwargs: types.SimpleNamespace(status_code=status)
                    with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(scope["TranslationProviderError"]) as caught:
                        scope[caller_name](["HP"], "German", 0.7)
                    self.assertEqual(caught.exception.status_code, status)
                    self.assertEqual(scope["retry_failure_policy"](caught.exception)[0], "deferred" if status >= 500 else "blocked")

    def test_unknown_provider_response_is_sanitized_and_not_scanned_for_http_tokens(self):
        scope = provider_scope()
        def failing(*_args):
            raise RuntimeError("HTTP 503 key=DO_NOT_LOG")
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(RuntimeError) as caught:
            scope["_translate_via_llm_with_fallback"](["HP"], "Korean", "체력", [("Gemini", failing)])
        self.assertEqual(str(caught.exception), "TRANSLATION_PERMANENT")
        self.assertEqual(scope["retry_failure_policy"](caught.exception), ("blocked", "TRANSLATION_PERMANENT", 0))
        self.assertNotIn("DO_NOT_LOG", output.getvalue())

    def test_untrusted_exception_metadata_is_not_written_to_logs(self):
        scope = provider_scope()

        class MaliciousError(RuntimeError):
            status_code = "503 status_secret=DO_NOT_LOG"
            reason_code = "UNKNOWN reason_secret=DO_NOT_LOG"

        def failing(*_args):
            raise MaliciousError("exception_secret=DO_NOT_LOG")

        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(RuntimeError):
            scope["_translate_via_llm_with_fallback"](
                ["HP"], "Korean", "체력", [("Gemini", failing)],
            )
        self.assertIn("status=0", output.getvalue())
        self.assertNotIn("quota_reason=", output.getvalue())
        self.assertNotIn("DO_NOT_LOG", output.getvalue())

    def test_http_error_rejects_non_numeric_status_metadata(self):
        scope = provider_scope()
        for value in ("503 key=DO_NOT_LOG", None, True, 0, 600):
            error = scope["TranslationProviderError"](value)
            self.assertIsNone(error.status_code)
            self.assertEqual(str(error), "TRANSLATION_API_HTTP")


if __name__ == "__main__":
    unittest.main()
