"""구버전·완료 번역 큐 자동 정리 및 동기화 마이그레이션의 SQL 계약을 검증한다."""

import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "supabase" / "migrations" / "202612160001_prune_superseded_and_sync_recovery_queues.sql"
FIX_MIGRATION = ROOT / "supabase" / "migrations" / "202612160002_fix_integrity_claim_and_missing_locale_enqueue.sql"


class PruneSupersededQueuesSqlContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8").replace("\r\n", "\n").casefold()

    def test_transaction_boundary_schema_reload_and_mapping_immutability(self):
        self.assertLess(self.sql.index("begin;"), self.sql.index("create or replace function"))
        self.assertLess(self.sql.index("notify pgrst, 'reload schema';"), self.sql.index("commit;"))
        self.assertNotIn("drop function", self.sql)
        self.assertNotIn("truncate", self.sql)
        self.assertNotIn("update public.translation_mappings", self.sql)
        self.assertNotIn("delete from public.translation_mappings", self.sql)

    def test_prune_function_cleans_retry_and_recovery_queues_with_service_role_guard(self):
        start = self.sql.index("create or replace function public.prune_superseded_translation_queues()")
        end = self.sql.index("create or replace function public.enqueue_translation_integrity_recovery_candidates")
        prune_sql = self.sql[start:end]
        self.assertIn("returns jsonb", prune_sql)
        self.assertIn("language plpgsql\nsecurity definer\nset search_path = ''", prune_sql)
        self.assertIn("auth.role() <> 'service_role'", prune_sql)
        self.assertIn("where trainer.option_count > 0", prune_sql)
        self.assertIn("elden-ring-shadow-of-the-erdtree-trainer-1768067282", prune_sql)
        self.assertIn("delete from public.translation_retry_queue q", prune_sql)
        self.assertIn("delete from public.translation_integrity_recovery_queue q", prune_sql)
        self.assertIn("update public.translation_integrity_recovery_queue q", prune_sql)
        self.assertIn("set state = 'completed'", prune_sql)
        self.assertIn("'retry_deleted'", prune_sql)
        self.assertIn("'recovery_deleted'", prune_sql)
        self.assertIn("'recovery_completed'", prune_sql)

    def test_enqueue_prunes_first_and_excludes_blocked_before_limit(self):
        start = self.sql.index("create or replace function public.enqueue_translation_integrity_recovery_candidates")
        end = self.sql.index("create or replace function public.claim_translation_integrity_recovery_v2")
        enqueue_sql = self.sql[start:end]
        self.assertIn("perform public.prune_superseded_translation_queues();", enqueue_sql)
        self.assertIn("existing.state = 'blocked'", enqueue_sql)
        self.assertLess(enqueue_sql.index("existing.state = 'blocked'"), enqueue_sql.index("order by r.id desc limit p_limit"))

    def test_claim_v2_supports_limit_up_to_10_and_requires_positive_option_count(self):
        start = self.sql.index("create or replace function public.claim_translation_integrity_recovery_v2")
        end = self.sql.index("create or replace function public.claim_due_translation_retries")
        claim_sql = self.sql[start:end]
        self.assertIn("returns table(trainer_id bigint,fling_url text,original_file_hash text,original_file_size bigint,option_count integer,lease_token uuid)", claim_sql)
        self.assertIn("p_limit not between 1 and 10", claim_sql)
        self.assertIn("where candidate.option_count > 0", claim_sql)
        self.assertIn("c.trainer_id::bigint,g.fling_url::text,t.original_file_hash::text,t.original_file_size::bigint,t.option_count::integer,c.lease_token::uuid", claim_sql)
        self.assertIn("for update skip locked limit p_limit", claim_sql)

    def test_claim_due_retries_prunes_before_claiming_and_grants_only_service_role(self):
        start = self.sql.index("create or replace function public.claim_due_translation_retries")
        retries_sql = self.sql[start:]
        self.assertIn("perform public.prune_superseded_translation_queues();", retries_sql)
        self.assertIn("for update skip locked", retries_sql)
        for fn in (
            "public.prune_superseded_translation_queues()",
            "public.enqueue_translation_integrity_recovery_candidates(integer)",
            "public.claim_translation_integrity_recovery_v2(integer)",
            "public.claim_due_translation_retries(integer)",
        ):
            self.assertIn(f"revoke all on function {fn} from public, anon, authenticated;", self.sql)
            self.assertIn(f"grant execute on function {fn} to service_role;", self.sql)


