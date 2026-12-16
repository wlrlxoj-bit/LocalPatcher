"""IndexNow URL 필터링, 배치 전송, 비차단 오류 처리, 사이트맵 파싱 및 scraper 연동을 검증한다."""

import ast
import contextlib
import io
import os
import pathlib
import tempfile
import types
import unittest
from unittest import mock


SCRIPTS_DIR = pathlib.Path(__file__).resolve().parents[1]
REPO_ROOT = SCRIPTS_DIR.parent
SCRAPER_SOURCE = SCRIPTS_DIR / "scraper.py"

if str(SCRIPTS_DIR) not in os.sys.path:
    os.sys.path.insert(0, str(SCRIPTS_DIR))


class IndexNowUnitTests(unittest.TestCase):
    def setUp(self):
        import indexnow
        self.indexnow = indexnow

    def test_public_key_file_matches_default_constant(self):
        key_file = REPO_ROOT / "public" / f"{self.indexnow.DEFAULT_INDEXNOW_KEY}.txt"
        self.assertTrue(key_file.is_file(), "public/{key}.txt 정적 파일이 존재해야 한다")
        raw_bytes = key_file.read_bytes()
        self.assertFalse(raw_bytes.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM이 없어야 한다")
        self.assertEqual(raw_bytes.decode("utf-8"), "c7e9a4b281d6405fa3c8e2719b04d65a")

    def test_filter_indexnow_urls_accepts_only_indexable_locales_and_deduplicates(self):
        raw_urls = [
            "https://localpatcher.com/ko",
            "https://localpatcher.com/ko/patcher/elden-ring",
            "https://localpatcher.com/ja/patcher/elden-ring",
            "https://localpatcher.com/de/genre/rpg",
            "https://localpatcher.com/es/guides",
            "https://localpatcher.com/ko/patcher/elden-ring",  # 중복
            # 거절 대상: /en (noindex), 쿼리 문자열, /api, /admin, /support, 외부 호스트, http, 루트
            "https://localpatcher.com/en",
            "https://localpatcher.com/en/patcher/elden-ring",
            "https://localpatcher.com/ko/patcher/elden-ring?utm_source=test",
            "https://localpatcher.com/ko?",
            "https://localpatcher.com/ko/patcher/elden-ring#section",
            "https://localpatcher.com/api/prices",
            "https://localpatcher.com/ko/api/test",
            "https://localpatcher.com/ko/admin",
            "https://localpatcher.com/ko/admin/translations",
            "https://localpatcher.com/ko/support",
            "https://localpatcher.com/support",
            "https://localpatcher.com/",
            "http://localpatcher.com/ko/patcher/elden-ring",
            "https://evil.example.com/ko/patcher/elden-ring",
        ]
        filtered = self.indexnow.filter_indexnow_urls(raw_urls)
        self.assertEqual(
            filtered,
            [
                "https://localpatcher.com/ko",
                "https://localpatcher.com/ko/patcher/elden-ring",
                "https://localpatcher.com/ja/patcher/elden-ring",
                "https://localpatcher.com/de/genre/rpg",
                "https://localpatcher.com/es/guides",
            ],
        )

    def test_submit_indexnow_urls_batches_over_10000_and_handles_200_202(self):
        urls = [f"https://localpatcher.com/ko/patcher/game-{i}" for i in range(10_005)]
        responses = [
            types.SimpleNamespace(status_code=200),
            types.SimpleNamespace(status_code=202),
        ]
        stdout = io.StringIO()
        with mock.patch.object(self.indexnow.requests, "post", side_effect=responses) as post_mock, \
                contextlib.redirect_stdout(stdout):
            ok = self.indexnow.submit_indexnow_urls(urls)

        self.assertTrue(ok)
        self.assertEqual(post_mock.call_count, 2)
        first_payload = post_mock.call_args_list[0].kwargs["json"]
        second_payload = post_mock.call_args_list[1].kwargs["json"]
        self.assertEqual(first_payload["host"], "localpatcher.com")
        self.assertEqual(first_payload["key"], "c7e9a4b281d6405fa3c8e2719b04d65a")
        self.assertEqual(
            first_payload["keyLocation"],
            "https://localpatcher.com/c7e9a4b281d6405fa3c8e2719b04d65a.txt",
        )
        self.assertEqual(len(first_payload["urlList"]), 10_000)
        self.assertEqual(len(second_payload["urlList"]), 5)
        out = stdout.getvalue()
        self.assertIn("[INDEXNOW_SUBMITTED] count=10000 status=200", out)
        self.assertIn("[INDEXNOW_SUBMITTED] count=5 status=202", out)

    def test_submit_indexnow_urls_is_non_blocking_on_http_and_network_errors(self):
        secret_detail = "SECRET_TOKEN_DO_NOT_LEAK"
        cases = [
            (
                "http_422",
                mock.Mock(return_value=types.SimpleNamespace(status_code=422, text=secret_detail)),
                "[INDEXNOW_DEFERRED] reason=http_422",
            ),
            (
                "http_429",
                mock.Mock(return_value=types.SimpleNamespace(status_code=429, text=secret_detail)),
                "[INDEXNOW_DEFERRED] reason=http_429",
            ),
            (
                "http_503",
                mock.Mock(return_value=types.SimpleNamespace(status_code=503, text=secret_detail)),
                "[INDEXNOW_DEFERRED] reason=http_503",
            ),
            (
                "network_exception",
                mock.Mock(side_effect=self.indexnow.requests.RequestException(secret_detail)),
                "[INDEXNOW_DEFERRED] reason=network",
            ),
            (
                "unexpected_exception",
                mock.Mock(side_effect=RuntimeError(secret_detail)),
                "[INDEXNOW_DEFERRED] reason=error",
            ),
        ]
        for label, post_mock, expected_log in cases:
            with self.subTest(case=label):
                stdout = io.StringIO()
                with mock.patch.object(self.indexnow.requests, "post", post_mock), \
                        contextlib.redirect_stdout(stdout):
                    ok = self.indexnow.submit_indexnow_urls(["https://localpatcher.com/ko/patcher/elden-ring"])
                self.assertFalse(ok)
                self.assertIn(expected_log, stdout.getvalue())
                self.assertNotIn(secret_detail, stdout.getvalue())

    def test_submit_indexnow_urls_empty_after_filtering_returns_true_without_post(self):
        with mock.patch.object(self.indexnow.requests, "post") as post_mock:
            ok = self.indexnow.submit_indexnow_urls([
                "https://localpatcher.com/en/patcher/elden-ring",
                "https://localpatcher.com/ko/support",
            ])
        self.assertTrue(ok)
        post_mock.assert_not_called()

    def test_parse_sitemap_xml_and_cli_dry_run(self):
        sample_xml = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
        xmlns:xhtml="http://www.w3.org/1999/xhtml">
  <url>
    <loc>https://localpatcher.com/ko</loc>
    <xhtml:link rel="alternate" hreflang="ko" href="https://localpatcher.com/ko"/>
  </url>
  <url>
    <loc>https://localpatcher.com/ko/patcher/cyberpunk-2077</loc>
  </url>
  <url>
    <loc>https://localpatcher.com/en/patcher/cyberpunk-2077</loc>
  </url>
</urlset>"""
        locs = self.indexnow.parse_sitemap_locs(sample_xml)
        self.assertEqual(
            locs,
            [
                "https://localpatcher.com/ko",
                "https://localpatcher.com/ko/patcher/cyberpunk-2077",
                "https://localpatcher.com/en/patcher/cyberpunk-2077",
            ],
        )

        with tempfile.NamedTemporaryFile("w", suffix=".xml", encoding="utf-8", delete=False) as tmp:
            tmp.write(sample_xml)
            tmp_path = tmp.name

        try:
            stdout = io.StringIO()
            with mock.patch.object(self.indexnow.requests, "post") as post_mock, \
                    contextlib.redirect_stdout(stdout):
                rc = self.indexnow.main([
                    "--from-sitemap", tmp_path,
                    "--url", "https://localpatcher.com/ja/patcher/cyberpunk-2077",
                    "--dry-run",
                ])
            self.assertEqual(rc, 0)
            post_mock.assert_not_called()
            self.assertIn("[INDEXNOW_DRY_RUN] count=3", stdout.getvalue())
        finally:
            os.unlink(tmp_path)

    def test_scraper_revalidation_triggers_indexnow_non_blocking_for_indexable_locales(self):
        tree = ast.parse(SCRAPER_SOURCE.read_text(encoding="utf-8"))
        fn = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "revalidate_patcher_after_automation"
        )

        db = mock.Mock()
        snapshot_query = mock.Mock()
        snapshot_query.select.return_value = snapshot_query
        snapshot_query.eq.return_value = snapshot_query
        snapshot_query.execute.return_value = types.SimpleNamespace(
            data=[
                {"canonical_slug": "elden-ring", "language_code": "ko", "is_indexable": True},
                {"canonical_slug": "elden-ring", "language_code": "ja", "is_indexable": True},
                {"canonical_slug": "elden-ring", "language_code": "de", "is_indexable": False},
                {"canonical_slug": "elden-ring", "language_code": "en", "is_indexable": True},
            ]
        )
        db.table.side_effect = lambda name: snapshot_query if name == "patcher_index_eligibility_snapshot" else mock.Mock()

        revalidate_post = mock.Mock(return_value=types.SimpleNamespace(status_code=200, text="ok"))
        scope = {
            "PATCHER_REVALIDATE_URL": "https://localpatcher.com/api/internal/revalidate-patcher",
            "PATCHER_REVALIDATE_SECRET": "test-secret",
            "requests": types.SimpleNamespace(post=revalidate_post, RequestException=Exception),
            "notify_indexnow_for_trainer": self.indexnow.notify_indexnow_for_trainer,
        }
        exec(compile(ast.Module(body=[fn], type_ignores=[]), str(SCRAPER_SOURCE), "exec"), scope)

        # IndexNow가 422로 유예되더라도 revalidate_patcher_after_automation은 True를 유지해야 한다.
        stdout = io.StringIO()
        with mock.patch.object(
            self.indexnow.requests,
            "post",
            return_value=types.SimpleNamespace(status_code=422, text="key pending"),
        ) as indexnow_post, contextlib.redirect_stdout(stdout):
            ok = scope["revalidate_patcher_after_automation"](42, db=db)

        self.assertTrue(ok)
        indexnow_post.assert_called_once()
        submitted_urls = indexnow_post.call_args.kwargs["json"]["urlList"]
        self.assertEqual(
            submitted_urls,
            [
                "https://localpatcher.com/ko/patcher/elden-ring",
                "https://localpatcher.com/ja/patcher/elden-ring",
            ],
        )
        self.assertIn("[INDEXNOW_DEFERRED] reason=http_422", stdout.getvalue())

    def test_build_patcher_indexnow_urls_excludes_bare_locale_homepages(self):
        urls = self.indexnow.build_patcher_indexnow_urls("elden-ring", ["ko", "ja", "de", "es", "en"])
        self.assertEqual(
            urls,
            [
                "https://localpatcher.com/ko/patcher/elden-ring",
                "https://localpatcher.com/ja/patcher/elden-ring",
                "https://localpatcher.com/de/patcher/elden-ring",
                "https://localpatcher.com/es/patcher/elden-ring",
            ],
        )
        for locale in ("ko", "ja", "de", "es"):
            self.assertNotIn(f"https://localpatcher.com/{locale}", urls)

    def test_scraper_revalidation_skips_indexnow_when_notify_indexnow_is_false(self):
        tree = ast.parse(SCRAPER_SOURCE.read_text(encoding="utf-8"))
        fn = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "revalidate_patcher_after_automation"
        )
        revalidate_post = mock.Mock(return_value=types.SimpleNamespace(status_code=200, text="ok"))
        notifier_mock = mock.Mock(return_value=True)
        scope = {
            "PATCHER_REVALIDATE_URL": "https://localpatcher.com/api/internal/revalidate-patcher",
            "PATCHER_REVALIDATE_SECRET": "test-secret",
            "requests": types.SimpleNamespace(post=revalidate_post, RequestException=Exception),
            "notify_indexnow_for_trainer": notifier_mock,
        }
        exec(compile(ast.Module(body=[fn], type_ignores=[]), str(SCRAPER_SOURCE), "exec"), scope)

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            ok = scope["revalidate_patcher_after_automation"](42, db=mock.Mock(), notify_indexnow=False)

        self.assertTrue(ok)
        revalidate_post.assert_called_once()
        notifier_mock.assert_not_called()

    def test_notify_indexnow_fails_closed_when_snapshot_has_no_indexable_rows(self):
        for case_label, snapshot_rows in (
            (
                "all_non_indexable",
                [
                    {"canonical_slug": "elden-ring", "language_code": "ko", "is_indexable": False},
                    {"canonical_slug": "elden-ring", "language_code": "ja", "is_indexable": False},
                ],
            ),
            ("missing_snapshot_rows", []),
        ):
            with self.subTest(case=case_label):
                queried_tables = []

                def table_router(name):
                    queried_tables.append(name)
                    q = mock.Mock()
                    q.select.return_value = q
                    q.eq.return_value = q
                    if name == "patcher_index_eligibility_snapshot":
                        q.execute.return_value = types.SimpleNamespace(data=snapshot_rows)
                    elif name == "trainers":
                        q.execute.return_value = types.SimpleNamespace(
                            data=[{"game_id": 77, "games": {"slug": "raw-unverified-alias"}}]
                        )
                    elif name == "translation_mappings":
                        q.execute.return_value = types.SimpleNamespace(
                            data=[{"language_code": "ko", "is_approved": True}]
                        )
                    else:
                        q.execute.return_value = types.SimpleNamespace(data=[])
                    return q

                db = mock.Mock()
                db.table.side_effect = table_router

                with mock.patch.object(self.indexnow.requests, "post") as indexnow_post:
                    ok = self.indexnow.notify_indexnow_for_trainer(42, db=db)

                self.assertTrue(ok)
                indexnow_post.assert_not_called()
                self.assertNotIn(
                    "translation_mappings",
                    queried_tables,
                    "patcher_index_eligibility_snapshot을 우회해 translation_mappings로 폴백하면 안 된다",
                )


if __name__ == "__main__":
    unittest.main()
