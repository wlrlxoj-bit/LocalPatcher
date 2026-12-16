"""대기 중인 번역 원본을 안전하게 다시 수집하고 검증한다."""

import argparse
import os
import subprocess
import sys
import time
from urllib.parse import urlparse

from dotenv import load_dotenv
from supabase import create_client

load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env.local"), override=True)

TARGET_LOCALES = ("ko", "ja", "de", "es")


def reprocess_exit_code(*, apply: bool, failures: int) -> int:
    """dry-run은 성공으로 끝내고 실제 적용은 부분 실패도 종료 코드로 전달한다."""
    return 0 if not apply else (1 if failures else 0)


def discover_pending_urls(db, statuses, limit=None, page_size=1000):
    """ID 커서로 대기열 전체를 조회하고 원본 URL을 최초 순서로 중복 제거한다."""
    discovered, seen = [], set()
    missing_sources = 0
    last_id = 0
    while limit is None or len(discovered) < limit:
        rows = (db.rpc("list_pending_translation_sources", {
            "p_after_id": last_id,
            "p_page_size": page_size,
            "p_retry_rejected": "rejected" in statuses,
        }).execute().data or [])
        if not rows:
            break
        for row in rows:
            last_id = max(last_id, int(row["mapping_id"]))
            target = row.get("fling_url")
            parsed = urlparse(target) if isinstance(target, str) else None
            valid_target = bool(
                parsed and parsed.scheme in {"http", "https"} and parsed.netloc
            )
            if valid_target and target not in seen:
                seen.add(target)
                discovered.append(target)
                if limit is not None and len(discovered) >= limit:
                    break
            elif not valid_target:
                missing_sources += 1
        if len(rows) < page_size:
            break
    return discovered, missing_sources


def discover_missing_mapping_urls(db, scan_limit=100):
    """최근 트레이너의 대상 언어 매핑 0행을 조회한다.

    이 함수는 향후 DB 재시도 큐가 준비된 뒤에만 자동 선택에 사용한다.
    현재 ``pending`` 상태만으로는 재시도 가능 시점과 실패 원인을 알 수 없어
    스케줄러가 이 결과를 자동 처리해서는 안 된다.
    """
    rows = (db.table("trainers")
            .select("id,games(slug,fling_url),translation_mappings(language_code)")
            .order("id", desc=True).limit(scan_limit).execute().data or [])
    targets, missing_sources, details = [], 0, []
    for row in rows:
        locales = {mapping.get("language_code") for mapping in row.get("translation_mappings", [])}
        missing = sorted(set(TARGET_LOCALES) - locales)
        if not missing:
            continue
        game = row.get("games") or {}
        target = game.get("fling_url")
        parsed = urlparse(target) if isinstance(target, str) else None
        details.append({"trainer_id": row["id"], "slug": game.get("slug"), "missing": missing})
        if parsed and parsed.scheme in {"http", "https"} and parsed.netloc:
            if target not in targets:
                targets.append(target)
        else:
            missing_sources += 1
    return targets, missing_sources, details


def select_target_batch(targets, limit, offset=None, now=None):
    """명시적으로 요청한 대상만 제한한다. 시간 기반 자동 순환은 하지 않는다."""
    if not targets:
        return [], 0
    if offset is not None:
        return targets[offset:offset + limit], offset
    return targets[:limit], 0


