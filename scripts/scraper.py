import os
import re
import sys
import json
import hashlib
import zipfile
import io
import argparse
import time
from datetime import datetime, timedelta, timezone
import xml.etree.ElementTree as ElementTree
from urllib.parse import parse_qs, quote, urlparse
import requests
from bs4 import BeautifulSoup
import pefile
from supabase import create_client, Client
from fling_utils import (
    find_game_by_canonical_slug,
    normalize_fling_slug,
    parse_trainer_version,
)
from indexnow import notify_indexnow_for_trainer
from translation_validation import (
    is_option_candidate,
    is_untranslated_option_label,
    is_valid_option_label,
    option_text_is_publishable,
    parse_option_line,
    parse_options,
    save_validated_draft,
    validate_translation,
)

sys.stdout.reconfigure(encoding='utf-8')

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env.local'), override=True)

# Environment variables setup
SUPABASE_URL = os.environ.get("NEXT_PUBLIC_SUPABASE_URL")
# Use Service Role Key for writing to DB securely in backend workflows, fallback to Anon Key
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_SECRET_KEY") or os.environ.get("NEXT_PUBLIC_SUPABASE_ANON_KEY")

def environment_nonnegative_int(name, default):
    """잘못된 실행 환경 값이 전체 자동화를 중단시키지 않도록 안전한 상한을 반환한다."""
    try:
        return max(0, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
AZURE_TRANSLATOR_KEY = os.environ.get("AZURE_TRANSLATOR_KEY")
AZURE_TRANSLATOR_REGION = os.environ.get("AZURE_TRANSLATOR_REGION")
AZURE_TRANSLATOR_ENDPOINT = (os.environ.get("AZURE_TRANSLATOR_ENDPOINT") or "https://api.cognitive.microsofttranslator.com").rstrip("/")
TRANSLATION_PROVIDER = "gemini"


# Gemini 실패 시 GPT 보조 경로의 명시적 활성화 설정은 유지한다.
OPENAI_AUTOMATION_FALLBACK_ENABLED = os.environ.get(
    "OPENAI_AUTOMATION_FALLBACK_ENABLED", "true"
).strip().lower() == "true"
PATCHER_REVALIDATE_URL = (os.environ.get("PATCHER_REVALIDATE_URL") or "").strip()
PATCHER_REVALIDATE_SECRET = os.environ.get("PATCHER_REVALIDATE_SECRET")
# FLiNG는 짧은 간격의 연속 다운로드를 WAF/rate limit으로 차단할 수 있다. 같은
# 실행에서의 FLiNG 요청만 보수적으로 간격을 둔다(다른 API 호출에는 적용하지 않는다).
# 환경 변수 오입력으로 한 번의 예약 배치가 수십 분 대기하지 않도록, 요청 간격과
# 429 대기 시간에 상한을 둔다. 최대 20개 게시물 기준 전체 429 대기도 60초다.
FLING_REQUEST_MIN_INTERVAL_SECONDS = min(
    environment_nonnegative_int("FLING_REQUEST_MIN_INTERVAL_SECONDS", 2), 5
)
FLING_429_RETRY_MAX_SECONDS = 10
FLING_RETRY_SLEEP_BUDGET_SECONDS = 60
# 사이트맵은 전체 원본을 발견하지만, 한 실행에서 실제 파일을 여는 수는 작게
# 제한한다. URL 발견과 무거운 다운로드/번역 작업을 분리해 FLiNG WAF를 피한다.
DISCOVERY_CLAIM_DEFAULT_LIMIT = 3
DISCOVERY_CLAIM_MAX_LIMIT = 5
DISCOVERY_UPSERT_BATCH_SIZE = 5_000
FLING_POST_SITEMAP_URL = "https://flingtrainer.com/post-sitemap.xml"
last_llm_provider = None
last_fling_request_at = 0.0
fling_retry_sleep_used_seconds = 0
# 실행 단위 Gemini quota 회로차단기: 첫 403/429 quota 소진 후 후속 청크에서
# 불필요한 Gemini 재호출을 건너뛰고 OpenAI 보조 경로로 직행한다.
_GEMINI_QUOTA_EXHAUSTED_IN_RUN = False
_GEMINI_QUOTA_CIRCUIT_LOGGED = False


def reset_gemini_quota_circuit_breaker():
    """실행 단위 Gemini quota 회로차단기 상태를 초기화한다."""
    global _GEMINI_QUOTA_EXHAUSTED_IN_RUN, _GEMINI_QUOTA_CIRCUIT_LOGGED
    _GEMINI_QUOTA_EXHAUSTED_IN_RUN = False
    _GEMINI_QUOTA_CIRCUIT_LOGGED = False

class TranslationQuotaError(RuntimeError):
    """민감한 외부 세부정보 없이 고정 quota 사유와 선택적 HTTP 상태를 보존한다."""

    def __init__(self, message="TRANSLATION_QUOTA", reason_code="UNKNOWN", status_code=None):
        self.reason_code = reason_code if reason_code in {
            "UNKNOWN", "RUN_REQUEST_CAP", "RUN_CHAR_CAP", "MONTHLY_CONFIG_MISSING",
            "MONTHLY_CONFIG_REJECTED", "MONTHLY_RESERVE_FAILED",
            "MONTHLY_QUOTA_EXHAUSTED", "MONTHLY_FINALIZE_FAILED", "PROVIDER_HTTP_QUOTA",
        } else "UNKNOWN"
        self.status_code = status_code if type(status_code) is int and status_code in (403, 429) else None
        super().__init__(message)


class TranslationProviderError(RuntimeError):
    """응답 본문·URL 없이 HTTP 상태만 보존하는 공급자 오류다."""

    def __init__(self, status_code):
        self.status_code = status_code if type(status_code) is int and 100 <= status_code <= 599 else None
        super().__init__("TRANSLATION_API_HTTP")


def retry_failure_policy(exc):
    """재시도 가능한 공급자 장애와 영구 번역 실패를 안전한 코드로 분리한다."""
    if isinstance(exc, TranslationQuotaError):
        return "deferred", "TRANSLATION_QUOTA", 86400
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return "deferred", "TRANSLATION_API_TEMPORARY", 1800
    if isinstance(exc, TranslationProviderError) and (exc.status_code == 429 or (exc.status_code is not None and exc.status_code >= 500)):
        return "deferred", "TRANSLATION_API_TEMPORARY", 1800
    return "blocked", "TRANSLATION_PERMANENT", 0


def schedule_translation_retry(db, trainer_id, language_code, state, failure_code, delay_seconds):
    """service_role RPC로 재시도 상태를 저장하고 비밀 없는 결과 코드만 남긴다."""
    try:
        result = db.rpc("schedule_translation_retry", {
            "p_trainer_id": trainer_id,
            "p_language_code": language_code,
            "p_state": state,
            "p_failure_code": failure_code,
            "p_delay_seconds": delay_seconds,
        }).execute()
        if result.data is True:
            print(f"[RETRY_QUEUED] trainer={trainer_id} locale={language_code} state={state} code={failure_code}")
            return True
    except Exception:
        pass
    print("[RETRY_QUEUE_WRITE_FAILED]")
    return False


def defer_existing_trainers_for_upstream(db, game_slug, game_title_en, source_url, languages, status_code):
    """이미 등록된 게임만 upstream 차단 재시도 큐에 보류한다.

    새 게시물이 403/429를 받았을 때에는 게임/트레이너를 만들지 않는다. 반면 기존
    게임의 최신 원본 URL은 갱신하고, 가장 최근 trainer의 요청 언어별 큐에 다음
    실행 시점과 원인 코드를 남긴다. 큐 기록 실패는 호출자에게 실패로 전달한다.
    """
    game_row = find_game_by_canonical_slug(db, game_slug, game_title_en)
    if not game_row:
        print(f"[UPSTREAM_DOWNLOAD_DEFERRED_UNTRACKED] status={status_code} slug={game_slug}")
        return True
    game_id = game_row['id']
    db.table('games').update({'fling_url': source_url}).eq('id', game_id).execute()
    trainers = (db.table('trainers').select('id').eq('game_id', game_id)
                .order('id', desc=True).limit(1).execute().data or [])
    if not trainers:
        print(f"[UPSTREAM_DOWNLOAD_DEFERRED_UNTRACKED] status={status_code} game={game_id}")
        return True
    failure_code = f"UPSTREAM_HTTP_{status_code}"
    queued = True
    for language_code in sorted(set(languages)):
        queued = schedule_translation_retry(
            db, trainers[0]['id'], language_code, 'deferred', failure_code, 10_800,
        ) and queued
    print(
        f"[UPSTREAM_DOWNLOAD_DEFERRED] status={status_code} game={game_id} "
        f"trainer={trainers[0]['id']} locales={','.join(sorted(set(languages)))} queued={queued}"
    )
    return queued


def complete_translation_retry(db, trainer_id, language_code):
    """검증·저장이 완료된 언어의 재시도 큐 항목을 제거한다."""
    try:
        result = db.rpc("complete_translation_retry", {
            "p_trainer_id": trainer_id,
            "p_language_code": language_code,
        }).execute()
        if result.data is True:
            print(f"[RETRY_COMPLETED] trainer={trainer_id} locale={language_code}")
            return True
    except Exception:
        pass
    print("[RETRY_QUEUE_WRITE_FAILED]")
    return False


def revalidate_patcher_after_automation(trainer_id, db=None, notify_indexnow=True):
    """저장 완료한 trainer의 공개 페이지와 sitemap ISR을 웹훅으로 갱신한다.

    웹훅이 미설정·비200·네트워크 오류로 실패하면 DB RPC로 패처 인덱스 스냅샷과
    재검증 outbox를 직접 갱신해 노출 누락을 막는다. 응답 본문·URL·예외 원문은
    로그에 남기지 않는다. 미승인 신규 트레이너 삽입 등 비색인 동기화 시에는
    `notify_indexnow=False`로 호출해 IndexNow 알림을 생략한다.
    """
    if type(trainer_id) is not int or trainer_id <= 0:
        return False
    revalidated = False
    if not PATCHER_REVALIDATE_URL or not PATCHER_REVALIDATE_SECRET:
        print("[PATCHER_REVALIDATE_NOT_CONFIGURED]")
    else:
        try:
            response = requests.post(
                PATCHER_REVALIDATE_URL,
                headers={"Authorization": f"Bearer {PATCHER_REVALIDATE_SECRET}"},
                json={"trainerId": trainer_id},
                timeout=10,
            )
            if response.status_code == 200:
                print(f"[PATCHER_REVALIDATED] trainer={trainer_id}")
                revalidated = True
            else:
                status = (
                    response.status_code
                    if type(response.status_code) is int and 100 <= response.status_code <= 599
                    else 0
                )
                print(f"[PATCHER_REVALIDATE_FAILED] trainer={trainer_id} status={status}")
        except requests.RequestException:
            print(f"[PATCHER_REVALIDATE_FAILED] trainer={trainer_id} status=network")
        except Exception:
            # 비-RequestException 예외 원문에 URL·비밀키가 포함될 수 있어 status=0으로만 기록한다.
            print(f"[PATCHER_REVALIDATE_FAILED] trainer={trainer_id} status=0")
    if not revalidated:
        if db is None:
            return False
        try:
            result = db.rpc("refresh_patcher_index_and_enqueue", {"p_trainer_id": trainer_id}).execute()
            if (
                result is not None
                and not getattr(result, "error", None)
                and type(getattr(result, "data", None)) is int
                and result.data >= 0
            ):
                print(f"[PATCHER_REVALIDATE_FALLBACK_ENQUEUED] trainer={trainer_id}")
                revalidated = True
            else:
                print(f"[PATCHER_REVALIDATE_FALLBACK_FAILED] trainer={trainer_id}")
                return False
        except Exception:
            print(f"[PATCHER_REVALIDATE_FALLBACK_FAILED] trainer={trainer_id}")
            return False
    if notify_indexnow:
        indexnow_notifier = globals().get("notify_indexnow_for_trainer")
        if callable(indexnow_notifier):
            try:
                indexnow_notifier(trainer_id, db=db)
            except Exception:
                pass
    return True

# Dictionary of common trainer translations for cost-free instant translation mapping
COMMON_TRANSLATIONS = {
    "infinite health": "무한 체력",
    "infinite hp": "무한 체력",
    "infinite stamina": "무한 스태미나",
    "infinite items/ammo": "무한 아이템/탄약",
    "items won't decrease": "아이템 감소 방지",
    "healing items no cooldown": "회복 아이템 쿨타임 제거",
    "grenades no cooldown": "수류탄 쿨타임 제거",
    "no reload": "재장전 없음",
    "super accuracy": "초정밀 사격",
    "no recoil": "반동 없음",
    "one hit kill": "원샷원킬",
    "damage multiplier": "데미지 배율 설정",
    "defense multiplier": "방어력 배율 설정",
    "stealth mode": "은신 모드",
    "edit money": "보유 돈 편집",
    "infinite xp": "무한 경험치",
    "xp multiplier": "경험치 획득 배율",
    "infinite street cred": "무한 길거리 평판",
    "street cred multiplier": "길거리 평판 배율",
    "max skill xp/progression": "스킬 레벨 최대화 (진행도)",
    "skill xp multiplier": "스킬 경험치 배율",
    "edit attribute points": "특성 포인트 편집",
    "edit perk points": "특전 포인트 편집",
    "edit relic points": "릴릭 포인트 편집",
    "ignore cyberware capacity": "사이버웨어 용량 제한 무시",
    "set game speed": "게임 속도 조절",
    "infinite ram": "무한 RAM",
    "freeze breach protocol timer": "침투 프로토콜 타이머 고정",
    "infinite components": "무한 제작 부품",
    "infinite quickhack components": "무한 퀵핵 부품",
    "edit max carrying weight": "최대 휴대 용량 편집",
    "set movement speed": "이동 속도 설정",
    "super jump": "슈퍼 점프",
    "infinite double jumps": "무한 이단 점프",
    "edit player level": "플레이어 레벨 편집",
    "edit street cred level": "길거리 평판 레벨 편집",
    "freeze daytime": "시간 흐름 고정",
    "daytime +1 hour": "시간 1시간 전진",
    "god mode/ignore hits": "갓 모드/피격 무시",
    "infinite fp": "무한 FP",
    "zero weight": "무게 제로",
    "infinite item usage": "무한 아이템 사용",
    "100% drop rate": "드롭율 100%",
    "immune to all negative status": "모든 디버프 면역",
    "super damage/one hit kill": "슈퍼 데미지/원샷원킬",
    "infinite horse hp": "무한 탈것 HP",
    "edit runes": "룬 편집",
    "runes multiplier": "룬 획득 배율",
    "won't lose runes when player dies": "사망 시 룬 분실 방지",
    "enable fly mode": "비행 모드 활성화",
    "fly up": "비행 상승",
    "fly down": "비행 하강",
    "freeze enemies position": "적 위치 고정",
    "edit level": "레벨 에디트",
    "edit vigor": "생명력 에디트",
    "edit mind": "정신력 에디트",
    "edit endurance": "지구력 에디트",
    "edit strength": "근력 에디트",
    "edit dexterity": "기량 에디트",
    "edit intelligence": "지력 에디트",
    "edit faith": "신앙 에디트",
    "edit arcane": "신비 에디트",
    "edit max hp": "최대 HP 에디트",
    "edit max fp": "최대 FP 에디트",
    "edit max stamina": "최대 스태미나 에디트",
    "edit player stats": "스탯 에디터",
    "check for updates": "업데이트 확인"
}

# List of allowed abbreviations/words that do NOT indicate a translation leak in explanations
ALLOWED_WORDS = {
    'num', 'ctrl', 'alt', 'shift', 'pageup', 'pagedown', 'insert', 'delete', 'home', 'end',
    'hp', 'mp', 'sp', 'bp', 'xp', 'ap', 'jp', 'eac', 'id', 'ad', 'spa', 'fling', 'edit',
    'gta', 'cpu', 'gpu', 'ram', 'hud', 'fps', 'ok', 'vs', 'ii', 'iii', 'iv', 'v', 'vi'
}

def has_english_leak(text: str) -> bool:
    if not text:
        return False
    # Extract all English alphabetical words of length 3 or more
    words = re.findall(r'[a-zA-Z]{3,}', text.lower())
    for word in words:
        if word not in ALLOWED_WORDS:
            return True # English leak detected!
    return False

# Dynamic in-memory dictionary loaded from database
db_dictionary_ko = {}
db_dictionary_ja = {}

def save_new_translations_to_dictionary(original_line: str, translated_line: str, language_code: str, db: Client):
    """승인 검증을 거친 옵션의 주석 제외 라벨만 공통 사전에 학습한다."""
    try:
        parts_orig = parse_option_line(original_line.strip())
        parts_trans = parse_option_line(translated_line.strip())
        if parts_orig and parts_trans:
            if parts_orig[:2] != parts_trans[:2]:
                return
            eng_label = parts_orig[2].split('**', 1)[0].strip()
            trans_label = parts_trans[2].split('**', 1)[0].strip()
            if not is_valid_option_label(eng_label) or not is_valid_option_label(trans_label) or is_untranslated_option_label(eng_label, trans_label):
                return
                
            column_name = {
                'ko': 'korean_translation',
                'ja': 'translated_ja',
                'de': 'translated_de',
                'es': 'translated_es'
            }.get(language_code)
            
            if not column_name:
                return
                
            db.table('common_dictionary').upsert({
                'english_term': eng_label,
                column_name: trans_label
            }, on_conflict='english_term').execute()
            print(f"[dictionary-learned] locale={language_code}")
    except Exception as e:
        # Silently fail if table doesn't exist or duplicate key error occurs
        pass


def learn_approved_option_labels(original_text: str, translated_text: str,
                                 language_code: str, db: Client):
    """저장까지 승인된 블록의 옵션만 사전에 반영하고 헤더는 학습하지 않는다."""
    for source, target in zip(parse_options(original_text), parse_options(translated_text)):
        source_line = "".join(source)
        target_line = "".join(target)
        save_new_translations_to_dictionary(source_line, target_line, language_code, db)

def _build_llm_prompt(lines_to_translate, language, example_translation, extra_prompt=""):
    """중복 원문 줄이 합쳐지지 않도록 인덱스 키 기반 프롬프트를 만든다."""
    lines_object = {f"line_{idx}": line for idx, line in enumerate(lines_to_translate)}
    return f"""
You are a professional game localization expert.
Translate the following game trainer cheat options into natural, standard {language} used by gamers.

CRITICAL RULES:
1. KEEP the exact hotkey prefix (e.g. "Num 1 -", "Ctrl+Num 1 -", "Alt+Num 1 -") unchanged if present.
2. Translate EVERY description label and any note texts into {language} (e.g. Translate "Infinite HP" to "{example_translation}"). NEVER leave any option label identical to the English source text — even for short game terms, loanwords, or cognates in German/Spanish, always localize the wording into {language} (for example, append or localize the descriptive noun or translate idioms cleanly).
3. Keep each translation concise and within the original line length whenever possible so it fits fixed-length binary buffers without truncation.
4. Preserve "**" note separators and any literal "\\n" escape sequences (keep them as literal backslash + n characters, never emit actual line breaks) if present, and never leave the main label before "**" untranslated.
5. Return strictly one JSON object. Every input key ("line_0", "line_1", etc.) must occur exactly once in the output and map to its translated string. Do not add, omit, rename, or reorder keys.

Input to translate:
{json.dumps(lines_object, ensure_ascii=False, indent=2)}
{extra_prompt}
"""


def _parse_indexed_translations(text_response, expected_count):
    """줄 위치를 보존하는 LLM 응답을 파싱하고 엄격히 검증한다."""
    def reject_duplicate_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"LLM 응답에 중복 키가 있습니다: {key}")
            result[key] = value
        return result

    parsed = json.loads(text_response, object_pairs_hook=reject_duplicate_keys)
    if not isinstance(parsed, dict):
        raise ValueError("LLM 응답은 JSON 객체여야 합니다")

    expected_keys = {f"line_{idx}" for idx in range(expected_count)}
    actual_keys = set(parsed.keys())
    if actual_keys != expected_keys:
        missing = sorted(expected_keys - actual_keys)
        unexpected = sorted(actual_keys - expected_keys)
        raise ValueError(f"LLM 응답 키가 일치하지 않습니다 (누락={missing}, 추가={unexpected})")

    translations = []
    for idx in range(expected_count):
        value = parsed[f"line_{idx}"]
        if not isinstance(value, str) or not value:
            raise ValueError(f"LLM 응답의 line_{idx} 번역값이 올바르지 않습니다")
        translations.append(value)
    return translations


