import hashlib
import io
import json
import pathlib
import sys
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from translation_validation import (
    SaveOutcome,
    ValidationResult,
    _log_save_error,
    is_option_candidate,
    is_untranslated_option_label,
    parse_options,
    save_validated_draft,
    validate_translation,
)


def fixture(size=1024):
    data = bytearray(size)
    data[:2] = b"MZ"
    return bytes(data)


class ValidationTests(unittest.TestCase):
    def check(self, **overrides):
        binary = overrides.pop("binary", fixture())
        args = dict(
            binary=binary,
            expected_sha256=hashlib.sha256(binary).hexdigest(),
            expected_size=len(binary),
            text_section=(64, 128),
            offset=256,
            max_char_len=100,
            encoding="UTF-16LE",
            original_text="Num 1 - Infinite Health",
            translated_text="Num 1 - 무한 체력",
            option_count=1,
            language_code="ko",
        )
        args.update(overrides)
        return validate_translation(**args)

    def test_utf16_pass(self):
        self.assertTrue(self.check().ok)

    def test_public_option_contract_rejects_empty_notes_long_control_and_duplicate(self):
        for label in ("**주석만", "가" * 181, "무한\x01체력"):
            with self.subTest(label=label):
                result = self.check(translated_text="Num 1 - " + label)
                self.assertIn("TRANSLATED_PUBLIC_OPTION_INVALID", result.codes)
        result = self.check(
            original_text="Ctrl+Num 1 - Health\nCtrl + Num 1 - Money",
            translated_text="Ctrl+Num 1 - 체력\nCtrl + Num 1 - 자금",
        )
        self.assertIn("SOURCE_PUBLIC_OPTION_INVALID", result.codes)
        self.assertIn("TRANSLATED_PUBLIC_OPTION_INVALID", result.codes)

    def test_display_count_is_not_an_implicit_per_slot_gate(self):
        result = self.check(option_count=35)
        self.assertTrue(result.ok)
        self.assertEqual(result.counts["display_option_count"], 35)
        self.assertEqual(result.counts["source_patchable_count"], 1)

    def test_explicit_complete_block_count_rejects_incomplete_source(self):
        result = self.check(
            option_count=50,
            expected_complete_block_count=50,
        )
        self.assertIn("SOURCE_EXPECTED_OPTION_COUNT_MISMATCH", result.codes)
        self.assertIn("TRANSLATED_EXPECTED_OPTION_COUNT_MISMATCH", result.codes)

    def test_explicit_complete_block_count_accepts_complete_block(self):
        result = self.check(expected_complete_block_count=1)
        self.assertTrue(result.ok)

    def test_note_only_translation_is_rejected_even_when_other_labels_are_translated(self):
        result = self.check(
            original_text="Num 1 - Infinite Health\nNum 2 - Money Multiplier **Takes effect after update",
            translated_text="Num 1 - 무한 체력\nNum 2 - Money Multiplier **수치 갱신 후 적용",
            expected_complete_block_count=2,
        )
        self.assertIn("UNTRANSLATED_OPTION_LABEL", result.codes)

    def test_group_title_is_not_counted_or_compared_as_option(self):
        result = self.check(
            original_text="Edit Character\nNum 1 - Infinite Health",
            translated_text="캐릭터 편집\nNum 1 - 무한 체력",
            expected_complete_block_count=1,
        )
        self.assertTrue(result.ok)

    def test_actual_option_mismatch_is_rejected(self):
        result = self.check(
            original_text="Num 1 - Infinite Health\nNum 2 - Infinite Ammo",
            translated_text="Num 1 - 무한 체력",
            option_count=35,
        )
        self.assertIn("TRANSLATED_OPTION_COUNT_MISMATCH", result.codes)

    def test_hotkey_prefix_and_delimiter_must_match(self):
        result = self.check(translated_text="Ctrl+Num 1: 무한 체력")
        self.assertIn("HOTKEY_FORMAT_MISMATCH", result.codes)

    def test_supported_delimiters_parse_exactly(self):
        text = (
            "Num 1 -> A\nNum 2 → B\nNum 3 - C\n"
            "Num 4 : D\nNum 5 – E\nNum 6 — F"
        )
        parsed = parse_options(text)
        self.assertEqual(len(parsed), 6)
        self.assertEqual([part[1].strip() for part in parsed], ["->", "→", "-", ":", "–", "—"])

    def test_missing_or_malformed_option_is_rejected(self):
        missing = self.check(
            original_text="Num 1 - A\nNum 2 – B",
            translated_text="Num 1 - 가",
        )
        malformed = self.check(
            original_text="Num 1 -> A",
            translated_text="Num 1 = 가",
        )
        self.assertIn("TRANSLATED_OPTION_COUNT_MISMATCH", missing.codes)
        self.assertIn("TRANSLATED_OPTION_COUNT_MISMATCH", malformed.codes)

    def test_single_key_candidates_with_invalid_delimiter_are_rejected(self):
        for invalid_line in ("Q = Infinite Health", "0 = Infinite Health",
                             "[ = Infinite Health", "] = Infinite Health"):
            with self.subTest(invalid_line=invalid_line):
                self.assertTrue(is_option_candidate(invalid_line))
                result = self.check(
                    translated_text=f"Num 1 - 무한 체력\n{invalid_line}",
                )
                self.assertIn("TRANSLATED_OPTION_PARSE_FAILED", result.codes)
                source_result = self.check(
                    original_text=f"Num 1 - Infinite Health\n{invalid_line}",
                )
                self.assertIn("SOURCE_OPTION_PARSE_FAILED", source_result.codes)

    def test_normal_header_is_not_an_option_candidate(self):
        self.assertFalse(is_option_candidate("Trainer Options"))
        result = self.check(
            original_text="Trainer Options\nNum 1 - Infinite Health",
            translated_text="트레이너 옵션\nNum 1 - 무한 체력",
        )
        self.assertNotIn("SOURCE_OPTION_PARSE_FAILED", result.codes)
        self.assertNotIn("TRANSLATED_OPTION_PARSE_FAILED", result.codes)

    def test_ascii_rejects_non_ascii(self):
        self.assertIn("ENCODING_ERROR", self.check(encoding="ASCII", max_char_len=8).codes)

    def test_same_source(self):
        self.assertIn("SAME_AS_SOURCE", self.check(translated_text="Num 1 - Infinite Health").codes)

    def test_ai_meta(self):
        self.assertIn(
            "AI_META_TEXT",
            self.check(translated_text="Sure, here is the translation: Num 1 - 무한 체력").codes,
        )

    def test_text_overlap(self):
        self.assertIn("TEXT_SECTION_OVERLAP", self.check(offset=80).codes)

    def test_out_of_range(self):
        self.assertIn("OFFSET_OUT_OF_RANGE", self.check(offset=1000).codes)

    def test_spanish_todo_words_pass_while_uppercase_todo_placeholder_fails(self):
        for translated_line in (
            "Num 1 - Obtener Todos los Objetos",
            "Num 1 - Bloqueo de Todo",
        ):
            with self.subTest(translated_line=translated_line):
                result = self.check(
                    original_text="Num 1 - Get All Items",
                    translated_text=translated_line,
                    language_code="es",
                )
                self.assertTrue(result.ok, result.codes)
        for placeholder in ("Num 1 - TODO", "Num 1 - TODO: traducir", "Num 1 - [TODO]"):
            with self.subTest(placeholder=placeholder):
                result = self.check(
                    original_text="Num 1 - Get All Items",
                    translated_text=placeholder,
                    language_code="es",
                )
                self.assertIn("FAILURE_TOKEN", result.codes)

    def test_single_word_cognates_allowed_only_for_de_and_es(self):
        for lang in ("de", "es"):
            for cognate in ("Karma", "Honor"):
                with self.subTest(lang=lang, cognate=cognate):
                    self.assertFalse(is_untranslated_option_label(cognate, cognate, language_code=lang))
            with self.subTest(lang=lang, phrase="Infinite Health"):
                self.assertTrue(
                    is_untranslated_option_label("Infinite Health", "Infinite Health", language_code=lang)
                )
        for lang in (None, "ko", "ja"):
            with self.subTest(lang=lang):
                self.assertTrue(is_untranslated_option_label("Karma", "Karma", language_code=lang))

        es_valid = self.check(
            original_text="Num 1 - Infinite Health\nNum 2 - Karma\nNum 3 - Honor",
            translated_text="Num 1 - Salud Infinita\nNum 2 - Karma\nNum 3 - Honor",
            option_count=3,
            language_code="es",
        )
        # 3개 중 2개가 원문과 같으면 _same_source(>50%)가 차단한다. 번역 비율이 절반 이상이면 통과한다.
        self.assertIn("SAME_AS_SOURCE", es_valid.codes)
        self.assertNotIn("UNTRANSLATED_OPTION_LABEL", es_valid.codes)

        es_ok = self.check(
            original_text="Num 1 - Infinite Health\nNum 2 - Karma",
            translated_text="Num 1 - Salud Infinita\nNum 2 - Karma",
            option_count=2,
            language_code="es",
        )
        self.assertTrue(es_ok.ok, es_ok.codes)

        de_multi_fail = self.check(
            original_text="Num 1 - Infinite Health\nNum 2 - God Mode",
            translated_text="Num 1 - Unendliche Gesundheit\nNum 2 - God Mode",
            option_count=2,
            language_code="de",
        )
        self.assertIn("UNTRANSLATED_OPTION_LABEL", de_multi_fail.codes)

        ko_cognate_fail = self.check(
            original_text="Num 1 - Infinite Health\nNum 2 - Karma",
            translated_text="Num 1 - 무한 체력\nNum 2 - Karma",
            option_count=2,
            language_code="ko",
        )
        self.assertIn("UNTRANSLATED_OPTION_LABEL", ko_cognate_fail.codes)


