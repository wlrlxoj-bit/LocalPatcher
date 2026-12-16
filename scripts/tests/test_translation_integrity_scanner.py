"""무결성 복구용 다중 option-block 스캐너의 읽기 전용 경계를 검증한다."""

import pathlib
import sys
import types
import unittest

TESTS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))
from test_source_block_extraction import pe_fixture
from test_translation_pipeline_contracts import load_functions
from translation_validation import option_text_is_publishable, parse_options


class Section:
    def __init__(self, start=9000, size=20):
        self.PointerToRawData = start
        self.SizeOfRawData = size


def scanner(*, with_pe_ranges=False):
    namespace = {'parse_options': parse_options}
    if with_pe_ranges:
        safe_pe_ranges, = load_functions('scraper.py', ['_safe_pe_data_ranges'])
        namespace['scraper'] = types.SimpleNamespace(_safe_pe_data_ranges=safe_pe_ranges)
    _offsets, _signature, blocks = load_functions(
        'recover_translation_integrity.py',
        ['_all_offsets', '_slot_signature', 'scan_option_blocks'],
        namespace,
    )
    return blocks


class TranslationIntegrityScannerTests(unittest.TestCase):
    def test_enumerates_distinct_ascii_and_utf16le_blocks(self):
        scan = scanner()
        ascii_text = 'Num 1 - HP\nNum 2 - MP'
        utf16_text = 'Num 1 - Health\nNum 2 - Ammo'
        blob = b'X\n\n' + ascii_text.encode('ascii') + b'\0\0' + b'PADD' + b'\n\0\n\0' + utf16_text.encode('utf-16-le') + b'\0\0\0\0'
        slots = scan(blob, Section())
        self.assertEqual(len(slots), 2)
        self.assertEqual([slot['encoding'] for slot in slots], ['ASCII', 'UTF-16LE'])
        self.assertEqual([slot['original_text'] for slot in slots], [ascii_text, utf16_text])

    def test_rejects_false_positive_without_safe_separator_or_strict_decode(self):
        scan = scanner()
        no_separator = b'prefix Num 1 - HP\0\0'
        invalid_ascii = b'X\n\nNum 1 - HP\xff\0\0'
        self.assertEqual(scan(no_separator, Section()), ())
        self.assertEqual(scan(invalid_ascii, Section()), ())

    def test_rejects_utf16le_marker_at_odd_absolute_offset(self):
        scan = scanner()
        text = 'Num 1 - Health\nNum 2 - Ammo'
        # UTF-16LE separator와 marker 모두 홀수 절대 offset이다. 바이트열이 우연히
        # 맞아도 유효한 UTF-16LE slot으로 취급하면 안 된다.
        blob = b'X' + b'\n\0\n\0' + text.encode('utf-16-le') + b'\0\0\0\0'
        self.assertEqual(scan(blob, Section()), ())

    def test_rejects_entire_slot_when_it_overlaps_text_section(self):
        scan = scanner()
        text = 'Num 1 - HP\nNum 2 - MP'
        blob = b'X\n\n' + text.encode('ascii') + b'\0\0'
        # start=3; overlap must reject even though marker itself is outside the first byte.
        self.assertEqual(scan(blob, Section(start=5, size=4)), ())

    def test_exact_source_matching_rejects_duplicate_or_missing_slots(self):
        _matcher, checker = load_functions(
            'recover_translation_integrity.py',
            ['_slot_matches_candidate', 'scanner_slots_are_exact_superset'],
        )
        first = (10, 'ASCII', 12, 'Num 1 - HP')
        second = (40, 'ASCII', 12, 'Num 1 - MP')
        self.assertTrue(checker([first, second], [first, second]))
        self.assertFalse(checker([first, second], [first]))
        self.assertFalse(checker([first], [first, first]))

    def test_ctrl_num_1_block_is_scanned_in_ascii_and_utf16le(self):
        scan = scanner()
        ascii_text = 'Ctrl+Num 1 - Infinite Money\nCtrl+Num 2 - Instant Build'
        utf16_text = 'Ctrl+Num 1 - Infinite Health\nCtrl+Num 2 - Max Happiness'
        blob = (
            b'X\n\n' + ascii_text.encode('ascii') + b'\0\0'
            + b'PAD'
            + b'\n\0\n\0' + utf16_text.encode('utf-16-le') + b'\0\0\0\0'
        )
        slots = scan(blob, Section())
        self.assertEqual(len(slots), 2)
        self.assertEqual([slot['encoding'] for slot in slots], ['ASCII', 'UTF-16LE'])
        self.assertEqual([slot['original_text'] for slot in slots], [ascii_text, utf16_text])

    def test_exact_superset_accepts_leading_newline_trimmed_subslot_and_rejects_invalid_prefixes(self):
        _matcher, checker = load_functions(
            'recover_translation_integrity.py',
            ['_slot_matches_candidate', 'scanner_slots_are_exact_superset'],
        )
        body = 'Num 1 - Infinite Health\nNum 2 - Infinite Shield'
        # 실제 no-mans-sky(2683) 사례와 동일한 UTF-16LE 선행 \n\n 제거 접미 슬롯
        db_slot = (1042996, 'UTF-16LE', len(body), body)
        scanned_slot = (1042992, 'UTF-16LE', len(body) + 2, '\n\n' + body)
        self.assertTrue(checker([db_slot], [scanned_slot]))

        # ASCII \r\n 선행 개행도 정확히 일치할 때만 허용한다.
        ascii_db = (102, 'ASCII', len(body), body)
        ascii_scanned = (100, 'ASCII', len(body) + 2, '\r\n' + body)
        self.assertTrue(checker([ascii_db], [ascii_scanned]))

        # 공백·임의 문자열 접두, 잘못된 오프셋/홀수 바이트 차이, 길이 불일치는 모두 거부한다.
        for bad_candidate in (
            (1042992, 'UTF-16LE', len(body) + 2, '  ' + body),
            (1042992, 'UTF-16LE', len(body) + 2, 'XX' + body),
            (1042993, 'UTF-16LE', len(body) + 2, '\n\n' + body),
            (1042990, 'UTF-16LE', len(body) + 2, '\n\n' + body),
            (1042992, 'UTF-16LE', len(body) + 3, '\n\n' + body),
            (1043000, 'UTF-16LE', len(body), body),
        ):
            with self.subTest(bad_candidate=bad_candidate[:3]):
                self.assertFalse(checker([db_slot], [bad_candidate]))

    def test_matches_single_nul_pe_blocks_up_to_64kib_like_scraper(self):
        # 50개 이상 옵션으로 8,000바이트를 넘는 단일 NUL 종료 PE 블록이 scraper와
        # 동일한 (offset_dec, encoding, max_char_len, original_text)로 스캔돼야 한다.
        keys = [f"Num {n}" for n in range(10)] + [f"Ctrl+F{n}" for n in range(1, 21)] + [f"Shift+F{n}" for n in range(1, 21)]
        text = "\n".join(f"{key} - Option {index} " + "x" * 90 for index, key in enumerate(keys))
        self.assertGreater(len(text.encode('utf-16-le')), 8000)
        pe_bytes = bytes(pe_fixture(text, extra=2))
        safe_ranges, scraper_scan = load_functions(
            'scraper.py',
            ['_safe_pe_data_ranges', 'scan_cheat_string_offset'],
            {'option_text_is_publishable': option_text_is_publishable},
        )
        expected = scraper_scan(pe_bytes)
        self.assertIsNotNone(expected)
        slots = scanner(with_pe_ranges=True)(pe_bytes, Section(start=100000, size=16))
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0], expected)
        # 실행 가능 플래그만 가진 PE 섹션은 안전하게 거부해야 한다.
        exec_pe = bytes(pe_fixture('Num 1 - Infinite Health', flags=0x60000060))
        self.assertEqual(scanner(with_pe_ranges=True)(exec_pe, Section(start=100000, size=16)), ())
        # PE 헤더가 없는 합성 바이트에서도 선행 NUL + 단일 NUL 종료 블록을 읽는다.
        raw_single_nul = b'\x00\x00' + 'Num 1 - Health\nNum 2 - Mana'.encode('utf-16-le') + b'\x00\x00'
        synthetic_slots = scanner()(raw_single_nul, Section())
        self.assertEqual(len(synthetic_slots), 1)
        self.assertEqual(synthetic_slots[0]['offset_dec'], 2)
        self.assertEqual(synthetic_slots[0]['encoding'], 'UTF-16LE')


if __name__ == '__main__':
    unittest.main()
