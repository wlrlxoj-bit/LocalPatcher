"""실시간 수집 구간 우선 최신 트레이너 랭킹 통일 마이그레이션(202612160003) SQL 계약을 검증한다."""

import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "supabase" / "migrations" / "202612160003_unify_latest_trainer_ranking_live_era.sql"

EXPECTED_RPCS = (
    "public.requeue_safe_noindex_translation_candidates(integer)",
    "public.apply_translation_integrity_recovery_v2(bigint, uuid, jsonb)",
    "public.refresh_patcher_index_eligibility_snapshot(bigint)",
    "public.prune_superseded_translation_queues()",
    "public.enqueue_translation_integrity_recovery_candidates(integer)",
    "public.claim_translation_integrity_recovery_v2(integer)",
)


class UnifiedLatestTrainerRankingSqlContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw_bytes = MIGRATION.read_bytes()
        cls.sql = cls.raw_bytes.decode("utf-8").replace("\r\n", "\n").casefold()

    def _slice_function(self, header: str, next_header: str | None = None) -> str:
        start = self.sql.index(header)
        end = self.sql.index(next_header, start + 1) if next_header else self.sql.index("revoke all on function", start)
        return self.sql[start:end]

    def test_utf8_no_bom_transaction_and_schema_reload(self):
        self.assertFalse(self.raw_bytes.startswith(b"\xef\xbb\xbf"))
        self.assertLess(self.sql.index("begin;"), self.sql.index("create or replace function public.trainer_version_parts"))
        self.assertLess(self.sql.index("notify pgrst, 'reload schema';"), self.sql.index("commit;"))
        self.assertNotIn("drop function", self.sql)
        self.assertNotIn("truncate", self.sql)

    def test_trainer_version_parts_helper_is_immutable_with_empty_search_path(self):
        fn_sql = self._slice_function(
            "create or replace function public.trainer_version_parts(p_version_str text)",
            "create or replace function public.requeue_safe_noindex_translation_candidates",
        )
        self.assertIn("returns numeric[]", fn_sql)
        self.assertIn("language sql\nimmutable\nset search_path = ''", fn_sql)
        self.assertIn("pg_catalog.regexp_match(coalesce(p_version_str, ''), '.*v([0-9]+(?:[.][0-9]+)*)', 'i')", fn_sql)
        self.assertIn("'(?:[.]0)+$'", fn_sql)

    def test_all_six_rpcs_enforce_live_era_precedence_and_version_parts_tiebreak(self):
        sections = [
            (
                "requeue_safe_noindex",
                self._slice_function(
                    "create or replace function public.requeue_safe_noindex_translation_candidates",
                    "create or replace function public.apply_translation_integrity_recovery_v2",
                ),
                1,
            ),
            (
                "apply_integrity_v2",
                self._slice_function(
                    "create or replace function public.apply_translation_integrity_recovery_v2",
                    "create or replace function public.refresh_patcher_index_eligibility_snapshot",
                ),
                1,
            ),
            (
                "refresh_snapshot",
                self._slice_function(
                    "create or replace function public.refresh_patcher_index_eligibility_snapshot",
                    "create or replace function public.prune_superseded_translation_queues",
                ),
                1,
            ),
            (
                "prune_queues",
                self._slice_function(
                    "create or replace function public.prune_superseded_translation_queues",
                    "create or replace function public.enqueue_translation_integrity_recovery_candidates",
                ),
                3,
            ),
            (
                "enqueue_integrity",
                self._slice_function(
                    "create or replace function public.enqueue_translation_integrity_recovery_candidates",
                    "create or replace function public.claim_translation_integrity_recovery_v2",
                ),
                1,
            ),
            (
                "claim_integrity_v2",
                self._slice_function(
                    "create or replace function public.claim_translation_integrity_recovery_v2",
                    None,
                ),
                1,
            ),
        ]
        for label, body, expected_occurrences in sections:
            with self.subTest(rpc=label):
                self.assertIn("security definer\nset search_path = ''", body)
                self.assertIn("auth.role() <> 'service_role'", body)
                self.assertEqual(
                    body.count(">= timestamp '2026-07-01 00:00:00' then 1 else 0 end desc"),
                    expected_occurrences,
                )
                self.assertEqual(
                    body.count("then 1 else 0 end desc"),
                    expected_occurrences,
                )
                self.assertEqual(
                    body.count("else null end desc nulls last"),
                    expected_occurrences,
                )
                self.assertEqual(
                    body.count("public.trainer_version_parts("),
                    expected_occurrences,
                )

    def test_preserved_safety_invariants_across_critical_rpcs(self):
        # refresh_snapshot은 번역문 옵션 수 검증을 그대로 유지해야 한다.
        snapshot_sql = self._slice_function(
            "create or replace function public.refresh_patcher_index_eligibility_snapshot",
            "create or replace function public.prune_superseded_translation_queues",
        )
        self.assertIn("approved_translated_option_count >= option_count", snapshot_sql)

        # claim_v2는 바깥 trainer_game.slug를 사용해 엘든 링 교차 오염을 막아야 한다.
        claim_sql = self._slice_function(
            "create or replace function public.claim_translation_integrity_recovery_v2",
            None,
        )
        self.assertIn("join public.games trainer_game on trainer_game.id = trainer.game_id", claim_sql)
        self.assertIn("trainer_game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')", claim_sql)
        self.assertNotIn("candidate_game.slug", claim_sql)
        self.assertIn("p_limit not between 1 and 10", claim_sql)

        # enqueue는 누락 승인 언어만 등록하고 blocked 행을 limit 전에 제외해야 한다.
        enqueue_sql = self._slice_function(
            "create or replace function public.enqueue_translation_integrity_recovery_candidates",
            "create or replace function public.claim_translation_integrity_recovery_v2",
        )
        self.assertIn("perform public.prune_superseded_translation_queues();", enqueue_sql)
        self.assertIn("existing.state = 'blocked'", enqueue_sql)
        self.assertIn("'missing_language_slot'", enqueue_sql)

    def test_permissions_revoked_from_public_and_granted_to_service_role_only(self):
        all_fns = ("public.trainer_version_parts(text)",) + EXPECTED_RPCS
        for fn in all_fns:
            self.assertIn(f"revoke all on function {fn} from public, anon, authenticated;", self.sql)
            self.assertIn(f"grant execute on function {fn} to service_role;", self.sql)


if __name__ == "__main__":
    unittest.main()