class FakeDb:
    def __init__(self, saved=True, outcome="approved"):
        self.saved, self.outcome, self.calls = saved, outcome, []
    def rpc(self, name, payload):
        self.calls.append((name, payload))
        data = (
            {"results": [{"saved": self.saved}]}
            if name == "upsert_translation_drafts"
            else {"outcome": self.outcome}
        )
        return type(
            "Q", (), {
                "execute": lambda _: type("R", (), {"data": data})()
            }
        )()


class FailingDb(FakeDb):
    def rpc(self, _name, _payload):
        raise RuntimeError("db unavailable")


class PersistenceTests(unittest.TestCase):
    mapping = {
        "trainer_id": 1,
        "language_code": "ko",
        "offset_dec": 10,
        "translated_text": "Num 1 - 무한 체력",
    }

    def test_approved_preservation(self):
        db = FakeDb(False)
        outcome = save_validated_draft(
            db, mapping=self.mapping, validation=ValidationResult(True)
        )
        self.assertEqual(outcome, SaveOutcome.PRESERVED)
        self.assertEqual([name for name, _ in db.calls], ["upsert_translation_drafts"])

    def test_locale_independence_and_pending_promotion(self):
        ko, ja = FakeDb(outcome="approved"), FakeDb(outcome="rejected")
        self.assertEqual(
            save_validated_draft(ko, mapping=self.mapping, validation=ValidationResult(True)),
            SaveOutcome.APPROVED,
        )
        self.assertEqual(
            save_validated_draft(
                ja,
                mapping={**self.mapping, "language_code": "ja"},
                validation=ValidationResult(False),
            ),
            SaveOutcome.REJECTED,
        )
        self.assertEqual(ko.calls[-1][0], "finalize_translation_draft")
        self.assertEqual(ko.calls[-1][1]["p_expected_translated_text"], self.mapping["translated_text"])
        self.assertEqual(ja.calls[-1][1]["p_status"], "rejected")

    def test_db_error_is_distinct(self):
        self.assertEqual(
            save_validated_draft(
                FailingDb(), mapping=self.mapping, validation=ValidationResult(True)
            ),
            SaveOutcome.DB_ERROR,
        )

    def test_finalize_rpc_response_is_mapped_strictly(self):
        for payload_outcome, expected in (
            ("preserved", SaveOutcome.PRESERVED),
            ("db_error", SaveOutcome.DB_ERROR),
            ("unexpected", SaveOutcome.DB_ERROR),
        ):
            with self.subTest(outcome=payload_outcome):
                self.assertEqual(
                    save_validated_draft(
                        FakeDb(outcome=payload_outcome),
                        mapping=self.mapping,
                        validation=ValidationResult(True),
                    ),
                    expected,
                )

    def test_finalize_rpc_mismatched_success_is_db_error(self):
        self.assertEqual(
            save_validated_draft(
                FakeDb(outcome="rejected"),
                mapping=self.mapping,
                validation=ValidationResult(True),
            ),
            SaveOutcome.DB_ERROR,
        )

    def test_api_error_log_contains_only_safe_fields(self):
        APIError = type("APIError", (Exception,), {})
        error = APIError({
            "code": "23505",
            "message": "token=DO_NOT_LOG_MESSAGE",
            "details": "https://private.example/project",
            "hint": "Bearer DO_NOT_LOG_BEARER",
            "secret": "DO_NOT_LOG_THIS",
            "url": "https://private.example/project",
            "payload": {"token": "ALSO_SECRET"},
        })
        output = io.StringIO()
        with redirect_stdout(output):
            _log_save_error(self.mapping, error)
        line = output.getvalue().strip()
        event = json.loads(line)
        self.assertEqual(event["trainer_id"], 1)
        self.assertEqual(event["locale"], "ko")
        self.assertEqual(event["offset"], 10)
        self.assertEqual(event["exception_type"], "APIError")
        self.assertEqual(event["code"], "23505")
        self.assertNotIn("message", event)
        self.assertNotIn("details", event)
        self.assertNotIn("hint", event)
        self.assertNotIn("DO_NOT_LOG_THIS", line)
        self.assertNotIn("DO_NOT_LOG_MESSAGE", line)
        self.assertNotIn("DO_NOT_LOG_BEARER", line)
        self.assertNotIn("ALSO_SECRET", line)
        self.assertNotIn("private.example", line)

    def test_api_error_attributes_and_general_exception_are_supported(self):
        APIError = type("APIError", (Exception,), {})
        api_error = APIError("opaque-secret")
        api_error.code = "PGRST116"
        api_error.message = "row count mismatch"
        api_output = io.StringIO()
        with redirect_stdout(api_output):
            _log_save_error(self.mapping, api_error)
        api_event = json.loads(api_output.getvalue())
        self.assertEqual(api_event["code"], "PGRST116")
        self.assertNotIn("opaque-secret", api_output.getvalue())

        general_output = io.StringIO()
        with redirect_stdout(general_output):
            _log_save_error(self.mapping, RuntimeError("DO_NOT_LOG_GENERAL"))
        general_event = json.loads(general_output.getvalue())
        self.assertEqual(
            set(general_event),
            {"event", "trainer_id", "locale", "offset", "exception_type"},
        )
        self.assertNotIn("DO_NOT_LOG_GENERAL", general_output.getvalue())

    def test_malicious_api_error_code_is_omitted(self):
        APIError = type("APIError", (Exception,), {})
        error = APIError({
            "code": "23505\r\nBearer DO_NOT_LOG_CODE",
            "message": "DO_NOT_LOG_MESSAGE",
        })
        output = io.StringIO()
        with redirect_stdout(output):
            _log_save_error(self.mapping, error)
        event = json.loads(output.getvalue())
        self.assertNotIn("code", event)
        self.assertNotIn("DO_NOT_LOG_CODE", output.getvalue())
        self.assertNotIn("DO_NOT_LOG_MESSAGE", output.getvalue())


if __name__ == "__main__":
    unittest.main()
