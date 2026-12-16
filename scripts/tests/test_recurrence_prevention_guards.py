"""재발 방지 4대 가드(옵션 수 보정·리터럴 \\n 정규화·.x 버전 파싱·유료 승인·CI 계약)의 단위 테스트."""

import argparse
import io
import pathlib
import sys
import types
import unittest
from unittest import mock


SCRIPTS = pathlib.Path(__file__).resolve().parents[1]
ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from fling_utils import parse_trainer_version
from test_translation_pipeline_contracts import load_functions
from translation_validation import (
    is_option_candidate,
    is_untranslated_option_label,
    is_valid_option_label,
    option_text_is_publishable,
    parse_option_line,
    parse_options,
)


def _make_option_block(count: int) -> str:
    """고유 단축키를 가진 유효한 옵션 블록을 count개 생성한다."""
    keys = (
        [f"Num {n}" for n in range(10)]
        + [f"Ctrl+Num {n}" for n in range(10)]
        + [f"Alt+Num {n}" for n in range(10)]
        + [f"F{n}" for n in range(1, 25)]
        + [f"Ctrl+F{n}" for n in range(1, 25)]
    )
    return "\n".join(f"{keys[idx]} - Infinite Stat {idx + 1}" for idx in range(count))


class OptionCountToleranceTests(unittest.TestCase):
    def setUp(self):
        self.reconcile, self.checker = load_functions(
            "scraper.py",
            ["reconcile_option_count", "source_block_completeness"],
            {
                "parse_options": parse_options,
                "is_option_candidate": is_option_candidate,
                "parse_option_line": parse_option_line,
                "option_text_is_publishable": option_text_is_publishable,
            },
        )

    def test_accepts_plus_54_when_exe_has_55_or_56_valid_options(self):
        for actual in (55, 56):
            with self.subTest(actual=actual):
                diagnostic = {}
                complete, parsed_count = self.checker(_make_option_block(actual), 54, diagnostic)
                self.assertTrue(complete)
                self.assertEqual(parsed_count, actual)
                self.assertEqual(diagnostic, {})

    def test_accepts_existing_db_option_count_match(self):
        diagnostic = {}
        complete, parsed_count = self.checker(_make_option_block(57), 54, diagnostic, 57)
        self.assertTrue(complete)
        self.assertEqual(parsed_count, 57)
        self.assertEqual(diagnostic, {})

    def test_rejects_truncated_fewer_options_or_excessive_drift_as_count_mismatch(self):
        for expected, actual in ((50, 2), (54, 53), (54, 60)):
            with self.subTest(expected=expected, actual=actual):
                diagnostic = {}
                complete, parsed_count = self.checker(_make_option_block(actual), expected, diagnostic)
                self.assertFalse(complete)
                self.assertEqual(parsed_count, actual)
                self.assertEqual(
                    diagnostic,
                    {"reason": "COUNT_MISMATCH", "expected": expected, "actual": actual},
                )