def child_result_details(returncode, output, trainer_id, locale):
    """정확한 대상의 허용된 결과 토큰만 읽는다. 원문·stderr 전문은 반환하지 않는다."""
    import re
    import json

    codes = {
        "TRANSLATION_QUOTA", "TRANSLATION_API_TEMPORARY", "TRANSLATION_PERMANENT",
        "TRANSLATION_DB_TEMPORARY", "VALIDATION_FAILED", "VALIDATION_REJECTED",
        "UPSTREAM_HTTP_403", "UPSTREAM_HTTP_429", "RETRY_LIMIT_EXCEEDED",
        "SOURCE_URL_MISSING", "SOURCE_IDENTITY_MISMATCH", "SOURCE_OPTION_INCOMPLETE",
        "BINARY_PE_PARSE_FAILED", "SOURCE_OPTIONS_MISSING", "SOURCE_TEXT_SECTION_PROTECTED",
        "REPROCESS_WORKER_FAILED",
    }
    detail = {"outcome": "failed", "code": "REPROCESS_CHILD_FAILED", "queued": False}
    # 수동 URL은 호출 전에 trainer를 모르므로 관측 실패의 0번 identity만 허용한다.
    target = rf"trainer={trainer_id} locale={re.escape(locale)}" if trainer_id is not None else r"trainer=\d+ locale=" + re.escape(locale)
    terminal_events = []
    saved_statuses = []
    observations = []
    observation_codes = {
        "UPSTREAM_HTTP_403", "UPSTREAM_HTTP_429", "PAGE_HTTP_FAILED", "NO_DOWNLOAD_LINKS",
        "BINARY_DOWNLOAD_FAILED", "BINARY_EMPTY_RESPONSE", "BINARY_INVALID_EXECUTABLE",
        "BINARY_PE_PARSE_FAILED", "BINARY_ARCHIVE_INVALID", "SOURCE_OPTIONS_MISSING",
        "SOURCE_TEXT_SECTION_PROTECTED", "SOURCE_OPTION_INCOMPLETE",
        "PROCESSING_EXCEPTION", "PAGE_PROCESSING_EXCEPTION",
    }
    for line in output.splitlines():
        queued = re.fullmatch(r"\[RETRY_QUEUED\] " + target + r" state=(ready|deferred|blocked) code=([A-Z0-9_]+)", line)
        if queued and queued[2] in codes:
            terminal_events.append(line)
            detail = {"outcome": "blocked" if queued[1] == "blocked" else "deferred",
                      "code": queued[2], "queued": True}
        saved = re.fullmatch(r"\[save-outcome\] " + target + r" status=(approved|preserved|rejected|db_error)", line)
        if saved:
            saved_statuses.append(saved[1])
        if saved and saved[1] in {"approved", "preserved"}:
            terminal_events.append(line)
            if returncode == 0:
                detail = {"outcome": saved[1], "code": "NONE", "queued": False}
        protected = re.fullmatch(r"\[RETRY_PROTECTED\] " + target, line)
        if protected:
            terminal_events.append(line)
            if returncode == 0:
                detail = {"outcome": "preserved", "code": "EXISTING_MAPPING_PROTECTED", "queued": False}
        observation_target = rf"trainer={trainer_id or 0} locale={re.escape(locale)}"
        observed = re.fullmatch(r"\[SCRAPE_FAILURE\] " + observation_target + r" code=([A-Z0-9_]+)", line)
        if observed and observed[1] in observation_codes:
            observations.append(observed[1])
    if len(terminal_events) > 1 or len(saved_statuses) > 1 or len(observations) > 1 or (
        saved_statuses and saved_statuses[0] in {"rejected", "db_error"}
        and detail["outcome"] in {"approved", "preserved"}
    ) or (
        observations and terminal_events and (
            not detail["queued"] or detail["code"] != observations[0]
        )
    ):
        detail = {"outcome": "failed", "code": "CHILD_RESULT_CONFLICT", "queued": False}
    elif observations and not detail["queued"]:
        detail = {"outcome": "failed", "code": observations[0], "queued": False}
    if detail["outcome"] == "failed":
        if detail["code"] != "REPROCESS_CHILD_FAILED":
            pass
        elif returncode == 0 and "[ARCHIVE_ONLY_PAGE_SKIPPED]" in output:
            detail.update(outcome="skipped", code="ARCHIVE_RAR_ONLY")
        elif returncode == 0:
            detail.update(outcome="unconfirmed", code="CHILD_RESULT_UNCONFIRMED")
        # traceback 메시지는 버리고 널리 알려진 예외 타입만 진단 코드로 쓴다.
        else:
            for name in ("ModuleNotFoundError", "ImportError", "SyntaxError", "TimeoutExpired"):
                if any(line.startswith(name + ":") for line in output.splitlines()):
                    detail["code"] = {"ModuleNotFoundError": "CHILD_DEPENDENCY_MISSING",
                                      "ImportError": "CHILD_IMPORT_FAILED", "SyntaxError": "CHILD_SYNTAX_ERROR",
                                      "TimeoutExpired": "CHILD_TIMEOUT"}[name]
                    break
    # 공급자 실패 후 GPT가 성공할 수도 있으므로 진단과 최종 결과를 분리한다.
    provider_diagnostics = []
    for line in output.splitlines():
        event = re.fullmatch(
            r"\[TRANSLATION_PROVIDER_FAILED\] provider=(GEMINI|OPENAI_FALLBACK|OPENAI|AZURE|UNKNOWN) "
            r"code=(TRANSLATION_QUOTA|TRANSLATION_API_TEMPORARY|TRANSLATION_PERMANENT)"
            r"(?: quota_reason=(UNKNOWN|RUN_REQUEST_CAP|RUN_CHAR_CAP|MONTHLY_CONFIG_MISSING|"
            r"MONTHLY_CONFIG_REJECTED|MONTHLY_RESERVE_FAILED|MONTHLY_QUOTA_EXHAUSTED|"
            r"MONTHLY_FINALIZE_FAILED|PROVIDER_HTTP_QUOTA))? status=(0|[1-5][0-9]{2})", line,
        )
        if event:
            provider_diagnostics.append((event[1], event[2], event[3] or "NONE", event[4]))
    detail["providers"] = provider_diagnostics[:4]
    # 패처 재검증/DB fallback 결과는 관측 진단으로만 중계하며 outcome·종료 코드는 바꾸지 않는다.
    revalidation_target = rf"trainer={trainer_id}" if trainer_id is not None else r"trainer=[0-9]+"
    revalidation_events = []
    for line in output.splitlines():
        if re.fullmatch(r"\[PATCHER_REVALIDATED\] " + revalidation_target, line):
            revalidation_events.append(("REVALIDATED", "200"))
        elif re.fullmatch(r"\[PATCHER_REVALIDATE_NOT_CONFIGURED\]", line):
            revalidation_events.append(("NOT_CONFIGURED", "NONE"))
        else:
            failed = re.fullmatch(
                r"\[PATCHER_REVALIDATE_FAILED\] " + revalidation_target + r" status=(0|network|[1-5][0-9]{2})",
                line,
            )
            if failed:
                revalidation_events.append(("FAILED", failed[1]))
            elif re.fullmatch(r"\[PATCHER_REVALIDATE_FALLBACK_ENQUEUED\] " + revalidation_target, line):
                revalidation_events.append(("FALLBACK_ENQUEUED", "RPC"))
            elif re.fullmatch(r"\[PATCHER_REVALIDATE_FALLBACK_FAILED\] " + revalidation_target, line):
                revalidation_events.append(("FALLBACK_FAILED", "RPC"))
    detail["revalidation_events"] = revalidation_events[:4]
    # 진단은 동일 identity의 확정된 관측 실패에만 붙인다. 큐나 승인 증거는 아니다.
    diagnostic_lines = [line[len("[SOURCE_OPTION_DIAGNOSTIC] "):]
                        for line in output.splitlines()
                        if line.startswith("[SOURCE_OPTION_DIAGNOSTIC] ")]
    if (detail["code"] == "SOURCE_OPTION_INCOMPLETE" and detail["outcome"] in {"failed", "blocked"}
            and len(diagnostic_lines) == 1 and len(diagnostic_lines[0]) <= 512):
        try:
            diagnostic = json.loads(
                diagnostic_lines[0],
                object_pairs_hook=lambda pairs: dict(pairs) if len(dict(pairs)) == len(pairs) else None,
            )
        except (ValueError, TypeError):
            diagnostic = None
        if (isinstance(diagnostic, dict)
                and set(diagnostic) == {"trainer", "locale", "reason", "expected", "actual"}
                and type(diagnostic["trainer"]) is int
                and diagnostic["trainer"] == (trainer_id or 0)
                and diagnostic["locale"] == locale
                and isinstance(diagnostic["reason"], str)
                and diagnostic["reason"] in {
                    "EXPECTED_COUNT_UNKNOWN", "COUNT_MISMATCH", "UNPARSED_OPTION", "SOURCE_QUALITY_FAILED",
                }
                and all(value is None or type(value) is int and 0 <= value <= 1_000_000
                        for value in (diagnostic["expected"], diagnostic["actual"]))
                and diagnostic["expected"] != 0):
            expected, actual = diagnostic["expected"], diagnostic["actual"]
            reason = diagnostic["reason"]
            if ((reason == "EXPECTED_COUNT_UNKNOWN" and expected is None)
                    or (reason == "COUNT_MISMATCH" and (expected is None or actual is None or expected != actual))
                    or (reason in {"UNPARSED_OPTION", "SOURCE_QUALITY_FAILED"}
                        and (expected is None or actual is None or expected == actual))):
                detail["source_diagnostic"] = {
                    "reason": reason, "expected": expected, "actual": actual,
                }
    return detail