class IntegrityClaimAndMissingLocaleEnqueueSqlContracts(unittest.TestCase):
    """202612160002 엘든 링 claim 교차 오염 수정 및 누락 언어 전용 enqueue 계약을 검증한다."""

    @classmethod
    def setUpClass(cls):
        cls.raw_bytes = FIX_MIGRATION.read_bytes()
        cls.sql = cls.raw_bytes.decode("utf-8").replace("\r\n", "\n").casefold()

    def test_utf8_no_bom_transaction_boundary_and_source_table_immutability(self):
        self.assertFalse(self.raw_bytes.startswith(b"\xef\xbb\xbf"))
        self.assertLess(self.sql.index("begin;"), self.sql.index("create or replace function"))
        self.assertLess(self.sql.index("notify pgrst, 'reload schema';"), self.sql.index("commit;"))
        self.assertNotIn("drop function", self.sql)
        self.assertNotIn("truncate", self.sql)
        for table in ("public.translation_mappings", "public.trainers", "public.games"):
            self.assertNotIn(f"insert into {table}", self.sql)
            self.assertNotIn(f"update {table}", self.sql)
            self.assertNotIn(f"delete from {table}", self.sql)

    def test_prune_marks_option_complete_before_deleting_unactionable_four_locale_rows(self):
        start = self.sql.index("create or replace function public.prune_superseded_translation_queues()")
        end = self.sql.index("create or replace function public.enqueue_translation_integrity_recovery_candidates")
        prune_sql = self.sql[start:end]
        self.assertIn("auth.role() <> 'service_role'", prune_sql)
        self.assertIn("language plpgsql\nsecurity definer\nset search_path = ''", prune_sql)

        complete_idx = prune_sql.index("update public.translation_integrity_recovery_queue q")
        unactionable_idx = prune_sql.index("with deleted_unactionable_recovery as (")
        self.assertLess(complete_idx, unactionable_idx)
        self.assertIn("set state = 'completed'", prune_sql[complete_idx:unactionable_idx])

        unactionable_sql = prune_sql[unactionable_idx:]
        self.assertIn("delete from public.translation_integrity_recovery_queue q", unactionable_sql)
        self.assertIn("where q.state <> 'completed'", unactionable_sql)
        self.assertIn("values ('ko'::text), ('ja'::text), ('de'::text), ('es'::text)", unactionable_sql)
        self.assertIn("where not exists (", unactionable_sql)
        self.assertIn("m.trainer_id = q.trainer_id", unactionable_sql)
        self.assertIn("m.is_approved = true", unactionable_sql)
        self.assertIn("select recovery_deleted + count(*) into recovery_deleted from deleted_unactionable_recovery;", unactionable_sql)

    def test_enqueue_targets_only_missing_approved_locale_and_excludes_blocked_before_limit(self):
        start = self.sql.index("create or replace function public.enqueue_translation_integrity_recovery_candidates")
        end = self.sql.index("create or replace function public.claim_translation_integrity_recovery_v2")
        enqueue_sql = self.sql[start:end]
        self.assertIn("p_limit not between 1 and 200", enqueue_sql)
        self.assertIn("perform public.prune_superseded_translation_queues();", enqueue_sql)
        self.assertIn("exists (select 1 from public.translation_mappings m where m.trainer_id = r.id and m.is_approved = true)", enqueue_sql)
        self.assertIn("existing.state = 'blocked'", enqueue_sql)
        self.assertLess(enqueue_sql.index("existing.state = 'blocked'"), enqueue_sql.index("order by r.id desc limit p_limit"))
        self.assertIn("values ('ko'::text), ('ja'::text), ('de'::text), ('es'::text)", enqueue_sql)
        self.assertIn("where not exists (", enqueue_sql)
        self.assertNotIn("< r.option_count", enqueue_sql)

    def test_claim_v2_uses_outer_trainer_game_slug_for_elden_ring_group(self):
        start = self.sql.index("create or replace function public.claim_translation_integrity_recovery_v2")
        claim_sql = self.sql[start:]
        self.assertIn("returns table(trainer_id bigint,fling_url text,original_file_hash text,original_file_size bigint,option_count integer,lease_token uuid)", claim_sql)
        self.assertIn("p_limit not between 1 and 10", claim_sql)
        self.assertIn("join public.games trainer_game on trainer_game.id = trainer.game_id", claim_sql)
        self.assertIn("and trainer.option_count > 0", claim_sql)
        self.assertIn("where candidate.option_count > 0", claim_sql)
        self.assertIn("trainer_game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')", claim_sql)
        self.assertNotIn("candidate_game.slug", claim_sql)
        self.assertIn("c.trainer_id::bigint,g.fling_url::text,t.original_file_hash::text,t.original_file_size::bigint,t.option_count::integer,c.lease_token::uuid", claim_sql)
        self.assertIn("for update skip locked limit p_limit", claim_sql)

    def test_permissions_revoked_from_public_and_granted_to_service_role_only(self):
        for fn in (
            "public.prune_superseded_translation_queues()",
            "public.enqueue_translation_integrity_recovery_candidates(integer)",
            "public.claim_translation_integrity_recovery_v2(integer)",
        ):
            self.assertIn(f"revoke all on function {fn} from public, anon, authenticated;", self.sql)
            self.assertIn(f"grant execute on function {fn} to service_role;", self.sql)


if __name__ == "__main__":
    unittest.main()
