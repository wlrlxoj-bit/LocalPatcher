"""IndexNow 즉시 색인 제출 유틸리티 및 CLI.

검색 엔진(Bing, Yandex, Naver, Seznam 등 IndexNow 참여 엔진)에 색인 가능한
공개 현지화 경로(`ko`, `ja`, `de`, `es`)만 안전하게 배치 제출한다.
Vercel Hobby 비용을 유발하지 않도록 정적 공개 키 파일과 비차단 외부 API 호출만 사용한다.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import sys
from typing import Iterable, Sequence
from urllib.parse import urlsplit
import xml.etree.ElementTree as ElementTree

import requests


DEFAULT_INDEXNOW_HOST = "localpatcher.com"
DEFAULT_INDEXNOW_KEY = "c7e9a4b281d6405fa3c8e2719b04d65a"
INDEXNOW_ENDPOINT = "https://api.indexnow.org/indexnow"
INDEXNOW_LOCALES = ("ko", "ja", "de", "es")
INDEXNOW_MAX_BATCH_SIZE = 10_000
FORBIDDEN_PATH_SEGMENTS = frozenset({"admin", "api", "support", ".", ".."})


def filter_indexnow_urls(
    urls: Iterable[str],
    host: str = DEFAULT_INDEXNOW_HOST,
) -> list[str]:
    """색인 가능한 공개 현지화 URL만 순서를 보존하며 중복 없이 반환한다.

    허용 조건:
    - `https://{host}/{ko|ja|de|es}` 또는 `https://{host}/{ko|ja|de|es}/...`
    - 쿼리 문자열(`?`) 및 프래그먼트(`#`) 없음
    - `/en`, `/admin`, `/api`, `/support` 경로 완전 배제 (`noindex`·내부 경로 제출 금지)
    """
    expected_host = (host or DEFAULT_INDEXNOW_HOST).strip().lower()
    if not expected_host:
        return []

    filtered: list[str] = []
    seen: set[str] = set()

    for raw in urls:
        if not isinstance(raw, str):
            continue
        candidate = raw.strip()
        if (
            not candidate
            or "?" in candidate
            or "#" in candidate
            or any(ch.isspace() for ch in candidate)
        ):
            continue

        parsed = urlsplit(candidate)
        if (
            parsed.scheme != "https"
            or parsed.netloc != expected_host
            or parsed.query != ""
            or parsed.fragment != ""
            or not parsed.path.startswith("/")
            or "//" in parsed.path
        ):
            continue

        segments = parsed.path.split("/")[1:]
        if not segments or any(seg == "" for seg in segments):
            continue

        locale = segments[0]
        if locale not in INDEXNOW_LOCALES:
            continue

        if any(seg.lower() in FORBIDDEN_PATH_SEGMENTS for seg in segments[1:]):
            continue

        if candidate not in seen:
            seen.add(candidate)
            filtered.append(candidate)

    return filtered


def build_patcher_indexnow_urls(
    game_slug: str,
    locales: Iterable[str] = INDEXNOW_LOCALES,
    *,
    host: str = DEFAULT_INDEXNOW_HOST,
) -> list[str]:
    """단일 게임 슬러그와 색인 가능 로케일 목록으로부터 IndexNow 제출 URL을 생성한다."""
    if not isinstance(game_slug, str):
        return []
    clean_slug = game_slug.strip().strip("/")
    if (
        not clean_slug
        or "/" in clean_slug
        or "?" in clean_slug
        or "#" in clean_slug
        or any(ch.isspace() for ch in clean_slug)
    ):
        return []

    resolved_host = (host or DEFAULT_INDEXNOW_HOST).strip().lower()
    candidates: list[str] = []
    for locale in locales:
        if locale in INDEXNOW_LOCALES:
            # 단일 게임 갱신 시 로케일 홈(/{locale}) 반복 크롤링을 유발하지 않도록 패처 상세 URL만 제출한다.
            candidates.append(f"https://{resolved_host}/{locale}/patcher/{clean_slug}")

    return filter_indexnow_urls(candidates, host=resolved_host)


def submit_indexnow_urls(
    urls: Iterable[str],
    *,
    host: str = DEFAULT_INDEXNOW_HOST,
    key: str | None = None,
    timeout: int = 10,
    dry_run: bool = False,
) -> bool:
    """필터링된 URL 목록을 최대 10,000개 단위로 IndexNow API에 비차단 제출한다.

    네트워크 오류나 키 파일 배포 전 `422` 응답 등 모든 실패 상황에서 예외를 전파하지 않고
    `[INDEXNOW_DEFERRED]` 로그만 남긴 뒤 `False`를 반환한다.
    """
    resolved_host = (host or DEFAULT_INDEXNOW_HOST).strip().lower()
    raw_key = os.getenv("INDEXNOW_KEY", DEFAULT_INDEXNOW_KEY) if key is None else str(key)
    resolved_key = raw_key.strip() or DEFAULT_INDEXNOW_KEY

    filtered = filter_indexnow_urls(urls, host=resolved_host)
    if not filtered:
        return True

    batches = [
        filtered[idx:idx + INDEXNOW_MAX_BATCH_SIZE]
        for idx in range(0, len(filtered), INDEXNOW_MAX_BATCH_SIZE)
    ]

    if dry_run:
        print(f"[INDEXNOW_DRY_RUN] count={len(filtered)} batches={len(batches)} host={resolved_host}")
        return True

    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "LocalPatcher-IndexNow/1.0",
    }
    key_location = f"https://{resolved_host}/{resolved_key}.txt"

    for batch in batches:
        payload = {
            "host": resolved_host,
            "key": resolved_key,
            "keyLocation": key_location,
            "urlList": batch,
        }
        try:
            response = requests.post(
                INDEXNOW_ENDPOINT,
                json=payload,
                headers=headers,
                timeout=timeout,
            )
            if response.status_code in (200, 202):
                print(f"[INDEXNOW_SUBMITTED] count={len(batch)} status={response.status_code}")
                continue

            safe_status = (
                response.status_code
                if type(response.status_code) is int and 100 <= response.status_code <= 599
                else 0
            )
            print(f"[INDEXNOW_DEFERRED] reason=http_{safe_status}")
            return False
        except requests.RequestException:
            print("[INDEXNOW_DEFERRED] reason=network")
            return False
        except Exception:
            print("[INDEXNOW_DEFERRED] reason=error")
            return False

    return True


def parse_sitemap_locs(xml_text: str) -> list[str]:
    """사이트맵 XML 문자열에서 모든 `<loc>...</loc>` 태그 텍스트를 추출한다."""
    if not xml_text or not xml_text.strip():
        return []
    root = ElementTree.fromstring(xml_text)
    locs: list[str] = []
    for elem in root.iter():
        tag = elem.tag
        if isinstance(tag, str) and (tag == "loc" or tag.endswith("}loc")):
            if elem.text and elem.text.strip():
                locs.append(elem.text.strip())
    return locs


def load_sitemap_urls(source: str, *, timeout: int = 15) -> list[str]:
    """원격 사이트맵 URL 또는 로컬 XML 파일 경로에서 `<loc>` URL 목록을 읽어온다."""
    target = source.strip()
    if target.startswith(("http://", "https://")):
        response = requests.get(
            target,
            headers={"User-Agent": "LocalPatcher-IndexNow/1.0"},
            timeout=timeout,
        )
        if response.status_code != 200:
            raise RuntimeError(f"sitemap HTTP {response.status_code}")
        return parse_sitemap_locs(response.text)

    xml_text = pathlib.Path(target).read_text(encoding="utf-8")
    return parse_sitemap_locs(xml_text)


def _extract_snapshot_targets(rows: object) -> tuple[str | None, list[str]]:
    """`patcher_index_eligibility_snapshot` 조회 행에서 canonical slug와 색인 가능 언어를 추출한다."""
    if not isinstance(rows, list) or not rows:
        return None, []

    canonical_slug: str | None = None
    locales: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        slug_val = row.get("canonical_slug")
        if canonical_slug is None and isinstance(slug_val, str) and slug_val.strip():
            canonical_slug = slug_val.strip()
        lang_val = row.get("language_code")
        if row.get("is_indexable") is True and lang_val in INDEXNOW_LOCALES and lang_val not in locales:
            locales.append(lang_val)

    if not canonical_slug or not locales:
        return None, []
    return canonical_slug, locales


def resolve_indexnow_targets_for_trainer(trainer_id: int, db: object) -> tuple[str | None, list[str]]:
    """트레이너 ID에 대해 검증된 canonical slug와 색인 가능(`is_indexable=true`) 로케일을 조회한다.

    `patcher_index_eligibility_snapshot`에서 `is_indexable=true` 행이 확인되지 않으면
    항상 `(None, [])`로 fail-closed 반환하여 비색인(`noindex`) 경로 제출을 원천 차단한다.
    """
    if type(trainer_id) is not int or trainer_id <= 0 or db is None:
        return None, []

    table_fn = getattr(db, "table", None)
    if not callable(table_fn):
        return None, []

    # 1. 최신 트레이너 기준 패처 색인 스냅샷 조회 (가장 정확한 canonical slug 및 색인 자격 원천)
    snap_res = (
        table_fn("patcher_index_eligibility_snapshot")
        .select("canonical_slug,language_code,is_indexable")
        .eq("latest_trainer_id", trainer_id)
        .execute()
    )
    snap_rows = getattr(snap_res, "data", None)
    if isinstance(snap_rows, list) and len(snap_rows) > 0:
        return _extract_snapshot_targets(snap_rows)

    # 2. 별칭/구버전 트레이너인 경우 trainers -> game_id 경유로 스냅샷 재조회
    trainer_res = (
        table_fn("trainers")
        .select("game_id")
        .eq("id", trainer_id)
        .execute()
    )
    trainer_rows = getattr(trainer_res, "data", None)
    if not isinstance(trainer_rows, list) or not trainer_rows or not isinstance(trainer_rows[0], dict):
        return None, []

    game_id = trainer_rows[0].get("game_id")
    if type(game_id) is int and game_id > 0:
        game_snap_res = (
            table_fn("patcher_index_eligibility_snapshot")
            .select("canonical_slug,language_code,is_indexable")
            .eq("game_id", game_id)
            .execute()
        )
        game_snap_rows = getattr(game_snap_res, "data", None)
        if isinstance(game_snap_rows, list) and len(game_snap_rows) > 0:
            return _extract_snapshot_targets(game_snap_rows)

    return None, []


def notify_indexnow_for_trainer(
    trainer_id: int,
    db: object = None,
    *,
    locales: Iterable[str] | None = None,
    game_slug: str | None = None,
    host: str = DEFAULT_INDEXNOW_HOST,
) -> bool:
    """트레이너 재검증 직후 색인 가능한 패처 상세 URL만 비차단으로 IndexNow에 알린다."""
    try:
        resolved_slug = game_slug
        resolved_locales = list(locales) if locales is not None else None
        if not resolved_slug or resolved_locales is None:
            db_slug, db_locales = resolve_indexnow_targets_for_trainer(trainer_id, db)
            if not resolved_slug:
                resolved_slug = db_slug
            if resolved_locales is None:
                resolved_locales = db_locales

        if not resolved_slug or not resolved_locales:
            return True

        target_urls = build_patcher_indexnow_urls(resolved_slug, resolved_locales, host=host)
        if not target_urls:
            return True
        return submit_indexnow_urls(target_urls, host=host)
    except Exception:
        print("[INDEXNOW_DEFERRED] reason=error")
        return False


def main(argv: Sequence[str] | None = None) -> int:
    """IndexNow 수동/배치 제출 CLI 진입점."""
    parser = argparse.ArgumentParser(description="Submit indexable LocalPatcher URLs to IndexNow.")
    parser.add_argument(
        "--from-sitemap",
        type=str,
        default=None,
        help="사이트맵 XML URL(예: https://localpatcher.com/sitemap.xml) 또는 로컬 XML 파일 경로",
    )
    parser.add_argument(
        "--url",
        action="append",
        default=[],
        help="제출할 단일 URL (여러 번 지정 가능)",
    )
    parser.add_argument(
        "--host",
        type=str,
        default=DEFAULT_INDEXNOW_HOST,
        help=f"제출 대상 호스트 (기본값: {DEFAULT_INDEXNOW_HOST})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="실제 HTTP POST를 전송하지 않고 필터링 결과만 검증",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)
    collected_urls: list[str] = []

    if args.from_sitemap:
        try:
            collected_urls.extend(load_sitemap_urls(args.from_sitemap))
        except Exception:
            print("[INDEXNOW_DEFERRED] reason=sitemap_load_failed")
            return 1

    if args.url:
        collected_urls.extend(args.url)

    ok = submit_indexnow_urls(
        collected_urls,
        host=args.host,
        dry_run=args.dry_run,
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