def classify_child_result(returncode, output):
    """과거 호출자의 결과 계약을 유지하되 실제 승인은 구조화된 상세 함수로 판별한다."""
    if "error=TranslationQuotaError" in output:
        return "quota_deferred"
    return "success" if returncode == 0 else "failed"


def claim_due_retry_targets(db, limit, recovery_trainer_ids=None):
    """DB가 실제로 준비된 재시도 항목만 원자적으로 claim하고 URL별로 묶는다."""
    rpc_name = "claim_due_translation_retries"
    payload = {"p_limit": limit}
    if recovery_trainer_ids:
        rpc_name = "claim_legacy_internal_quota_recovery"
        payload["p_trainer_ids"] = recovery_trainer_ids
    rows = (db.rpc(rpc_name, payload).execute().data or [])
    targets, missing_sources = [], []
    for row in rows:
        target = row.get("fling_url")
        parsed = urlparse(target) if isinstance(target, str) else None
        if not (parsed and parsed.scheme in {"http", "https"} and parsed.netloc):
            missing_sources.append((row.get("trainer_id"), row.get("language_code")))
            continue
        locale = row.get("language_code")
        if locale not in TARGET_LOCALES:
            continue
        # 하나의 FLiNG 게시물에 여러 trainer가 있을 수 있으므로 URL로 합치지 않는다.
        # claim한 (trainer, locale) 한 건만 하위 수집기로 전달한다.
        targets.append((target, row.get("trainer_id"), locale))
    return targets, missing_sources