class LiteralNewlineNormalizationTests(unittest.TestCase):
    def setUp(self):
        self.normalizer, self.translate, self.build_prompt = load_functions(
            "scraper.py",
            [
                "_normalize_literal_newlines_for_source",
                "_translate_via_llm_with_fallback",
                "_build_llm_prompt",
            ],
            {
                "_chunk_translation_items": lambda lines: [lines],
                "is_untranslated_option_label": is_untranslated_option_label,
                "is_valid_option_label": is_valid_option_label,
                "retry_failure_policy": lambda _exc: ("blocked", "INVALID_TRANSLATION", 0),
                "TranslationQuotaError": type("TranslationQuotaError", (RuntimeError,), {}),
                "TranslationProviderError": type("TranslationProviderError", (RuntimeError,), {}),
                "requests": types.SimpleNamespace(Timeout=TimeoutError, ConnectionError=ConnectionError),
                "json": __import__("json"),
                "last_llm_provider": None,
                "_GEMINI_QUOTA_EXHAUSTED_IN_RUN": False,
                "_GEMINI_QUOTA_CIRCUIT_LOGGED": False,
            },
        )

    def test_raw_newlines_in_llm_output_are_restored_to_literal_backslash_n_when_source_uses_it(self):
        source = "Infinite Items **Takes effect when decreasing.\\n\\nOnly works for quantities > 1."
        llm_output = "무한 아이템 **수량 감소 시 적용됩니다.\n\n수량이 2개 이상일 때만 작동합니다."
        translated = self.translate(
            [source],
            "Korean",
            "무한 체력",
            [("Gemini", lambda *_: [llm_output])],
        )
        self.assertEqual(
            translated,
            ["무한 아이템 **수량 감소 시 적용됩니다.\\n\\n수량이 2개 이상일 때만 작동합니다."],
        )
        self.assertTrue(is_valid_option_label(translated[0]))

    def test_raw_newlines_still_rejected_when_source_has_no_literal_newline_escape(self):
        translated = self.translate(
            ["Health"],
            "Korean",
            "무한 체력",
            [
                ("Gemini", lambda *_: ["체력\nNum 2 - 금액"]),
                ("OpenAI Paid Fallback", lambda *_: ["무한 체력"]),
            ],
        )
        self.assertEqual(translated, ["무한 체력"])

    def test_prompt_instructs_preserving_literal_backslash_n(self):
        prompt = self.build_prompt(["Health **Line1\\n\\nLine2"], "Korean", "무한 체력")
        self.assertIn(r'literal "\n"', prompt)


class WildcardVersionParsingTests(unittest.TestCase):
    def test_parse_trainer_version_handles_trailing_x_wildcards(self):
        cases = (
            ("Elden Ring v1.0-v2.x Plus 37 Trainer", ("v1.0-v2.x Plus 37", 37)),
            ("Sample Game v3.x Plus 12 Trainer", ("v3.x Plus 12", 12)),
            ("Sample Game v1.0-v1.0.x Plus 5 Trainer", ("v1.0-v1.0.x Plus 5", 5)),
            ("Sample Game v1.0-v20260824 Plus 54 Trainer", ("v1.0-v20260824 Plus 54", 54)),
            ("Sample Game v1.0.xtra Plus 8 Trainer", ("v1.0 Plus 8", 8)),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(parse_trainer_version(text), expected)


class IntegrityPaidConfirmAndWorkflowContractTests(unittest.TestCase):
    def test_recover_translation_integrity_requires_confirm_paid_for_openai_paid(self):
        db = mock.Mock()
        db.rpc.return_value.execute.return_value = types.SimpleNamespace(data=[])
        main, = load_functions(
            "recover_translation_integrity.py",
            ["main"],
            {
                "argparse": argparse,
                "os": types.SimpleNamespace(getenv=lambda _name: "fixture-only"),
                "create_client": lambda *_args: db,
                "scraper": types.SimpleNamespace(),
                "process_claim": mock.Mock(),
                "claim_failure_marker": lambda _e: "[CLAIM_FAILED]",
            },
        )
        stderr = io.StringIO()
        with mock.patch.object(
            sys, "argv", ["recover_translation_integrity.py", "--apply", "--provider", "openai_paid", "--limit", "1"]
        ), mock.patch("sys.stderr", stderr):
            with self.assertRaises(SystemExit) as caught:
                main()
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("--confirm-paid", stderr.getvalue())

        stdout = io.StringIO()
        with mock.patch.object(
            sys,
            "argv",
            ["recover_translation_integrity.py", "--apply", "--provider", "openai_paid", "--confirm-paid", "--limit", "1"],
        ), mock.patch("sys.stdout", stdout):
            status = main()
        self.assertEqual(status, 0)

    def test_scraper_workflow_sets_explicit_openai_fallback_in_all_three_jobs_and_ci_workflow_exists(self):
        scraper_yml = (ROOT / ".github" / "workflows" / "scraper.yml").read_text(encoding="utf-8").replace("\r\n", "\n")
        self.assertEqual(scraper_yml.count('OPENAI_AUTOMATION_FALLBACK_ENABLED: "true"'), 3)

        ci_yml = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8").replace("\r\n", "\n")
        self.assertIn("python -m unittest discover -s scripts/tests -v", ci_yml)
        self.assertIn("npm run typecheck", ci_yml)
        self.assertIn("npm test", ci_yml)


if __name__ == "__main__":
    unittest.main()