def _call_gemini(lines_to_translate, prompt, _temperature):
    if not GEMINI_API_KEY:
        raise RuntimeError("Gemini API 환경 변수가 설정되지 않았습니다")
    print("[*] Gemini API에 일괄 번역을 요청합니다...")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"}
    }
    res = requests.post(url, json=payload, timeout=45)
    if res.status_code in (403, 429):
        raise TranslationQuotaError(
            reason_code="PROVIDER_HTTP_QUOTA", status_code=res.status_code,
        )
    if res.status_code != 200:
        raise TranslationProviderError(res.status_code)
    try:
        text_response = res.json()["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise RuntimeError("Gemini API 응답 형식이 올바르지 않습니다") from exc
    return _parse_indexed_translations(text_response, len(lines_to_translate))


def _call_openai(lines_to_translate, prompt, temperature):
    if not OPENAI_API_KEY:
        raise RuntimeError("OpenAI API 환경 변수가 설정되지 않았습니다")
    print("[*] OpenAI API(gpt-4.1-mini)에 일괄 번역을 요청합니다...")
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"}
    payload = {
        "model": "gpt-4.1-mini",
        "messages": [
            {"role": "system", "content": "You are a helpful game localization assistant."},
            {"role": "user", "content": prompt}
        ],
        "temperature": temperature,
        "response_format": {"type": "json_object"}
    }
    res = requests.post("https://api.openai.com/v1/chat/completions", headers=headers, json=payload, timeout=45)
    if res.status_code in (403, 429):
        raise TranslationQuotaError(
            reason_code="PROVIDER_HTTP_QUOTA", status_code=res.status_code,
        )
    if res.status_code != 200:
        raise TranslationProviderError(res.status_code)
    text_response = res.json()["choices"][0]["message"]["content"]
    return _parse_indexed_translations(text_response, len(lines_to_translate))


def openai_automation_fallback_available():
    """월 예산 저장소 없이 GPT 보조 경로의 활성화 설정과 API 키만 확인한다."""
    return bool(
        OPENAI_AUTOMATION_FALLBACK_ENABLED
        and OPENAI_API_KEY
    )


def _call_openai_fallback(lines_to_translate, prompt, temperature):
    """활성화된 GPT 보조 경로를 내부 누적 비용 상한 없이 호출한다."""
    if not openai_automation_fallback_available():
        raise RuntimeError("OpenAI 보조 번역이 비활성화되었거나 API 키가 없습니다")
    return _call_openai(lines_to_translate, prompt, temperature)

def _call_azure(lines_to_translate, _prompt, _temperature):
    """Azure Translator F0 기본 경로. 항목 25개·유니코드 5000자 이내 배치만 호출한다."""
    if not AZURE_TRANSLATOR_KEY or not AZURE_TRANSLATOR_REGION:
        raise RuntimeError("Azure Translator 환경 변수가 설정되지 않았습니다")
    if len(lines_to_translate) > 25 or sum(len(line) for line in lines_to_translate) > 5000:
        raise RuntimeError("Azure Translator 배치 제한을 초과했습니다")
    headers = {"Content-Type": "application/json", "Ocp-Apim-Subscription-Key": AZURE_TRANSLATOR_KEY, "Ocp-Apim-Subscription-Region": AZURE_TRANSLATOR_REGION}
    for attempt in range(3):
        if "German" in _prompt:
            target_language = "de"
        elif "Spanish" in _prompt:
            target_language = "es"
        elif "Japanese" in _prompt:
            target_language = "ja"
        else:
            target_language = "ko"
        res = requests.post(f"{AZURE_TRANSLATOR_ENDPOINT}/translate?api-version=3.0&from=en&to={target_language}", headers=headers, json=[{"Text": line} for line in lines_to_translate], timeout=30)
        if res.status_code in (403, 429):
            raise TranslationQuotaError(
                reason_code="PROVIDER_HTTP_QUOTA", status_code=res.status_code,
            )
        if res.status_code >= 500 and attempt < 2:
            time.sleep(attempt + 1)
            continue
        if res.status_code != 200:
            raise TranslationProviderError(res.status_code)
        rows = res.json()
        if not isinstance(rows, list) or len(rows) != len(lines_to_translate):
            actual = len(rows) if isinstance(rows, list) else "invalid"
            raise RuntimeError(
                f"Azure Translator 응답 수 불일치: expected={len(lines_to_translate)} actual={actual}"
            )
        return [row["translations"][0]["text"] for row in rows]
    raise RuntimeError("Azure Translator 요청 실패")


def _chunk_translation_items(items, max_items=25, max_chars=5000):
    """항목 수와 총 문자 수 제한을 모두 지키는 번역 청크를 만든다."""
    chunks, current, current_chars = [], [], 0
    for item in items:
        if len(item) > max_chars:
            raise RuntimeError(f"번역 항목 문자 제한 초과: chars={len(item)}")
        if current and (len(current) >= max_items or current_chars + len(item) > max_chars):
            chunks.append(current)
            current, current_chars = [], 0
        current.append(item)
        current_chars += len(item)
    if current:
        chunks.append(current)
    return chunks


def _normalize_literal_newlines_for_source(source: str, translated: str) -> str:
    """원문이 리터럴 \\n 이스케이프만 포함할 때 번역문의 실제 개행을 리터럴 \\n으로 복원한다."""
    if not isinstance(source, str) or not isinstance(translated, str):
        return translated
    if "\\n" in source and "\n" not in source and "\r" not in source:
        return translated.replace("\r\n", "\\n").replace("\r", "\\n").replace("\n", "\\n")
    return translated


def _translate_via_llm_with_fallback(lines_to_translate, language, example_translation, providers):
    """기본 번역기 1회 후 실패할 때만 보조 번역기 1회를 실행한다."""
    global last_llm_provider, _GEMINI_QUOTA_EXHAUSTED_IN_RUN, _GEMINI_QUOTA_CIRCUIT_LOGGED
    if not lines_to_translate:
        return []
    if not providers:
        raise RuntimeError("사용 가능한 자동 번역 제공자가 없습니다")
    chunks = _chunk_translation_items(lines_to_translate)
    if len(chunks) > 1:
        translated = []
        for chunk in chunks:
            translated.extend(
                _translate_via_llm_with_fallback(
                    chunk, language, example_translation, providers
                )
            )
        return translated

    lang_code = {
        "Korean": "ko",
        "Japanese": "ja",
        "German": "de",
        "Spanish": "es",
    }.get(language)

    normalizer = globals().get("_normalize_literal_newlines_for_source")
    if not callable(normalizer):
        def normalizer(source, translated):
            if (
                isinstance(source, str)
                and isinstance(translated, str)
                and "\\n" in source
                and "\n" not in source
                and "\r" not in source
            ):
                return translated.replace("\r\n", "\\n").replace("\r", "\\n").replace("\n", "\\n")
            return translated

    def _invalid_indices(sources, targets):
        return [
            idx for idx, (source, target) in enumerate(zip(sources, targets))
            if not isinstance(target, str)
            or not target.strip()
            or not is_valid_option_label(target)
            or is_untranslated_option_label(source, target, language_code=lang_code)
        ]

    has_openai_fallback = any(name == "OpenAI Paid Fallback" for name, _ in providers)
    last_error = None
    correction_hint = ""
    for provider_idx, (provider_name, provider) in enumerate(providers):
        if (
            provider_name == "Gemini"
            and globals().get("_GEMINI_QUOTA_EXHAUSTED_IN_RUN", False)
            and has_openai_fallback
        ):
            if not globals().get("_GEMINI_QUOTA_CIRCUIT_LOGGED", False):
                _GEMINI_QUOTA_CIRCUIT_LOGGED = True
                print("[GEMINI_QUOTA_CIRCUIT_OPEN]")
            continue
        try:
            prompt = (
                _build_llm_prompt(lines_to_translate, language, example_translation, correction_hint)
                if correction_hint
                else _build_llm_prompt(lines_to_translate, language, example_translation)
            )
            result = provider(lines_to_translate, prompt, 0.7)
            if len(result) != len(lines_to_translate):
                raise ValueError("번역 결과의 옵션 이름이 원문과 동일하거나 응답 수가 다름")
            result = [normalizer(src, dst) for src, dst in zip(lines_to_translate, result)]
            bad_indices = _invalid_indices(lines_to_translate, result)
            # 일부 줄만 미번역·형식 오류로 실패한 경우(또는 마지막 공급자) 전체 40줄을
            # 바로 영구 실패 처리하지 않고 문제 줄만 한 번 집중 재번역한다.
            if bad_indices and (len(bad_indices) < len(lines_to_translate) or provider_idx == len(providers) - 1):
                retry_lines = [lines_to_translate[idx] for idx in bad_indices]
                retry_extra = (
                    f"\nIMPORTANT CORRECTION: The previous translation left these items identical to English or invalid. "
                    f"Translate EVERY item below into distinct, concise {language} text (never copy English verbatim)."
                )
                retry_prompt = _build_llm_prompt(retry_lines, language, example_translation, retry_extra)
                retry_result = provider(retry_lines, retry_prompt, 0.3)
                if len(retry_result) == len(retry_lines):
                    retry_result = [normalizer(src, dst) for src, dst in zip(retry_lines, retry_result)]
                    patched = list(result)
                    for idx, replacement in zip(bad_indices, retry_result):
                        patched[idx] = replacement
                    result = patched
                    bad_indices = _invalid_indices(lines_to_translate, result)
            if bad_indices:
                correction_hint = (
                    f"\nIMPORTANT CORRECTION: Ensure EVERY option label is translated into distinct, concise {language} "
                    f"text (never leave any label identical to English or empty)."
                )
                raise ValueError("번역 결과의 옵션 이름이 원문과 동일하거나 응답 수가 다름")
            last_llm_provider = provider_name
            return result
        except Exception as exc:
            # 타입·HTTP 상태를 보존하되 공급자 응답과 요청 URL은 출력하지 않는다.
            _state, failure_code, _delay = retry_failure_policy(exc)
            raw_status = getattr(exc, "status_code", None)
            status = raw_status if type(raw_status) is int and 100 <= raw_status <= 599 else None
            raw_reason = getattr(exc, "reason_code", None)
            quota_reasons = {
                "UNKNOWN", "RUN_REQUEST_CAP", "RUN_CHAR_CAP", "MONTHLY_CONFIG_MISSING",
                "MONTHLY_CONFIG_REJECTED", "MONTHLY_RESERVE_FAILED",
                "MONTHLY_QUOTA_EXHAUSTED", "MONTHLY_FINALIZE_FAILED", "PROVIDER_HTTP_QUOTA",
            }
            quota_reason = raw_reason if isinstance(exc, TranslationQuotaError) and raw_reason in quota_reasons else None
            provider_code = {"Gemini": "GEMINI", "OpenAI Paid Fallback": "OPENAI_FALLBACK",
                             "OpenAI Paid": "OPENAI", "Azure": "AZURE"}.get(provider_name, "UNKNOWN")
            detail = f" quota_reason={quota_reason}" if quota_reason else ""
            print(f"[TRANSLATION_PROVIDER_FAILED] provider={provider_code} code={failure_code}{detail} status={status or 0}")
            if isinstance(exc, TranslationQuotaError):
                # Gemini 공급자 quota는 실행 단위 회로차단기를 열고 GPT 보조 번역을 시도한다.
                # 다른 공급자의 quota는 중단하여 기존 재시도 큐의 대기 정책으로 처리한다.
                # 외부 응답 내용은 로그에 기록하지 않는다.
                if provider_name == "Gemini":
                    _GEMINI_QUOTA_EXHAUSTED_IN_RUN = True
                else:
                    raise
            last_error = exc

    # 보조 경로가 없거나 모든 공급자가 실패해도 quota·일시 장애를 영구 실패로
    # 바꾸지 않는다. 알 수 없는 예외 본문은 상위 traceback에도 전달하지 않는다.
    if isinstance(last_error, (TranslationQuotaError, TranslationProviderError, requests.Timeout, requests.ConnectionError)):
        raise last_error
    raise RuntimeError("TRANSLATION_PERMANENT") from None


def _split_option_for_translation(line):
    """옵션 줄을 원본 단축키·구분자와 번역 대상 label로 분리한다."""
    parts = parse_option_line(line)
    if not parts:
        return None
    prefix, delimiter, label = parts
    return prefix + delimiter, label


def reconcile_option_count(parsed_count: int, option_count: int, db_option_count=None):
    """FLiNG 제목 표기(Plus N)와 실제 EXE 파싱 옵션 수 차이를 안전 범위 내에서 보정한다.

    실제 옵션이 표기보다 적으면(절단·부분 읽기) 엄격히 거절하고,
    표기보다 1~2개 많거나 기존 DB 트레이너의 option_count와 정확히 일치할 때만 허용한다.
    """
    if type(parsed_count) is not int or type(option_count) is not int:
        return None
    if option_count <= 0 or parsed_count <= 0:
        return None
    if parsed_count == option_count:
        return option_count
    if parsed_count > option_count and parsed_count - option_count <= 2:
        return parsed_count
    if type(db_option_count) is int and db_option_count > 0 and parsed_count == db_option_count:
        return parsed_count
    return None


def source_block_completeness(original_text: str, option_count: int, diagnostic=None, db_option_count=None):
    """단일 패치 슬롯에 표기된 전체 옵션이 있고 후보 파싱 누락이 없는지 검사한다."""
    parsed_count = len(parse_options(original_text))
    has_unparsed = any(
        is_option_candidate(line) and parse_option_line(line) is None
        for line in original_text.replace('\r\n', '\n').split('\n')
    )
    reconciler = globals().get("reconcile_option_count")
    if callable(reconciler):
        reconciled_count = reconciler(parsed_count, option_count, db_option_count)
    else:
        reconciled_count = (
            parsed_count
            if type(option_count) is int and option_count > 0 and parsed_count > 0 and (
                parsed_count == option_count
                or (parsed_count > option_count and parsed_count - option_count <= 2)
                or (type(db_option_count) is int and db_option_count > 0 and parsed_count == db_option_count)
            )
            else None
        )
    count_acceptable = reconciled_count is not None
    complete = (option_count > 0 and count_acceptable and not has_unparsed
                and option_text_is_publishable(original_text))
    if diagnostic is not None and not complete:
        # 중첩 실패는 기대 수량 미확정, 수량 차이, 파싱 누락, 품질 순으로 보고한다.
        reason = ("EXPECTED_COUNT_UNKNOWN" if option_count <= 0 else
                  "COUNT_MISMATCH" if not count_acceptable else
                  "UNPARSED_OPTION" if has_unparsed else "SOURCE_QUALITY_FAILED")
        diagnostic.update(
            reason=reason,
            expected=option_count if type(option_count) is int and 0 < option_count <= 1_000_000 else None,
            actual=parsed_count if 0 <= parsed_count <= 1_000_000 else None,
        )
    return complete, parsed_count


def translation_providers(prefer_openai_fallback=False):
    """선택된 기본 번역기와 Gemini 실패 시 1회만 쓸 GPT 보조 번역기를 결정한다."""
    if TRANSLATION_PROVIDER == "gemini":
        if prefer_openai_fallback:
            return [("OpenAI Paid Fallback", _call_openai_fallback)] if openai_automation_fallback_available() else []
        providers = [("Gemini", _call_gemini)]
        if openai_automation_fallback_available():
            providers.append(("OpenAI Paid Fallback", _call_openai_fallback))
        return providers
    if TRANSLATION_PROVIDER == "azure":
        return [("Azure", _call_azure)]
    return [("OpenAI Paid", _call_openai)]


def translate_via_llm(lines_to_translate, prefer_openai_fallback=False):
    providers = translation_providers(prefer_openai_fallback)
    return _translate_via_llm_with_fallback(lines_to_translate, "Korean", "무한 체력", providers)

def translate_via_llm_de(lines_to_translate, prefer_openai_fallback=False):
    providers = translation_providers(prefer_openai_fallback)
    return _translate_via_llm_with_fallback(lines_to_translate, "German", "Unendliche Gesundheit", providers)

def translate_via_llm_es(lines_to_translate, prefer_openai_fallback=False):
    providers = translation_providers(prefer_openai_fallback)
    return _translate_via_llm_with_fallback(lines_to_translate, "Spanish", "Salud Infinita", providers)

def _utf16_code_units(text: str) -> int:
    """UTF-16LE 바이너리 슬롯과 동일한 코드 유닛 수를 반환한다."""
    return len(text.encode("utf-16-le")) // 2


def _truncate_utf16_units(text: str, max_units: int) -> str:
    """UTF-16 코드 유닛 상한을 넘지 않도록 문자 경계에서 안전하게 자른다."""
    if max_units <= 0:
        return ""
    if _utf16_code_units(text) <= max_units:
        return text
    out = []
    used = 0
    for ch in text:
        units = _utf16_code_units(ch)
        if used + units > max_units:
            break
        out.append(ch)
        used += units
    return "".join(out)


def _fit_translated_line(original_line: str, translated_line: str, prefix: str = "") -> str:
    """단축키 접두부를 보존한 채 UTF-16LE 코드 유닛 길이로 번역 줄을 맞춘다."""
    orig_units = _utf16_code_units(original_line)
    if not prefix:
        fitted = _truncate_utf16_units(translated_line, orig_units)
        pad = orig_units - _utf16_code_units(fitted)
        return fitted + (" " * pad) if pad > 0 else fitted

    prefix_units = _utf16_code_units(prefix)
    label_budget = orig_units - prefix_units
    raw_label = translated_line[len(prefix):] if translated_line.startswith(prefix) else translated_line
    cleaned_label = raw_label.strip()
    if label_budget <= 0:
        # 단축키 접두부는 어떤 경우에도 잘라내지 않는다.
        return prefix + cleaned_label
    if _utf16_code_units(cleaned_label) > label_budget:
        # 주석(**)이 붙어 넘칠 때는 본문 라벨을 우선 보존해 빈 라벨이나 주석-only 라벨을 막는다.
        main_label = cleaned_label.split("**", 1)[0].strip()
        candidate = main_label if main_label else cleaned_label
        fitted_label = _truncate_utf16_units(candidate, label_budget).rstrip()
        if not fitted_label:
            fitted_label = _truncate_utf16_units(cleaned_label, label_budget).rstrip()
    else:
        fitted_label = cleaned_label
    fitted = prefix + fitted_label
    pad = orig_units - _utf16_code_units(fitted)
    return fitted + (" " * pad) if pad > 0 else fitted


def process_translation_block_de(text: str, db: Client, prefer_openai_fallback=False) -> str:
    lines = text.split("\n")
    dict_results = []
    lines_needing_llm = []
    for line in lines:
        if not line or line.strip() == "":
            dict_results.append(line)
            continue
        parts = _split_option_for_translation(line)
        if parts is None:
            dict_results.append(line)
        else:
            dict_results.append(None)
            lines_needing_llm.append(parts[1])
            
    llm_results = translate_via_llm_de(lines_needing_llm, prefer_openai_fallback) if lines_needing_llm else []
    translated_lines = []
    llm_index = 0
    for idx, line in enumerate(lines):
        if not line or line.strip() == "":
            translated_lines.append(line)
            continue
        parts = _split_option_for_translation(line)
        trans_line = dict_results[idx]
        if trans_line is None:
            if parts is None or llm_index >= len(llm_results):
                raise RuntimeError("번역 결과와 옵션 줄의 대응 관계가 손상됨")
            trans_line = parts[0] + llm_results[llm_index]
            llm_index += 1
        translated_lines.append(_fit_translated_line(line, trans_line, prefix=parts[0] if parts else ""))
    return "\n".join(translated_lines)

def process_translation_block_es(text: str, db: Client, prefer_openai_fallback=False) -> str:
    lines = text.split("\n")
    dict_results = []
    lines_needing_llm = []
    for line in lines:
        if not line or line.strip() == "":
            dict_results.append(line)
            continue
        parts = _split_option_for_translation(line)
        if parts is None:
            dict_results.append(line)
        else:
            dict_results.append(None)
            lines_needing_llm.append(parts[1])
            
    llm_results = translate_via_llm_es(lines_needing_llm, prefer_openai_fallback) if lines_needing_llm else []
    translated_lines = []
    llm_index = 0
    for idx, line in enumerate(lines):
        if not line or line.strip() == "":
            translated_lines.append(line)
            continue
        parts = _split_option_for_translation(line)
        trans_line = dict_results[idx]
        if trans_line is None:
            if parts is None or llm_index >= len(llm_results):
                raise RuntimeError("번역 결과와 옵션 줄의 대응 관계가 손상됨")
            trans_line = parts[0] + llm_results[llm_index]
            llm_index += 1
        translated_lines.append(_fit_translated_line(line, trans_line, prefix=parts[0] if parts else ""))
    return "\n".join(translated_lines)

def translate_line(line: str):
    """Attempts dictionary translation for a single line. Returns None if it needs LLM translation."""
    parts = parse_option_line(line)
    if not parts:
        return line
    hotkey, delimiter, label = parts
    notes = ""
    
    label_lower = label.lower().replace("'", "").strip()
    
    # Check dynamic database dictionary first, then fallback to local static dict
    translated_label = None
    if label_lower in COMMON_TRANSLATIONS:
        candidate = COMMON_TRANSLATIONS[label_lower]
        if is_valid_option_label(candidate) and not is_untranslated_option_label(label, candidate):
            translated_label = candidate
        
    if translated_label is not None:
        # Force LLM translation if there is an english leak in the details/notes
        if notes and has_english_leak(notes):
            return None
            
        # Simple notes translation lookup
        translated_notes = ""
        if notes:
            notes_lower = notes.lower()
            if "takes effect" in notes_lower:
                translated_notes = " **효과 적용 시 수치가 갱신됩니다."
            elif "activate before" in notes_lower:
                translated_notes = " **사용하기 전에 활성화하십시오."
            else:
                translated_notes = notes
                
        return f"{hotkey}{delimiter}{translated_label}{translated_notes}"
    
    # Return None to indicate it requires LLM translation
    return None

def process_translation_block(text: str, db: Client, prefer_openai_fallback=False) -> str:
    """Splits a multi-line options string, translates each line (Dictionary + LLM Fallback), and pads with spaces."""
    lines = text.split("\n")
    dict_results = []
    lines_needing_llm = []

    # First Pass: Translate using dictionary. Track unmapped lines.
    for line in lines:
        if not line or line.strip() == "":
            dict_results.append(line)
            continue
            
        trans_line = translate_line(line)
        if trans_line is not None:
            dict_results.append(trans_line)
        else:
            parts = _split_option_for_translation(line)
            if parts is None:
                dict_results.append(line)
            else:
                dict_results.append(None) # Marker for LLM translate
                lines_needing_llm.append(parts[1])

    # Second Pass: Perform batch LLM translation if keys are set
    llm_results = []
    if lines_needing_llm:
        llm_results = translate_via_llm(lines_needing_llm, prefer_openai_fallback)

    # Third Pass: Assemble and apply Space Padding to synchronize lengths
    translated_lines = []
    llm_index = 0
    for idx, line in enumerate(lines):
        if not line or line.strip() == "":
            translated_lines.append(line)
            continue
            
        parts = _split_option_for_translation(line)
        # Get translation from first pass or fallback to LLM / original
        trans_line = dict_results[idx]
        if trans_line is None:
            # 인덱스 기반 결과이므로 같은 영문 줄도 서로 다른 위치로 보존한다.
            if parts is None or llm_index >= len(llm_results):
                raise RuntimeError("번역 결과와 옵션 줄의 대응 관계가 손상됨")
            trans_line = parts[0] + llm_results[llm_index]
            llm_index += 1

        translated_lines.append(_fit_translated_line(line, trans_line, prefix=parts[0] if parts else ""))
        
    return "\n".join(translated_lines)

def translate_line_ja(line: str):
    """Attempts Japanese dictionary translation for a single line. Returns None if it needs LLM translation."""
    parts = parse_option_line(line)
    if not parts:
        return line
    hotkey, delimiter, label = parts
    notes = ""
    
    label_lower = label.lower().replace("'", "").strip()
    
    translated_label = None
    if label_lower in db_dictionary_ja:
        candidate = db_dictionary_ja[label_lower]
        if is_valid_option_label(candidate) and not is_untranslated_option_label(label, candidate):
            translated_label = candidate
        
    if translated_label is not None:
        # Force LLM translation if there is an english leak in the details/notes for Japanese
        if notes and has_english_leak(notes):
            return None
            
        translated_notes = ""
        if notes:
            notes_lower = notes.lower()
            if "takes effect" in notes_lower:
                translated_notes = " **効果適用時に反映"
            elif "activate before" in notes_lower:
                translated_notes = " **使用前有効化"
            else:
                translated_notes = notes
                
        return f"{hotkey}{delimiter}{translated_label}{translated_notes}"
    
    return None

def _translate_via_llm_ja_legacy(lines_to_translate):
    """기존 일본어 일괄 번역 방식이다. 호환성 보존용이며 현재 호출하지 않는다."""
    if not lines_to_translate:
        return {}

    prompt = f"""
    You are a professional game localization expert.
    Translate the following list of game trainer cheat options into natural, standard Japanese used by Japanese gamers.
    
    CRITICAL RULES:
    1. KEEP the exact hotkey prefix (e.g. "Num 1 -", "Ctrl+Num 1 -", "Alt+Num 1 -") unchanged.
    2. Translate only the description label and any note texts (e.g. Translate "Infinite HP" to "体力無限" or "無限体力").
    3. Return your output strictly as a JSON object with a single key "translations" containing an array of translated strings in the EXACT same order.
    
    List to translate:
    {json.dumps(lines_to_translate, ensure_ascii=False)}
    """

    if OPENAI_API_KEY:
        try:
            print("[*] OpenAI API(gpt-4.1-mini)에 일본어 일괄 번역을 요청합니다...")
            url = "https://api.openai.com/v1/chat/completions"
            headers = {
                "Authorization": f"Bearer {OPENAI_API_KEY}",
                "Content-Type": "application/json"
            }
            payload = {
                "model": "gpt-4.1-mini",
                "messages": [
                    {"role": "system", "content": "You are a helpful localization assistant."},
                    {"role": "user", "content": prompt}
                ],
                "response_format": {"type": "json_object"}
            }
            res = requests.post(url, headers=headers, json=payload, timeout=60)
            if res.status_code == 200:
                res_data = res.json()
                text_response = res_data["choices"][0]["message"]["content"]
                translated_array = json.loads(text_response).get("translations", [])
                if len(translated_array) == len(lines_to_translate):
                    return dict(zip(lines_to_translate, translated_array))
        except Exception as e:
            print("[LEGACY_TRANSLATION_FAILED] code=PROVIDER_EXCEPTION")

    return {}

def translate_via_llm_ja(lines_to_translate, prefer_openai_fallback=False):
    """모든 원문 줄의 위치를 보존하면서 일본어로 번역한다."""
    providers = translation_providers(prefer_openai_fallback)
    return _translate_via_llm_with_fallback(lines_to_translate, "Japanese", "無限体力", providers)

def process_translation_block_ja(text: str, db: Client, prefer_openai_fallback=False) -> str:
    """Splits a multi-line options string, translates each line to Japanese (Dictionary + LLM Fallback), and pads with spaces."""
    lines = text.split("\n")
    dict_results = []
    lines_needing_llm = []

    for line in lines:
        if not line or line.strip() == "":
            dict_results.append(line)
            continue
            
        trans_line = translate_line_ja(line)
        if trans_line is not None:
            dict_results.append(trans_line)
        else:
            parts = _split_option_for_translation(line)
            if parts is None:
                dict_results.append(line)
            else:
                dict_results.append(None)
                lines_needing_llm.append(parts[1])

    llm_results = []
    if lines_needing_llm:
        llm_results = translate_via_llm_ja(lines_needing_llm, prefer_openai_fallback)

    translated_lines = []
    llm_index = 0
    for idx, line in enumerate(lines):
        if not line or line.strip() == "":
            translated_lines.append(line)
            continue
            
        parts = _split_option_for_translation(line)
        trans_line = dict_results[idx]
        if trans_line is None:
            if parts is None or llm_index >= len(llm_results):
                raise RuntimeError("번역 결과와 옵션 줄의 대응 관계가 손상됨")
            trans_line = parts[0] + llm_results[llm_index]
            llm_index += 1

        translated_lines.append(_fit_translated_line(line, trans_line, prefix=parts[0] if parts else ""))
        
    return "\n".join(translated_lines)

def parse_pe_binary(exe_bytes: bytes):
    """Parses PE header to verify safety and extract .text section boundaries."""
    try:
        pe = pefile.PE(data=exe_bytes)
        text_section = None
        for section in pe.sections:
            if b'.text' in section.Name:
                text_section = section
                break
        return text_section
    except Exception as e:
        print("[PE_HEADER_PARSE_FAILED] code=INVALID_EXECUTABLE")
        return None

def _safe_pe_data_ranges(exe_bytes: bytes):
    """PE 원시 섹션 범위를 검증하고 읽기 가능한 비실행 초기화 데이터만 반환한다."""
    if len(exe_bytes) < 64 or exe_bytes[:2] != b'MZ':
        return []
    pe_offset = int.from_bytes(exe_bytes[60:64], 'little')
    if pe_offset < 64 or pe_offset + 24 > len(exe_bytes) or exe_bytes[pe_offset:pe_offset + 4] != b'PE\0\0':
        return []
    section_count = int.from_bytes(exe_bytes[pe_offset + 6:pe_offset + 8], 'little')
    optional_size = int.from_bytes(exe_bytes[pe_offset + 20:pe_offset + 22], 'little')
    optional = pe_offset + 24
    magic = int.from_bytes(exe_bytes[optional:optional + 2], 'little')
    if not 1 <= section_count <= 96 or magic not in (0x10b, 0x20b) or optional_size < (96 if magic == 0x10b else 112):
        return []
    table = optional + optional_size
    table_end = table + section_count * 40
    if table_end > len(exe_bytes):
        return []
    headers_end = int.from_bytes(exe_bytes[optional + 60:optional + 64], 'little')
    if not table_end <= headers_end <= len(exe_bytes):
        return []
    all_ranges, data_ranges = [], []
    for index in range(section_count):
        entry = table + index * 40
        size = int.from_bytes(exe_bytes[entry + 16:entry + 20], 'little')
        start = int.from_bytes(exe_bytes[entry + 20:entry + 24], 'little')
        flags = int.from_bytes(exe_bytes[entry + 36:entry + 40], 'little')
        if not size:
            continue
        end = start + size
        if start < headers_end or end > len(exe_bytes) or any(start < old_end and old_start < end for old_start, old_end in all_ranges):
            return []
        all_ranges.append((start, end))
        if flags & 0x40 and flags & 0x40000000 and not flags & (0x20000000 | 0x20):
            data_ranges.append((start, end))
    return data_ranges


def scan_cheat_string_offset(exe_bytes: bytes):
    """최대 64KiB의 완전한 NUL 종료 슬롯만 비실행 PE 데이터에서 엄격히 읽는다.

    종료자를 제외한 실제 문자열만 용량으로 사용하며 실행·오버레이·잘린 문자열은
    반환하지 않는다. 파일 해시와 기존 승인본 보호는 호출부의 기존 계약을 유지한다.
    """
    for encoding, codec, width, pattern in (
        ('UTF-16LE', 'utf-16-le', 2, b'N\x00u\x00m\x00 \x001\x00'),
        ('ASCII', 'ascii', 1, b'Num 1'),
    ):
        for section_start, section_end in _safe_pe_data_ranges(exe_bytes):
            search_at = section_start
            while search_at < section_end:
                anchor = exe_bytes.find(pattern, search_at, section_end)
                if anchor < 0:
                    break
                search_at = anchor + len(pattern)
                if width == 2 and anchor % 2:
                    continue
                terminator = b'\0' * width
                start = anchor
                minimum = max(section_start, anchor - 65536)
                while start - width >= minimum and exe_bytes[start - width:start] != terminator:
                    start -= width
                if start != section_start and (start - width < minimum or exe_bytes[start - width:start] != terminator):
                    continue
                end = anchor
                limit = min(section_end, start + 65536 + width)
                while end + width <= limit and exe_bytes[end:end + width] != terminator:
                    end += width
                if end + width > limit or exe_bytes[end:end + width] != terminator:
                    continue
                try:
                    original_text = exe_bytes[start:end].decode(codec, errors='strict')
                except UnicodeError:
                    continue
                if not option_text_is_publishable(original_text):
                    continue
                return {
                    'offset_dec': start,
                    'encoding': encoding,
                    'max_char_len': (end - start) // width,
                    'original_text': original_text,
                }
    return None

def fetch_recent_trainers():
    """Scrapes FLiNG home page to detect recently posted/updated trainers."""
    url = "https://flingtrainer.com/"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    
    try:
        response = paced_fling_get(url, headers=headers, timeout=10)
        if response.status_code != 200:
            print(f"[-] Failed to scrape FLiNG index page: {response.status_code}")
            return []
            
        soup = BeautifulSoup(response.text, 'html.parser')
        trainer_posts = []
        
        # Scrape post title links
        for a in soup.select('h2 a'):
            title = a.text.strip()
            link = a['href']
            # Match games like "Cyberpunk 2077 v2.0 Trainer"
            if "trainer" in link:
                slug = normalize_fling_slug(link)
                trainer_posts.append({
                    'title': title,
                    'link': link,
                    'slug': slug
                })
        return trainer_posts
    except Exception as e:
        print("[FLING_FEED_FAILED] code=FETCH_OR_PARSE_EXCEPTION")
        return []


def is_official_fling_trainer_url(source_url):
    """공식 FLiNG trainer 게시물 URL만 발견 큐에 넣는다.

    sitemap은 외부 입력이므로 URL 쿼리, 다른 호스트, `/trainer/` 밖의 경로는
    거부한다. 후속 DB RPC는 이 검증을 다시 수행해야 하지만, 수집기 역시
    허용 목록 밖 URL을 요청하지 않는다.
    """
    try:
        parsed = urlparse((source_url or "").strip())
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed.netloc == "flingtrainer.com"
        and parsed.query == ""
        and parsed.fragment == ""
        and bool(re.fullmatch(r"/trainer/[a-z0-9][a-z0-9-]*/?", parsed.path))
    )