def requeue_safe_noindex_candidates(db, *, chunk_limit, chunks):
    """명시된 운영 복구에서만 안전 noindex 후보를 제한된 청크로 다시 준비한다.

    후보의 최신 trainer 선택·수동/승인본 보호·lease 보존은 DB RPC가 원자적으로
    수행한다. 여기서는 집계만 출력하므로 URL, 원문, 번역문을 로그에 남기지 않는다.
    """
    queued_total = 0
    preserved_total = 0
    for _ in range(chunks):
        rows = (db.rpc("requeue_safe_noindex_translation_candidates", {
            "p_limit": chunk_limit,
        }).execute().data or [])
        if len(rows) != 1:
            raise RuntimeError("safe_noindex_requeue_result_invalid")
        row = rows[0]
        queued = row.get("queued_count")
        preserved = row.get("preserved_count")
        if not isinstance(queued, int) or not isinstance(preserved, int):
            raise RuntimeError("safe_noindex_requeue_result_invalid")
        queued_total += queued
        preserved_total += preserved
        # 이 청크가 비었으면 뒤 청크도 새 후보를 만들지 않으므로 즉시 끝낸다.
        if queued + preserved == 0:
            break
    print(f"[SAFE_NOINDEX_REQUEUE] queued={queued_total} preserved={preserved_total}")
    return queued_total, preserved_total


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--url", action="append", default=[])
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--offset", type=int, default=None,
                        help="명시 URL을 나눠 실행할 때만 쓰는 시작 위치")
    parser.add_argument("--recover-internal-quota-trainer", type=int, action="append", default=[],
                        help="운영 로그로 입증된 2730/2731의 과거 내부 한도 보류만 선별 claim")
    parser.add_argument("--requeue-safe-noindex", action="store_true",
                        help="명시 실행에서만 안전한 noindex 자동 번역 후보를 재큐잉")
    parser.add_argument("--requeue-chunks", type=int, default=1,
                        help="noindex 재큐잉 RPC 청크 수(1~20, 기본 1)")
    parser.add_argument("--provider", choices=["gemini", "azure", "openai_paid"],
                        default=os.getenv("TRANSLATION_PROVIDER", "gemini"))
    args = parser.parse_args()
    if args.recover_internal_quota_trainer:
        if (not args.apply or args.url or args.offset is not None or args.requeue_safe_noindex
                or not 1 <= args.limit <= 4
                or len(args.recover_internal_quota_trainer) > 2
                or not set(args.recover_internal_quota_trainer).issubset({2730, 2731})):
            parser.error("내부 한도 선별 복구는 --apply, limit 1~4 및 입증된 trainer만 허용합니다")
    if args.requeue_safe_noindex:
        if args.url or args.offset is not None or not args.apply:
            parser.error("noindex 재큐잉은 --apply와 함께 단독으로 실행해야 합니다")
        if not 1 <= args.limit <= 500 or not 1 <= args.requeue_chunks <= 20:
            parser.error("noindex 재큐잉 limit은 1~500, chunks는 1~20입니다")
    elif not 1 <= args.limit <= 20 or (args.offset is not None and args.offset < 0):
        parser.error("limit은 1~20, offset은 0 이상이어야 합니다")

    if args.requeue_safe_noindex:
        endpoint = os.getenv("NEXT_PUBLIC_SUPABASE_URL")
        key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        if not endpoint or not key:
            print("[REPROCESS_QUEUE_UNAVAILABLE]")
            return 1
        try:
            requeue_safe_noindex_candidates(
                create_client(endpoint, key),
                chunk_limit=args.limit,
                chunks=args.requeue_chunks,
            )
        except Exception:
            print("[SAFE_NOINDEX_REQUEUE_FAILED]")
            return 1
        return 0

    if args.url:
        retry_deadline = time.monotonic() + 1740
        target_locales, missing_sources = [
            (target, None, locale)
            for target in dict.fromkeys(args.url)
            for locale in TARGET_LOCALES
        ], 0
    else:
        if not args.apply:
            print("[REPROCESS_APPLY_REQUIRED]")
            return 0
        endpoint = os.getenv("NEXT_PUBLIC_SUPABASE_URL")
        key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        if not endpoint or not key:
            print("[REPROCESS_QUEUE_UNAVAILABLE]")
            return 1
        db = create_client(endpoint, key)
        # claim의 30분 lease에서 결과 정리용 60초를 남긴다. 비용 한도가 아니라
        # 이미 claim한 배치의 하위 프로세스 대기 예산이며 원격 요청 취소는 보장하지 않는다.
        retry_deadline = time.monotonic() + 1740
        if args.recover_internal_quota_trainer:
            target_locales, missing_sources = claim_due_retry_targets(
                db, args.limit, sorted(set(args.recover_internal_quota_trainer)),
            )
        else:
            target_locales, missing_sources = claim_due_retry_targets(db, args.limit)
        try:
            for trainer_id, language_code in missing_sources:
                if trainer_id is None or language_code not in TARGET_LOCALES:
                    continue
                db.rpc("schedule_translation_retry", {
                    "p_trainer_id": trainer_id,
                    "p_language_code": language_code,
                    "p_state": "blocked",
                    "p_failure_code": "SOURCE_URL_MISSING",
                    "p_delay_seconds": 0,
                }).execute()
        except Exception:
            print("[REPROCESS_QUEUE_WRITE_FAILED]")
            return 1
        if missing_sources:
            print("[REPROCESS_SOURCE_BLOCKED]")
    all_targets = list(target_locales)
    targets, selected_offset = select_target_batch(all_targets, args.limit, args.offset)
    print(f"[REPROCESS_READY_TARGETS] count={len(all_targets)} offset={selected_offset}")

    print(f"[대기열] mode={'apply' if args.apply else 'dry-run'} targets={len(targets)}")
    failures = 0
    counts = {key: 0 for key in ("approved", "preserved", "deferred", "blocked", "skipped", "unconfirmed", "failed")}

    for target_index, (target, trainer_id, locale) in enumerate(targets):
        if not args.apply:
            continue
        remaining = retry_deadline - time.monotonic()
        if remaining <= 0:
            failures += 1
            counts["failed"] += 1
            print(f"[REPROCESS_RESULT] trainer={trainer_id or 0} locale={locale} outcome=failed code=TIME_BUDGET_EXHAUSTED exit=none")
            continue
        # 남은 대상마다 한 번의 기회를 남기며 같은 대상의 자동 재실행은 하지 않는다.
        child_timeout = remaining / (len(targets) - target_index)
        command = [
            sys.executable,
            os.path.join(os.path.dirname(__file__), "scraper.py"),
            "--provider",
            args.provider,
        ]
        # 유료 OpenAI 재처리 실행 시 하위 scraper의 명시적 확인 플래그를 함께 전달한다.
        if args.provider == "openai_paid":
            command.append("--confirm-paid")
        command.extend([
            "--url",
            target,
            "--languages",
            locale,
        ])
        if trainer_id is not None:
            command.extend(["--trainer-id", str(trainer_id)])
        try:
            result = subprocess.run(command, check=False, capture_output=True, text=True,
                                    timeout=child_timeout)
        except subprocess.TimeoutExpired as exc:
            failures += 1
            counts["failed"] += 1
            # timeout의 출력은 bytes일 수도 있다. 예외·명령·원문은 출력하지 않고
            # 이미 기록된 고정 결과만 진단한다. 알 수 없는 상태는 lease를 보존한다.
            partial = "\n".join(
                value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value or ""
                for value in (exc.stdout, exc.stderr)
            )
            detail = child_result_details(0, partial, trainer_id, locale)
            confirmed = detail["outcome"] if detail["outcome"] in {
                "approved", "preserved", "blocked", "deferred",
            } else "unknown"
            print(f"[REPROCESS_RESULT] trainer={trainer_id or 0} locale={locale} outcome=failed code=CHILD_TIMEOUT confirmed={confirmed} exit=none")
            continue
        except Exception:
            failures += 1
            counts["failed"] += 1
            # 자식의 commit 직후 종료 여부를 알 수 없으므로 상태를 덮어쓰지 않는다.
            print(f"[REPROCESS_RESULT] trainer={trainer_id or 0} locale={locale} outcome=failed code=CHILD_START_FAILED exit=none")
            continue
        detail = child_result_details(
            result.returncode, (result.stdout or "") + "\n" + (getattr(result, "stderr", "") or ""),
            trainer_id, locale,
        )
        outcome = detail["outcome"]
        counts[outcome] += 1
        print(f"[REPROCESS_RESULT] trainer={trainer_id or 0} locale={locale} outcome={outcome} code={detail['code']} exit={result.returncode}")
        for provider, code, reason, status in detail["providers"]:
            print(f"[REPROCESS_PROVIDER] trainer={trainer_id or 0} locale={locale} provider={provider} code={code} reason={reason} status={status}")
        for event, status in detail["revalidation_events"]:
            print(f"[REPROCESS_REVALIDATION] trainer={trainer_id or 0} locale={locale} event={event} status={status}")
        if "source_diagnostic" in detail:
            diagnostic = detail["source_diagnostic"]
            print(f"[REPROCESS_SOURCE_DIAGNOSTIC] trainer={trainer_id or 0} locale={locale} "
                  f"reason={diagnostic['reason']} expected={diagnostic['expected'] if diagnostic['expected'] is not None else 'null'} "
                  f"actual={diagnostic['actual'] if diagnostic['actual'] is not None else 'null'}")
        if outcome in {"failed", "unconfirmed"}:
            # 출력 유실·모순만으로 자식의 commit 여부를 판단할 수 없다.
            # 부모는 terminal 상태와 claim의 30분 lease를 그대로 보존한다.
            failures += 1
        # DB의 blocked 상태로 격리(quarantine)된 항목은 큐에서 영구 제외되므로
        # 예약 배치 자체의 실패로 집계하지 않는다(무결성 복구·발견 큐 계약과 동일).

    print(f"[대기열 결과] targets={len(targets)} failures={failures}")
    print("[REPROCESS_SUMMARY] " + " ".join(f"{key}={value}" for key, value in counts.items()))
    return reprocess_exit_code(apply=args.apply, failures=failures)


if __name__ == "__main__":
    raise SystemExit(main())