def normalize_discovery_limit(value, default=DISCOVERY_CLAIM_DEFAULT_LIMIT):
    """실행 환경의 발견 처리량을 1~5 사이로 고정한다."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return min(DISCOVERY_CLAIM_MAX_LIMIT, max(1, parsed))


def normalize_fling_sitemap_lastmod(value, *, now=None):
    """Sitemap lastmod를 DB에 안전하게 저장할 수 있는 ISO 시각으로 제한한다.

    원본 사이트의 날짜 메타데이터는 신뢰하지 않는다. 형식이 잘못됐거나 현재보다
    하루 이상 미래인 값은 후보 URL 자체를 버리지 않고 ``None``으로 낮춘다.
    """
    normalized = (value or "").strip()
    if not normalized:
        return None, "missing"
    try:
        parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None, "malformed"

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    if parsed > current_time + timedelta(days=1):
        return None, "future"
    return normalized, "valid"


def parse_fling_post_sitemap(xml_text):
    """공식 post sitemap의 trainer URL과 lastmod만 안정적으로 추출한다."""
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        return []
    namespace = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    candidates = []
    seen_urls = set()
    sanitized_counts = {"malformed": 0, "future": 0}
    for entry in root.findall(f"{namespace}url"):
        loc = (entry.findtext(f"{namespace}loc") or "").strip()
        normalized_url = loc.rstrip("/")
        if not is_official_fling_trainer_url(loc) or normalized_url in seen_urls:
            continue
        seen_urls.add(normalized_url)
        lastmod, status = normalize_fling_sitemap_lastmod(
            entry.findtext(f"{namespace}lastmod")
        )
        if status in sanitized_counts:
            sanitized_counts[status] += 1
        candidates.append({"source_url": normalized_url, "source_lastmod": lastmod})
    if sanitized_counts["malformed"] or sanitized_counts["future"]:
        print(
            "[DISCOVERY_SITEMAP_LASTMOD_SANITIZED] "
            f"malformed={sanitized_counts['malformed']} future={sanitized_counts['future']}"
        )
    return candidates


def fetch_fling_post_sitemap():
    """FLiNG 공식 사이트맵을 pace 규칙을 지켜 가져온다. 실패는 홈 보조 수집으로 넘긴다."""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        response = paced_fling_get(FLING_POST_SITEMAP_URL, headers=headers, timeout=20)
    except requests.RequestException:
        print("[DISCOVERY_SITEMAP_FETCH_FAILED] status=network")
        return None
    if response.status_code != 200:
        print(f"[DISCOVERY_SITEMAP_FETCH_FAILED] status={response.status_code}")
        return None
    candidates = parse_fling_post_sitemap(response.text)
    if not candidates:
        print("[DISCOVERY_SITEMAP_PARSE_FAILED]")
        return None
    print(f"[DISCOVERY_SITEMAP_FOUND] candidates={len(candidates)}")
    return candidates


def upsert_fling_discovery_candidates(db, candidates):
    """검증된 sitemap 후보를 한 번의 DB RPC로 발견 큐에 반영한다."""
    if (not candidates or len(candidates) > DISCOVERY_UPSERT_BATCH_SIZE or any(
        not is_official_fling_trainer_url(candidate.get("source_url"))
        for candidate in candidates
    )):
        print("[DISCOVERY_QUEUE_UPSERT_INVALID_INPUT]")
        return False
    try:
        result = db.rpc("upsert_fling_discovery_candidates", {
            "p_candidates": candidates,
        }).execute()
        if result.data is True:
            return True
        if result.data is False:
            print("[DISCOVERY_QUEUE_UPSERT_REJECTED] result=false")
        else:
            print("[DISCOVERY_QUEUE_UPSERT_REJECTED] result=nonboolean")
        return None
    except Exception as exc:
        # PostgREST가 RPC의 P0001 메시지를 전달할 때만, DB 마이그레이션에서
        # 정한 짧은 진단 코드로 변환한다. 오류 원문·details·hint·URL은 로그에
        # 절대 포함하지 않는다.
        if type(exc).__name__ == "APIError":
            payload = {}
            for item in getattr(exc, "args", ()):
                if isinstance(item, dict):
                    payload.update(item)
            code = getattr(exc, "code", None)
            if code is None:
                code = payload.get("code")
            message = getattr(exc, "message", None)
            if message is None:
                message = payload.get("message")

            allowed_categories = {
                "SOURCE_DISCOVERY_UNAUTHORIZED",
                "SOURCE_DISCOVERY_INVALID_BATCH",
                "SOURCE_DISCOVERY_INVALID_CANDIDATE",
                "SOURCE_DISCOVERY_INVALID_LASTMOD",
            }
            # 권한 오류는 운영자가 바로 조치할 수 있는 유일한 인프라 범주다.
            # 함수 누락(PGRST202)과 그 밖의 DB 응답은 모두 상세를 감춘다.
            category = "DATABASE_REJECTED"
            if code == "42501":
                category = "SOURCE_DISCOVERY_UNAUTHORIZED"
            elif code == "P0001" and message in allowed_categories:
                category = message
            print(f"[DISCOVERY_QUEUE_UPSERT_DATABASE_REJECTED] category={category}")
            return None
        status = getattr(exc, "status_code", None)
        if not isinstance(status, int):
            status = getattr(getattr(exc, "response", None), "status_code", None)
        safe_status = status if isinstance(status, int) and 100 <= status <= 599 else "unknown"
        safe_type = re.sub(r"[^A-Za-z0-9_]", "", type(exc).__name__)[:64] or "UnknownError"
        print(
            "[DISCOVERY_QUEUE_UPSERT_TRANSPORT_FAILED] "
            f"exception={safe_type} status={safe_status}"
        )
        return None


def upsert_fling_discovery_candidate_batches(db, candidates):
    """대형 sitemap은 최대 5,000개 단위 RPC로 반영하고 하나라도 실패하면 중단한다."""
    for start in range(0, len(candidates), DISCOVERY_UPSERT_BATCH_SIZE):
        batch = candidates[start:start + DISCOVERY_UPSERT_BATCH_SIZE]
        if not upsert_fling_discovery_candidates(db, batch):
            return False
    return True


def claim_fling_discovery_candidates(db, limit):
    """동시 실행에서 중복 처리하지 않도록 DB RPC로 due 후보를 claim한다."""
    try:
        result = db.rpc("claim_fling_discovery_candidates", {
            "p_limit": normalize_discovery_limit(limit),
        }).execute()
        return result.data or []
    except Exception:
        print("[DISCOVERY_QUEUE_CLAIM_FAILED]")
        return None


def complete_fling_discovery_candidate(db, source_url, outcome="completed", failure_code=None):
    """지원 형식 처리 또는 RAR 전용 중립 처리를 큐에서 완료로 닫는다."""
    try:
        result = db.rpc("complete_fling_discovery_candidate", {
            "p_source_url": source_url,
            "p_outcome": outcome,
            # 완료 상태에 실패 사유를 함께 보관하면 DB 제약이 이를 실패로 오인한다.
            # RAR-only도 의도된 중립 완료이므로 로그만 남기고 큐 사유는 비운다.
            "p_failure_code": None,
        }).execute()
        return result.data is True
    except Exception:
        print("[DISCOVERY_QUEUE_COMPLETE_FAILED]")
        return False


def defer_fling_discovery_candidate(db, source_url, failure_code, delay_seconds):
    """FLiNG/WAF·일시 장애는 재시도 시각을 둬서 큐에 되돌린다."""
    try:
        result = db.rpc("defer_fling_discovery_candidate", {
            "p_source_url": source_url,
            "p_failure_code": failure_code,
            "p_delay_seconds": max(60, int(delay_seconds)),
        }).execute()
        return result.data is True
    except Exception:
        print("[DISCOVERY_QUEUE_DEFER_FAILED]")
        return False


def block_fling_discovery_candidate(db, source_url, failure_code):
    """파서·영구 검증 실패를 숨기지 않고 관리자 점검 대상 상태로 보관한다."""
    try:
        result = db.rpc("block_fling_discovery_candidate", {
            "p_source_url": source_url,
            "p_failure_code": failure_code,
        }).execute()
        return result.data is True
    except Exception:
        print("[DISCOVERY_QUEUE_BLOCK_FAILED]")
        return False


def discovery_post_from_candidate(candidate):
    """페이지 h1이 실제 제목을 확정하기 전 사용할 안전한 최소 post 구조를 만든다."""
    source_url = candidate["source_url"].rstrip("/")
    slug = normalize_fling_slug(source_url)
    return {"title": slug.replace("-", " ").title() + " Trainer", "link": source_url, "slug": slug}


def process_claimed_fling_discovery_candidate(db, candidate, *, force=False, languages=None):
    """claim된 단일 URL을 처리하고 결과를 발견 큐의 완료·보류·차단 상태로 기록한다."""
    source_url = candidate["source_url"].rstrip("/")
    report = {}

    def record(outcome, failure_code=None, delay_seconds=None):
        report["outcome"] = outcome
        report["failure_code"] = failure_code
        report["delay_seconds"] = delay_seconds

    succeeded = scrape_and_patch_trainer(
        discovery_post_from_candidate(candidate), db, force=force,
        languages=languages, reprocess_existing_unapproved=False,
        outcome_reporter=record,
    )
    outcome = report.get("outcome")
    if outcome == "deferred":
        return defer_fling_discovery_candidate(
            db, source_url, report.get("failure_code") or "UPSTREAM_TEMPORARY",
            report.get("delay_seconds") or 1800,
        )
    if outcome == "blocked":
        return block_fling_discovery_candidate(
            db, source_url, report.get("failure_code") or "PROCESSING_FAILED",
        )
    if succeeded:
        return complete_fling_discovery_candidate(
            db, source_url, outcome="completed", failure_code=None,
        )
    return block_fling_discovery_candidate(db, source_url, "PROCESSING_FAILED")


def run_sitemap_discovery_queue(db, *, force=False, languages=None, limit=None):
    """사이트맵 발견→DB upsert→작은 claim 배치를 하나의 예약 실행으로 수행한다."""
    candidates = fetch_fling_post_sitemap()
    if candidates is None:
        return None
    if not upsert_fling_discovery_candidate_batches(db, candidates):
        print("[DISCOVERY_QUEUE_UPSERT_FAILED]")
        return False
    claimed = claim_fling_discovery_candidates(
        db, limit if limit is not None else os.environ.get("FLING_DISCOVERY_CLAIM_LIMIT"),
    )
    if claimed is None:
        return False
    failures = 0
    for candidate in claimed:
        if not process_claimed_fling_discovery_candidate(
            db, candidate, force=force, languages=languages,
        ):
            failures += 1
    print(f"[DISCOVERY_QUEUE_RUN] claimed={len(claimed)} failures={failures}")
    return failures == 0

def fetch_steam_meta(game_title: str):
    """Queries Steam Store Search and App Details APIs to fetch appid, cover art, and official titles and descriptions."""
    default_meta = {
        'appid': '1091500',
        'title_ko': game_title,
        'title_ja': game_title,
        'cover_url': '/images/default_cover.jpg',
        'description_en': '',
        'description_ko': '',
        'description_ja': '',
        'description_de': '',
        'description_es': ''
    }
    try:
        print("[STEAM_META_SEARCH_STARTED]")
        search_url = f"https://store.steampowered.com/api/storesearch/?term={requests.utils.quote(game_title)}&l=english&cc=US"
        res = requests.get(search_url, timeout=5)
        if res.status_code == 200:
            search_data = res.json()
            items = search_data.get("items", [])
            if items:
                appid = str(items[0]["id"])
                title_en = items[0]["name"]
                
                languages = {
                    'en': 'english',
                    'ko': 'koreana',
                    'ja': 'japanese',
                    'de': 'german',
                    'es': 'spanish'
                }
                meta = {
                    'appid': appid,
                    'title_ko': title_en,
                    'title_ja': title_en,
                    'cover_url': f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/header.jpg",
                    'description_en': '',
                    'description_ko': '',
                    'description_ja': '',
                    'description_de': '',
                    'description_es': ''
                }
                
                import time
                for lang_code, steam_lang in languages.items():
                    try:
                        details_url = f"https://store.steampowered.com/api/appdetails?appids={appid}&l={steam_lang}"
                        d_res = requests.get(details_url, timeout=5)
                        if d_res.status_code == 200:
                            d_data = d_res.json()
                            if d_data.get(appid, {}).get("success"):
                                data = d_data[appid]["data"]
                                title = data.get("name", title_en).replace("®", "").replace("™", "").strip()
                                desc = data.get("short_description", "")
                                if lang_code == 'ko': meta['title_ko'] = title
                                if lang_code == 'ja': meta['title_ja'] = title
                                meta[f'description_{lang_code}'] = desc
                        time.sleep(0.1)
                    except:
                        pass
                
                try:
                    c_res = requests.head(meta['cover_url'], timeout=3)
                    if c_res.status_code != 200:
                        meta['cover_url'] = '/images/default_cover.jpg'
                except:
                    meta['cover_url'] = '/images/default_cover.jpg'
                    
                print("[STEAM_META_FOUND]")
                return meta
    except Exception as e:
        print("[STEAM_META_FAILED] code=FETCH_OR_PARSE_EXCEPTION")
    return default_meta

def official_archive_from_redirect(response):
    """공식 전달 서버가 명시한 공개 ZIP 경로만 반환한다. 임의 경로 추측은 하지 않는다."""
    history = list(getattr(response, 'history', []))
    if not history:
        return None
    for step in history:
        parsed = urlparse(step.url)
        if parsed.scheme != 'https' or parsed.netloc != 'flingtrainer.com':
            return None
    for step in history:
        parsed = urlparse(step.url)
        if parsed.path != '/download-trainer.php':
            continue
        values = parse_qs(parsed.query).get('path', [])
        if len(values) != 1:
            continue
        path = values[0]
        if not re.fullmatch(r'/wp-content/uploads/\d{4}/\d{2}/[^/\\%?#\x00-\x1f]+\.zip', path):
            continue
        if '..' in path:
            continue
        return 'https://flingtrainer.com' + quote(path, safe='/.-_')
    return None


def recover_official_archive(response, headers):
    """전달된 EXE가 거부되면 서버가 제공한 ZIP을 확인한다. 재리디렉션과 비ZIP은 거부한다."""
    if response.status_code != 403:
        return response
    archive_url = official_archive_from_redirect(response)
    if not archive_url:
        return response
    archive = paced_fling_get(archive_url, headers=headers, timeout=30, allow_redirects=False)
    if (archive.status_code == 200 and archive.content.startswith(b'PK\x03\x04')
            and zipfile.is_zipfile(io.BytesIO(archive.content))):
        print('[*] Official archive recovered from download redirect.')
        return archive
    return response


def is_rar_archive(download_url, file_bytes=None):
    """지원하지 않는 RAR 보관본을 URL 또는 응답 매직 바이트로 판별한다."""
    clean_url = (download_url or "").split("?", 1)[0].lower()
    return clean_url.endswith(".rar") or bool(file_bytes and file_bytes.startswith(b"Rar!"))


def latest_supported_download(download_anchors):
    """페이지 DOM의 최신→과거 순서에서 첫 지원 보관본만 선택한다.

    FLiNG 게시물은 최신 다운로드 링크를 먼저 렌더링한다는 현재 HTML 구조에
    의존한다. RAR은 실행 환경에서 열지 못하므로 기존과 같이 후보에서 제외한다.
    URL 중복도 제거해 과거 버전으로 내려가며 요청을 늘리지 않는다.
    """
    seen_urls = set()
    rar_skips = 0
    for anchor in download_anchors:
        download_url = anchor.get('href', '')
        if not download_url or download_url in seen_urls:
            continue
        seen_urls.add(download_url)
        if is_rar_archive(download_url):
            rar_skips += 1
            continue
        return anchor, rar_skips
    return None, rar_skips


def retry_after_delay_seconds(response, attempt, fallback_seconds=2, max_delay_seconds=10):
    """429 응답은 Retry-After를 우선하고, 누락 시 상한 있는 지수 backoff를 쓴다."""
    retry_after = (getattr(response, 'headers', {}) or {}).get('Retry-After')
    if retry_after:
        try:
            return min(max(0, int(retry_after)), max_delay_seconds)
        except (TypeError, ValueError):
            pass
    return min(fallback_seconds * (2 ** max(0, attempt - 1)), max_delay_seconds)


def sleep_for_fling_retry(delay_seconds):
    """429 재시도 대기의 실행 전체 예산을 넘기지 않고, 가능할 때만 잠시 대기한다."""
    global fling_retry_sleep_used_seconds
    remaining = max(0, FLING_RETRY_SLEEP_BUDGET_SECONDS - fling_retry_sleep_used_seconds)
    delay = min(max(0, delay_seconds), remaining)
    if delay <= 0:
        print("[FLING_RETRY_SLEEP_BUDGET_EXHAUSTED]")
        return False
    time.sleep(delay)
    fling_retry_sleep_used_seconds += delay
    return True


def should_retry_upstream_status(status_code, attempt):
    """403은 재시도하지 않고, 429의 첫 응답만 제한적으로 한 번 재시도한다."""
    return status_code == 429 and attempt == 1


def paced_fling_get(url, *, headers, timeout, allow_redirects=True):
    """FLiNG에만 최소 요청 간격을 적용해 연속 수집으로 인한 차단을 줄인다."""
    global last_fling_request_at
    elapsed = time.monotonic() - last_fling_request_at
    remaining = FLING_REQUEST_MIN_INTERVAL_SECONDS - elapsed
    if remaining > 0:
        time.sleep(remaining)
    response = requests.get(url, headers=headers, timeout=timeout, allow_redirects=allow_redirects)
    last_fling_request_at = time.monotonic()
    return response


def scrape_and_patch_trainer(
    post,
    db: Client,
    force=False,
    strict_download_failures=True,
    languages=None,
    reprocess_existing_unapproved=True,
    target_trainer_id=None,
    outcome_reporter=None,
    failure_reporter=None,
):
    """FLiNG 원본을 수집한다.

    예약 실행은 이미 존재하는 미승인 번역을 다시 LLM에 보내지 않는다. 수동 URL
    실행만 기존 동작대로 이를 재처리해, 신규 바이너리/업데이트와 재시도 비용을 분리한다.
    """
    global last_llm_provider
    print("[PAGE_PROCESSING_STARTED]")
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    requested_locales = set(languages or ('ko', 'ja', 'de', 'es'))
    failure_code = None

    def record_failure(code):
        """최초의 구체 실패를 보존하고 진단만 전달한다."""
        nonlocal failure_code
        if failure_code is None:
            failure_code = code
            if failure_reporter:
                failure_reporter(code)
    
    try:
        response = paced_fling_get(post['link'], headers=headers, timeout=10)
        if response.status_code != 200:
            record_failure(
                f"UPSTREAM_HTTP_{response.status_code}" if response.status_code in {403, 429}
                else "PAGE_HTTP_FAILED",
            )
            if response.status_code in {403, 429} and outcome_reporter:
                outcome_reporter(
                    "deferred", f"UPSTREAM_HTTP_{response.status_code}", 10_800,
                )
                return True
            if outcome_reporter:
                outcome_reporter("blocked", f"PAGE_HTTP_{response.status_code}")
            return False
            
        soup = BeautifulSoup(response.text, 'html.parser')
        # sitemap 후보에는 제목이 없으므로, 페이지의 h1을 실제 게임명 기준으로 쓴다.
        # 기존 홈 피드 제목도 원본과 다를 수 있으므로 같은 정규화가 안전하다.
        heading = soup.select_one('h1')
        if heading:
            heading_text = heading.get_text(' ', strip=True)
            if heading_text and len(heading_text) <= 300:
                post['title'] = heading_text
        
        # Locate all download links (starts with /downloads/)
        download_anchors = soup.select('a[href*="/downloads/"]')
        if not download_anchors:
            record_failure("NO_DOWNLOAD_LINKS")
            print("[-] No download links found on page.")
            if outcome_reporter:
                outcome_reporter("blocked", "NO_DOWNLOAD_LINKS")
            return False
            
        # FLiNG DOM은 최신→과거 순으로 링크를 제공한다. 과거 버전까지 연속
        # 요청하면 WAF를 자극하므로, 지원 가능한 최신 보관본 하나만 처리한다.
        latest_download, rar_skips = latest_supported_download(download_anchors)
        if latest_download is None:
            print("[ARCHIVE_ONLY_PAGE_SKIPPED] no supported executable archive was available")
            if outcome_reporter:
                outcome_reporter("completed", "ARCHIVE_RAR_ONLY")
            return True
        skipped_link_count = max(0, len(download_anchors) - 1)
                
        # upstream 보류 상태에서는 게임/트레이너/번역 테이블에 쓰지 않는다. 게임
        # 메타 확인·갱신은 지원 파일 구조 검증 뒤로 미룬다.
        game_title_en = post['title'].split('Trainer')[0].strip()
        post['slug'] = normalize_fling_slug(post['slug'])
            
        any_registered = False
        approved_skips = 0
        retry_target_matched = False
        retry_identity_mismatch = False
        retry_unprotected_locales = set()
        had_eligible_failure = False
        actionable_downloads = 0
        upstream_deferred = False
        translation_deferred_failure = None
        # 최신 지원 링크 하나만 처리한다. 선택 함수가 URL 중복과 RAR을 제외한다.
        for download_a in [latest_download]:
            download_url = download_a['href']
            download_text = download_a.text.strip()
            print(
                "[DOWNLOAD_SELECTED] "
                f"skipped_links={skipped_link_count} fallback=disabled"
            )
            target_eligible = False
            approved_locales = set()

            try:
                # Download binary bytes with retries
                file_bytes = None
                download_failure = "empty_response"
                upstream_status = None
                # 403은 즉시 보류한다. 429만 Retry-After를 지켜 한 번 재시도한다.
                for dl_attempt in range(1, 3):
                    try:
                        dl_response = paced_fling_get(download_url, headers=headers, timeout=30)
                        dl_response = recover_official_archive(dl_response, headers)
                        if dl_response.status_code == 200:
                            file_bytes = dl_response.content
                            break
                        upstream_status = dl_response.status_code
                        download_failure = f"http_{dl_response.status_code}"
                        # 접근 거부/삭제 응답은 같은 실행에서 반복 요청하지 않는다.
                        if dl_response.status_code in {400, 401, 403, 404, 410}:
                            break
                        if dl_response.status_code == 429:
                            if should_retry_upstream_status(dl_response.status_code, dl_attempt):
                                wait_seconds = retry_after_delay_seconds(
                                    dl_response, dl_attempt,
                                    max_delay_seconds=FLING_429_RETRY_MAX_SECONDS,
                                )
                                if sleep_for_fling_retry(wait_seconds):
                                    continue
                            break
                    except Exception as download_error:
                        download_failure = type(download_error).__name__
                    if dl_attempt == 1:
                        sleep_for_fling_retry(retry_after_delay_seconds(
                            None, dl_attempt, max_delay_seconds=FLING_429_RETRY_MAX_SECONDS,
                        ))
                if not file_bytes:
                    record_failure(
                        f"UPSTREAM_HTTP_{upstream_status}" if upstream_status in {403, 429}
                        else ("BINARY_EMPTY_RESPONSE" if upstream_status is None and file_bytes == b""
                              else "BINARY_DOWNLOAD_FAILED"),
                    )
                    print(
                        "[BINARY_DOWNLOAD_FAILED] code=DOWNLOAD_FAILED "
                        f"status={upstream_status if type(upstream_status) is int and 100 <= upstream_status <= 599 else 0}"
                    )
                    if upstream_status in {403, 429}:
                        # 기존 등록 trainer만 언어별 재시도 큐로 보류한다. 새 URL은
                        # 게임/트레이너를 만들지 않아 upstream 차단을 성공으로 위장하지 않는다.
                        queued = defer_existing_trainers_for_upstream(
                            db, post['slug'], game_title_en, post['link'],
                            requested_locales, upstream_status,
                        )
                        if not queued:
                            had_eligible_failure = True
                        upstream_deferred = True
                        if outcome_reporter:
                            outcome_reporter(
                                "deferred", f"UPSTREAM_HTTP_{upstream_status}", 10_800,
                            )
                        continue
                    if strict_download_failures:
                        had_eligible_failure = True
                    continue
                    
                file_bytes = dl_response.content
                exe_bytes = None

                if is_rar_archive(download_url, file_bytes):
                    print("[ARCHIVE_RAR_SKIPPED] source=magic_bytes")
                    rar_skips += 1
                    continue

                actionable_downloads += 1
                
                # ZIP만 열어 실행 파일을 추출한다. RAR은 위에서 안전하게 제외했다.
                if download_url.endswith('.zip') or file_bytes[:2] == b'PK':
                    print("[*] Unzipping package to extract executable...")
                    with zipfile.ZipFile(io.BytesIO(file_bytes)) as z:
                        for name in z.namelist():
                            if name.endswith('.exe'):
                                exe_bytes = z.read(name)
                                break
                else:
                    exe_bytes = file_bytes
                    
                if not exe_bytes or exe_bytes[:2] != b'MZ':
                    record_failure("BINARY_INVALID_EXECUTABLE")
                    print("[-] Valid executable binary not found.")
                    if strict_download_failures:
                        had_eligible_failure = True
                    continue
                    
                # Calculate file specs
                original_file_size = len(exe_bytes)
                original_file_hash = hashlib.sha256(exe_bytes).hexdigest()
                print(f"[BINARY_INSPECTED] size_bytes={original_file_size}")
                
                # Check if trainer version already exists in DB
                trainer_res = db.table('trainers').select('id,game_id,option_count').eq('original_file_hash', original_file_hash).execute()
                # 재시도는 claim한 원본 바이너리만 처리한다. 미등록/다른 해시는 신규
                # trainer 등록이나 번역 API 호출로 넘어가지 않고 다른 다운로드를 찾는다.
                if target_trainer_id is not None and not any(
                    row.get('id') == target_trainer_id for row in (trainer_res.data or [])
                ):
                    retry_identity_mismatch = True
                    print(f"[RETRY_SOURCE_MISMATCH] trainer={target_trainer_id}")
                    continue
                if target_trainer_id is not None:
                    retry_target_matched = True
                # 동일 해시 중복 행이 있어도 조회 첫 행의 다른 게임을 갱신하지 않는다.
                matched_trainer_rows = [
                    row for row in (trainer_res.data or [])
                    if target_trainer_id is None or row.get('id') == target_trainer_id
                ]
                approved_locales = set()
                manual_review_locales = set()
                effective_force = force
                existing_db_option_count = None
                if matched_trainer_rows:
                    trainer_id = matched_trainer_rows[0]['id']
                    game_id = matched_trainer_rows[0]['game_id']
                    existing_db_option_count = matched_trainer_rows[0].get('option_count')
                    # 해시가 같은 기존 trainer라도 FLiNG 게시물 URL은 최신으로 보관한다.
                    db.table('games').update({'fling_url': post['link']}).eq('id', game_id).execute()
                    # 재시도 큐는 (trainer, 언어) 단위다. 같은 FLiNG 게시물의 다른
                    # 다운로드까지 다시 번역하면 큐 한 건이 비용 폭주로 번질 수 있다.
                    if target_trainer_id is not None and trainer_id != target_trainer_id:
                        print(f"[RETRY_TRAINER_MISMATCH_SKIPPED] trainer={trainer_id}")
                        continue
                    # Check if it has any translation mappings
                    mappings_res = db.table('translation_mappings').select('id,is_approved,language_code,translation_provider,translation_status').eq('trainer_id', trainer_id).execute()
                    approved_locales = {
                        mapping.get('language_code') for mapping in (mappings_res.data or [])
                        if mapping.get('is_approved')
                    }
                    # 관리자 수동 수정본은 `pending + manual`로 보관된다. 이는 자동 재시도
                    # 대상이 아니며, --force라도 전체 trainer 삭제로 덮어쓰지 않는다.
                    manual_review_locales = {
                        mapping.get('language_code') for mapping in (mappings_res.data or [])
                        if mapping.get('translation_provider') == 'manual'
                        and mapping.get('translation_status') == 'pending'
                    }
                    protected_locales = approved_locales | manual_review_locales
                    effective_force = force and not manual_review_locales
                    if requested_locales.issubset(protected_locales) and not effective_force:
                        for protected_locale in sorted(requested_locales):
                            if complete_translation_retry(db, trainer_id, protected_locale):
                                print(f"[RETRY_PROTECTED] trainer={trainer_id} locale={protected_locale}")
                            else:
                                had_eligible_failure = True
                        if not had_eligible_failure:
                            print(f"    [*] Skip/Protect: Trainer ID {trainer_id} has approved translation mappings. Skipping overwrite.")
                            approved_skips += 1
                        continue
                    if not reprocess_existing_unapproved and not effective_force:
                        # 같은 바이너리의 pending/rejected 매핑은 전용 ready 큐를 통해서만
                        # 재시도한다. 예약 수집이 매 3시간마다 비용을 태우면 안 된다.
                        print(f"[SCHEDULED_EXISTING_PENDING_SKIPPED] trainer={trainer_id}")
                        approved_skips += 1
                        continue
                    target_eligible = True
                    if effective_force:
                        print(f"    [*] Force mode: deleting existing mappings and trainer ID {trainer_id} to overwrite...")
                        db.table('translation_mappings').delete().eq('trainer_id', trainer_id).execute()
                        db.table('trainers').delete().eq('id', trainer_id).execute()
                        trainer_id = None
                    else:
                        retry_unprotected_locales = requested_locales - protected_locales
                        print(f"[*] Trainer {trainer_id}의 pending/rejected 번역을 동일 바이너리로 재검증합니다.")
                else:
                    trainer_id = None
                    target_eligible = True
                    
                # Parse PE header for security boundaries
                text_section = parse_pe_binary(exe_bytes)
                if not text_section:
                    record_failure("BINARY_PE_PARSE_FAILED")
                    print("[-] Executable parsing failed. Section boundaries mismatch.")
                    if strict_download_failures:
                        had_eligible_failure = True
                    continue
                    
                # Scan cheat options string offset
                mapping_details = scan_cheat_string_offset(exe_bytes)
                if not mapping_details:
                    record_failure("SOURCE_OPTIONS_MISSING")
                    print("[-] Option labels buffer not found inside binary.")
                    if strict_download_failures:
                        had_eligible_failure = True
                    continue
                    
                # Prevent Shellcode write block: verify mapping falls outside .text segment
                text_start = text_section.PointerToRawData
                text_end = text_start + text_section.SizeOfRawData
                if text_start <= mapping_details['offset_dec'] < text_end:
                    record_failure("SOURCE_TEXT_SECTION_PROTECTED")
                    print("[-] Security Warning: Mapping offset falls inside .text section. Operation blocked.")
                    if strict_download_failures:
                        had_eligible_failure = True
                    continue
                    
                # Parse version and option count from download link text for accuracy
                final_version_str, option_count = parse_trainer_version(download_text)
                clean_orig_text = mapping_details['original_text'].replace('\x00', '').replace('\u0000', '')
                source_diagnostic = {}
                source_complete, source_count = (
                    source_block_completeness(
                        clean_orig_text, option_count, source_diagnostic, existing_db_option_count,
                    )
                    if existing_db_option_count is not None
                    else source_block_completeness(
                        clean_orig_text, option_count, source_diagnostic,
                    )
                )
                # 현재 스캐너는 단일 블록만 패치한다. 전체 옵션이 이 슬롯에 없으면
                # DB 초안이나 유료 번역 호출 전에 보류한다.
                if not source_complete:
                    record_failure("SOURCE_OPTION_INCOMPLETE")
                    print(f"[SOURCE_OPTION_INCOMPLETE] trainer={trainer_id or 0} expected={option_count} actual={source_count}")
                    for diagnostic_locale in sorted(requested_locales):
                        if source_diagnostic and diagnostic_locale in {'ko', 'ja', 'de', 'es'}:
                            print("[SOURCE_OPTION_DIAGNOSTIC] " + json.dumps({
                                "trainer": target_trainer_id or 0, "locale": diagnostic_locale,
                                **source_diagnostic,
                            }, separators=(',', ':')))
                    if strict_download_failures:
                        had_eligible_failure = True
                    if outcome_reporter:
                        outcome_reporter("blocked", "SOURCE_OPTION_INCOMPLETE")
                    continue

                effective_option_count = option_count
                if source_count > 0 and source_count != option_count:
                    effective_option_count = source_count
                    print(
                        f"[OPTION_COUNT_RECONCILED] page_expected={option_count} actual={effective_option_count}"
                    )
                
                trainer_inserted = False
                if trainer_id is None:
                    game_row = find_game_by_canonical_slug(db, post['slug'], game_title_en)
                    if game_row:
                        game_id = game_row['id']
                        db.table('games').update({'fling_url': post['link']}).eq('id', game_id).execute()
                    else:
                        steam_meta = fetch_steam_meta(game_title_en)
                        insert_game = db.table('games').insert({
                            'title_en': game_title_en,
                            'title_ko': steam_meta['title_ko'],
                            'title_ja': steam_meta['title_ja'],
                            'slug': post['slug'],
                            'cover_image_url': steam_meta['cover_url'],
                            'description_en': steam_meta['description_en'],
                            'description_ko': steam_meta['description_ko'],
                            'description_ja': steam_meta['description_ja'],
                            'description_de': steam_meta['description_de'],
                            'description_es': steam_meta['description_es'],
                            'anti_cheat': 'none',
                            'fling_url': post['link']
                        }).execute()
                        if not insert_game.data:
                            print("[-] Failed to create game meta.")
                            had_eligible_failure = True
                            continue
                        game_id = insert_game.data[0]['id']
                    insert_trainer = db.table('trainers').insert({
                        'game_id': game_id, 'version_str': final_version_str,
                        'option_count': effective_option_count, 'original_file_hash': original_file_hash,
                        'original_file_size': original_file_size, 'is_packed': False
                    }).execute()
                    if not insert_trainer.data:
                        print("[-] Failed to insert trainer metadata.")
                        had_eligible_failure = True
                        continue
                    trainer_id = insert_trainer.data[0]['id']
                    trainer_inserted = True
                
                # Run translation engine
                # 자동 초안은 승인된 기존 매핑을 절대 덮어쓰지 않는 DB RPC로 저장한다.
                trainer_ok = True
                any_locale_approved = False
                for language_code, translator in {
                    'ko': process_translation_block, 'ja': process_translation_block_ja,
                    'de': process_translation_block_de, 'es': process_translation_block_es
                }.items():
                    if language_code not in requested_locales:
                        continue
                    if language_code in manual_review_locales or (language_code in approved_locales and not effective_force):
                        if not complete_translation_retry(db, trainer_id, language_code):
                            trainer_ok = False
                        continue
                    validation = None
                    retry_recorded = False
                    last_llm_provider = None
                    for attempt in range(1, 3):
                        prefer_openai_fallback = (
                            TRANSLATION_PROVIDER == "gemini"
                            and attempt == 2
                            and last_llm_provider == "Gemini"
                        )
                        try:
                            translated_text = translator(
                                mapping_details['original_text'], db,
                                prefer_openai_fallback=prefer_openai_fallback,
                            )
                        except Exception as locale_error:
                            retry_state, failure_code, delay_seconds = retry_failure_policy(locale_error)
                            schedule_translation_retry(
                                db, trainer_id, language_code, retry_state,
                                failure_code, delay_seconds,
                            )
                            if retry_state == "deferred":
                                translation_deferred_failure = (failure_code, delay_seconds)
                            retry_recorded = True
                            print(f"[locale-failed] trainer={trainer_id} locale={language_code} error={type(locale_error).__name__}")
                            validation = None
                            break
                        mapping = {
                            'trainer_id': trainer_id, 'offset_dec': mapping_details['offset_dec'],
                            'encoding': mapping_details['encoding'], 'original_text': clean_orig_text,
                            'translated_text': translated_text.replace('\x00', '').replace('\u0000', ''),
                            'max_char_len': mapping_details['max_char_len'], 'language_code': language_code,
                            'translation_provider': (
                                'openai_paid' if last_llm_provider == 'OpenAI Paid Fallback'
                                else TRANSLATION_PROVIDER
                            )
                        }
                        validation = validate_translation(
                            binary=exe_bytes, expected_sha256=original_file_hash,
                            expected_size=original_file_size, text_section=(text_start, text_end),
                            offset=mapping_details['offset_dec'], max_char_len=mapping_details['max_char_len'],
                            encoding=mapping_details['encoding'], original_text=clean_orig_text,
                            translated_text=mapping['translated_text'], option_count=effective_option_count,
                            language_code=language_code,
                            expected_complete_block_count=effective_option_count,
                        )
                        if validation.ok or any(issue.structural for issue in validation.issues):
                            break
                        print(f"[validation-retry] trainer={trainer_id} locale={language_code} attempt={attempt} codes={','.join(validation.codes)}")
                        # Gemini 결과가 전체 검증에서만 실패했을 때에만 GPT를 한 번 보조 호출한다.
                        if not (
                            TRANSLATION_PROVIDER == "gemini"
                            and attempt == 1
                            and last_llm_provider == "Gemini"
                        ):
                            validation = None
                            break
                    if validation is None:
                        if not retry_recorded:
                            schedule_translation_retry(
                                db, trainer_id, language_code, "blocked", "VALIDATION_FAILED", 0,
                            )
                        trainer_ok = False
                        continue
                    outcome = save_validated_draft(db, mapping=mapping, validation=validation)
                    print(f"[save-outcome] trainer={trainer_id} locale={language_code} status={outcome.value}")
                    if outcome.value in {"approved", "preserved"}:
                        complete_translation_retry(db, trainer_id, language_code)
                        if outcome.value == "approved":
                            any_locale_approved = True
                            learn_approved_option_labels(
                                clean_orig_text, mapping['translated_text'], language_code, db,
                            )
                    elif outcome.value == "rejected":
                        schedule_translation_retry(
                            db, trainer_id, language_code, "blocked", "VALIDATION_REJECTED", 0,
                        )
                        trainer_ok = False
                    elif outcome.value == "db_error":
                        schedule_translation_retry(
                            db, trainer_id, language_code, "deferred", "TRANSLATION_DB_TEMPORARY", 1800,
                        )
                        translation_deferred_failure = ("TRANSLATION_DB_TEMPORARY", 1800)
                        trainer_ok = False
                
                print(f"[번역 결과] trainer={trainer_id} game={game_id} success={trainer_ok}")
                # 신규 트레이너 삽입 후 모든 언어가 미승인이더라도 스냅샷을 즉시 동기화해
                # sitemap과 noindex 불일치를 막고, IndexNow는 승인된 경우에만 호출한다.
                if trainer_ok or any_locale_approved or trainer_inserted:
                    revalidate_patcher_after_automation(
                        trainer_id,
                        db=db,
                        notify_indexnow=(trainer_ok or any_locale_approved),
                    )
                any_registered = any_registered or trainer_ok
                if not trainer_ok:
                    had_eligible_failure = True
                    if outcome_reporter:
                        if translation_deferred_failure:
                            outcome_reporter(
                                "deferred", translation_deferred_failure[0],
                                translation_deferred_failure[1],
                            )
                        else:
                            outcome_reporter("blocked", "TRANSLATION_OR_VALIDATION_FAILED")
                
            except Exception as e:
                record_failure("BINARY_ARCHIVE_INVALID" if isinstance(e, zipfile.BadZipFile)
                               else "PROCESSING_EXCEPTION")
                print("[DOWNLOAD_PROCESSING_FAILED] code=PROCESSING_EXCEPTION")
                if target_eligible or strict_download_failures:
                    had_eligible_failure = True
                
        if retry_identity_mismatch and not retry_target_matched and not upstream_deferred:
            for requested_locale in sorted(requested_locales):
                schedule_translation_retry(
                    db, target_trainer_id, requested_locale, "blocked", "SOURCE_IDENTITY_MISMATCH", 0,
                )
            had_eligible_failure = True
        elif (
            target_trainer_id is not None
            and retry_target_matched
            and failure_code in {
                "BINARY_PE_PARSE_FAILED",
                "SOURCE_OPTIONS_MISSING",
                "SOURCE_TEXT_SECTION_PROTECTED",
                "SOURCE_OPTION_INCOMPLETE",
            }
            and not outcome_reporter
        ):
            for requested_locale in sorted(retry_unprotected_locales):
                schedule_translation_retry(
                    db, target_trainer_id, requested_locale, "blocked", failure_code, 0,
                )
        # 지원 URL이 403/429로 보류된 경우에는 RAR 건너뜀으로 오인하지 않는다.
        archive_only_skip = rar_skips > 0 and actionable_downloads == 0 and not upstream_deferred
        if archive_only_skip:
            print("[ARCHIVE_ONLY_PAGE_SKIPPED] no supported executable archive was available")
        result = page_result(
            any_registered, approved_skips, had_eligible_failure,
            archive_only_skip=archive_only_skip,
            upstream_deferred=upstream_deferred,
        )
        if outcome_reporter and result and not upstream_deferred:
            outcome_reporter(
                "completed", "ARCHIVE_RAR_ONLY" if archive_only_skip else None,
            )
        elif outcome_reporter and not result and not upstream_deferred:
            if translation_deferred_failure:
                outcome_reporter(
                    "deferred", translation_deferred_failure[0],
                    translation_deferred_failure[1],
                )
            else:
                outcome_reporter("blocked", failure_code or "PROCESSING_FAILED")
        return result
    except Exception as e:
        record_failure("PAGE_PROCESSING_EXCEPTION")
        print("[PAGE_PROCESSING_FAILED] code=PAGE_PROCESSING_EXCEPTION")
        if outcome_reporter:
            outcome_reporter("blocked", "PAGE_PROCESSING_EXCEPTION")
        return False

def page_result(
    any_registered: bool,
    approved_skips: int,
    had_eligible_failure: bool,
    archive_only_skip: bool = False,
    upstream_deferred: bool = False,
) -> bool:
    """지원 불가 보관본·upstream 보류는 중립, 실제 처리 실패만 실패로 반환한다."""
    if archive_only_skip or upstream_deferred:
        return not had_eligible_failure
    return (any_registered or approved_skips > 0) and not had_eligible_failure

def main():
    global TRANSLATION_PROVIDER
    parser = argparse.ArgumentParser(description="FLiNG Trainer Scraper Pipeline")
    parser.add_argument("--force", action="store_true", help="Force re-processing and overwriting of existing trainers")
    parser.add_argument("--url", type=str, help="Pinpoint scrape a single target FLiNG trainer URL")
    parser.add_argument("--trainer-id", type=int,
                        help="재시도 큐가 claim한 단일 trainer만 처리한다")
    parser.add_argument("--discovery-limit", type=int,
                        help="공식 사이트맵에서 claim할 최대 신규/변경 게시물 수(1~5, 기본 3)")
    parser.add_argument(
        "--provider", choices=["gemini", "azure", "openai_paid"], default="gemini",
        help="기본 번역기. gemini는 API/JSON 실패와 검증 실패 때만 GPT 보조 번역을 1회 사용합니다.",
    )
    parser.add_argument("--languages", nargs="+", choices=["ko", "ja", "de", "es"],
                        default=["ko", "ja", "de", "es"])
    parser.add_argument("--confirm-paid", action="store_true", help="OpenAI 유료 호출을 명시적으로 승인")
    args = parser.parse_args()
    if args.provider == "openai_paid" and not args.confirm_paid:
        parser.error("openai_paid 사용에는 --confirm-paid가 필요합니다")
    TRANSLATION_PROVIDER = args.provider
    
    if not SUPABASE_URL or not SUPABASE_KEY:
        print("[-] Supabase environment credentials not configured.")
        sys.exit(1)
        
    db: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
    print(f"[*] Scraper pipeline initialized (Force: {args.force}). Monitoring FLiNG feed...")
    
    # Load dynamic dictionary from Supabase
    try:
        dictionary_offset = 0
        dictionary_page_size = 1000
        while True:
            res = (db.table('common_dictionary')
                   .select('english_term, korean_translation, translated_ja')
                   .range(dictionary_offset, dictionary_offset + dictionary_page_size - 1)
                   .execute())
            if not res.data:
                break
            for row in res.data:
                eng_key = row['english_term'].lower().strip()
                db_dictionary_ko[eng_key] = row['korean_translation']
                if row.get('translated_ja'):
                    db_dictionary_ja[eng_key] = row['translated_ja']
            if len(res.data) < dictionary_page_size:
                break
            dictionary_offset += dictionary_page_size
        print(f"[+] DB 사전에서 한국어 {len(db_dictionary_ko)}개, 일본어 {len(db_dictionary_ja)}개를 불러왔습니다.")
    except Exception as e:
        print("[DICTIONARY_LOAD_FAILED] code=DATABASE_EXCEPTION fallback=local")
        
    if args.url:
        print("[PINPOINT_SCRAPE_STARTED]")
        clean_url = args.url.strip().rstrip('/')
        game_slug = normalize_fling_slug(clean_url)
        game_title = game_slug.replace('-', ' ').title() + " Trainer"
        
        post = {
            'title': game_title,
            'link': args.url,
            'slug': game_slug
        }
        failure_codes = []
        succeeded = scrape_and_patch_trainer(
            post,
            db,
            force=args.force,
            strict_download_failures=True,
            languages=args.languages,
            target_trainer_id=args.trainer_id,
            failure_reporter=failure_codes.append,
        )
        if failure_codes:
            # 관측 실패는 큐 쓰기 증거가 아니며 기존 종료 코드도 변경하지 않는다.
            observed_trainer_id = args.trainer_id or 0
            for locale in sorted(set(args.languages)):
                print(f"[SCRAPE_FAILURE] trainer={observed_trainer_id} locale={locale} code={failure_codes[0]}")
        return 0 if succeeded else 1

    # 정상 예약 경로는 공식 post-sitemap을 전체 발견 목록으로 사용한다. 홈페이지
    # 상위 20개 스캔은 원본 sitemap 자체가 일시 실패했을 때만 보조 수단이다.
    discovery_result = run_sitemap_discovery_queue(
        db, force=args.force, languages=args.languages, limit=args.discovery_limit,
    )
    if discovery_result is None:
        print("[DISCOVERY_HOME_FALLBACK] official sitemap unavailable")
        posts = fetch_recent_trainers()
        if not posts:
            print("[-] No new updates found.")
            return 1
        failed_pages = 0
        for post in posts[:20]:
            if not scrape_and_patch_trainer(
                post,
                db,
                force=args.force,
                languages=args.languages,
                reprocess_existing_unapproved=False,
            ):
                failed_pages += 1
        if failed_pages:
            print(f"[*] Batch completed with partial warnings: {failed_pages}/{min(len(posts), 20)} pages")
        discovery_result = failed_pages == 0

    sync_popular_fling_trainers(db)
    return 0 if discovery_result else 1



def sync_popular_fling_trainers(db: Client):
    """Scrapes the 'Popular Trainers' widget on FLiNG's home page and syncs is_popular and popularity_index."""
    url = 'https://flingtrainer.com/'
    headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
    try:
        response = paced_fling_get(url, headers=headers, timeout=10)
        if response.status_code != 200:
            print(f'[-] Failed to scrape FLiNG index page for popular posts: {response.status_code}')
            return
            
        soup = BeautifulSoup(response.text, 'html.parser')
        popular_slugs = []
        for widget in soup.select('.widget'):
            title_elem = widget.select_one('.widget-title')
            if not title_elem:
                # fallback for some themes
                title_elem = widget.select_one('h3')
            if title_elem and ('popular' in title_elem.text.lower() or 'top' in title_elem.text.lower()):
                for a in widget.select('a'):
                    href = a.get('href', '')
                    if 'trainer' in href:
                        slug = normalize_fling_slug(href)
                        if slug not in popular_slugs:
                            popular_slugs.append(slug)
                break

        if not popular_slugs:
            print('[-] No popular trainers found on FLiNG homepage.')
            return

        print(f'[*] Found {len(popular_slugs)} popular trainers on FLiNG. Syncing...')
        
        # Reset all current popular games
        db.table('games').update({'is_popular': False, 'popularity_index': None}).neq('slug', 'dummy').execute()
        
        # Update new popular games
        for idx, slug in enumerate(popular_slugs):
            db.table('games').update({'is_popular': True, 'popularity_index': idx}).eq('slug', slug).execute()
            
        print('[+] Successfully synced popular trainers.')
        
    except Exception as e:
        print('[POPULAR_TRAINERS_SYNC_FAILED] code=FETCH_OR_DATABASE_EXCEPTION')

if __name__ == "__main__":
    raise SystemExit(main())

