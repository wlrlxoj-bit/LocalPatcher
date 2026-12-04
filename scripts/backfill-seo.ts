/**
 * backfill-seo.ts
 *
 * Steam Store API 기반 게임 SEO 메타데이터(다국어 설명·장르·태그·한국어 제목·커버) 비파괴 백필 스크립트
 * ─────────────────────────────────────────────────────────────────────────────────────────────────────
 * - Supabase `games` 테이블을 1,000행 페이지네이션으로 안전하게 전체 조회
 * - 커버 URL에서 Steam AppID 우선 추출, 누락 시 Steam Store Search API + 엄격한 후속작 숫자 가드로 역추적
 * - 실제로 비어 있는 언어/필드만 선택적으로 조회 및 비파괴(non-destructive) 업데이트
 * - `--dry-run` 및 `--limit <N>` CLI 옵션 지원
 */

import { createClient, type SupabaseClient } from '@supabase/supabase-js';
import * as fs from 'node:fs';
import * as path from 'node:path';

export const DEFAULT_COVER_URL = '/images/default_cover.jpg';

const STEAM_LANGUAGES = {
  en: 'english',
  ko: 'koreana',
  ja: 'japanese',
  de: 'german',
  es: 'spanish',
} as const;

export type SteamLocaleKey = keyof typeof STEAM_LANGUAGES;
export type DescriptionColumn = `description_${SteamLocaleKey}`;

/** Supabase `games` 테이블에서 SEO 백필에 필요한 행 구조 */
export interface SeoGameRow {
  id: number;
  slug: string;
  title_en: string;
  title_ko: string | null;
  cover_image_url: string | null;
  description_en: string | null;
  description_ko: string | null;
  description_ja: string | null;
  description_de: string | null;
  description_es: string | null;
  genres: string[] | null;
  tags: string[] | null;
}

/** Steam API로부터 수집된 후보 메타데이터 */
export interface FetchedSteamMetadata {
  descriptions: Partial<Record<DescriptionColumn, string>>;
  genres: string[];
  tags: string[];
  titleKo: string | null;
  accessibleHeaderUrl: string | null;
}

/** Supabase `games` 테이블에 반영할 비파괴 업데이트 페이로드 */
export interface SeoUpdatePayload {
  description_en?: string;
  description_ko?: string;
  description_ja?: string;
  description_de?: string;
  description_es?: string;
  genres?: string[];
  tags?: string[];
  title_ko?: string;
  cover_image_url?: string;
}

/** Steam Store 검색 항목 최소 구조 */
export interface SteamSearchItem {
  id: number;
  name: string;
  type?: string;
}

/** CLI 실행 옵션 */
export interface BackfillCliOptions {
  dryRun: boolean;
  limit: number | null;
}

const FETCH_HEADERS: HeadersInit = {
  'User-Agent': 'LocalPatcher/1.0 (seo-backfill script)',
};

const ROMAN_TO_DIGIT: Readonly<Record<string, string>> = {
  ii: '2',
  iii: '3',
  iv: '4',
  v: '5',
  vi: '6',
  vii: '7',
  viii: '8',
  ix: '9',
  xi: '11',
  xii: '12',
  xiii: '13',
  xiv: '14',
  xv: '15',
  xvi: '16',
};

const EDITION_SUFFIX_PATTERNS: readonly RegExp[] = [
  /(?:\s*[:\-–—]\s*|\s+)(?:the\s+)?game\s+of\s+the\s+year\s+edition$/i,
  /(?:\s*[:\-–—]\s*|\s+)(?:the\s+)?goty\s+edition$/i,
  /(?:\s*[:\-–—]\s*|\s+)goty$/i,
  /(?:\s*[:\-–—]\s*|\s+)(?:the\s+)?digital\s+deluxe\s+edition$/i,
  /(?:\s*[:\-–—]\s*|\s+)(?:the\s+)?deluxe\s+edition$/i,
  /(?:\s*[:\-–—]\s*|\s+)(?:the\s+)?complete\s+edition$/i,
  /(?:\s*[:\-–—]\s*|\s+)(?:the\s+)?ultimate\s+edition$/i,
  /(?:\s*[:\-–—]\s*|\s+)(?:the\s+)?definitive\s+edition$/i,
  /(?:\s*[:\-–—]\s*|\s+)(?:the\s+)?anniversary\s+edition$/i,
  /(?:\s*[:\-–—]\s*|\s+)(?:the\s+)?enhanced\s+edition$/i,
  /(?:\s*[:\-–—]\s*|\s+)(?:the\s+)?director'?s\s+cut$/i,
  /(?:\s*[:\-–—]\s*|\s+)remastered$/i,
  /(?:\s*[:\-–—]\s*|\s+)enhanced$/i,
  /\s*\((?:complete\s+edition|remastered|enhanced(?:\s+edition)?|deluxe\s+edition|ultimate\s+edition|definitive\s+edition|director'?s\s+cut|game\s+of\s+the\s+year\s+edition|goty)\)$/i,
];

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isBlankText(value: string | null | undefined): boolean {
  return !value || value.trim() === '';
}

function isEmptyStringArray(value: string[] | null | undefined): boolean {
  return !Array.isArray(value) || value.length === 0 || value.every((item) => isBlankText(item));
}

/**
 * 이미 설정된 환경 변수를 덮어쓰지 않고 `.env.local`을 안전하게 로드한다.
 * 비밀 값은 절대 콘솔에 출력하지 않는다.
 */
export function loadEnvLocalIfNeeded(cwd: string = process.cwd()): void {
  const envPath = path.resolve(cwd, '.env.local');
  if (!fs.existsSync(envPath)) {
    return;
  }
  const content = fs.readFileSync(envPath, 'utf-8');
  for (const rawLine of content.split('\n')) {
    const line = rawLine.replace(/\r$/, '');
    const match = line.match(/^\s*([^#=]+)\s*=\s*(.*)$/);
    if (!match) continue;
    const key = match[1].trim();
    if (!key || process.env[key] !== undefined) continue;
    let val = match[2].trim();
    if (
      (val.startsWith('"') && val.endsWith('"')) ||
      (val.startsWith("'") && val.endsWith("'"))
    ) {
      val = val.slice(1, -1);
    }
    process.env[key] = val;
  }
}

/**
 * CLI 인자(`--dry-run`, `--limit <N>`)를 파싱한다.
 */
export function parseCliArgs(argv: readonly string[]): BackfillCliOptions {
  let dryRun = false;
  let limit: number | null = null;

  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === '--dry-run') {
      dryRun = true;
    } else if (arg === '--limit') {
      const nextVal = argv[i + 1];
      const parsed = Number.parseInt(nextVal ?? '', 10);
      if (!Number.isSafeInteger(parsed) || parsed <= 0) {
        throw new Error(`유효하지 않은 --limit 값입니다: ${String(nextVal)}`);
      }
      limit = parsed;
      i++;
    } else if (arg.startsWith('--limit=')) {
      const parsed = Number.parseInt(arg.slice('--limit='.length), 10);
      if (!Number.isSafeInteger(parsed) || parsed <= 0) {
        throw new Error(`유효하지 않은 --limit 값입니다: ${arg}`);
      }
      limit = parsed;
    }
  }

  return { dryRun, limit };
}

/**
 * Node.js 20 환경의 DummyWebSocket 주입 및 권한 정책에 따른 Supabase 클라이언트를 생성한다.
 * 쓰기 모드(`dryRun === false`)에서는 반드시 `SUPABASE_SERVICE_ROLE_KEY`를 요구한다.
 */
export function initSupabase(options: { dryRun: boolean }): SupabaseClient {
  const url = process.env.NEXT_PUBLIC_SUPABASE_URL?.trim();
  const serviceRoleKey = process.env.SUPABASE_SERVICE_ROLE_KEY?.trim();
  const anonKey = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY?.trim();

  if (!url) {
    throw new Error('환경 변수 누락: NEXT_PUBLIC_SUPABASE_URL이 설정되지 않았습니다.');
  }

  const key = options.dryRun ? (serviceRoleKey || anonKey) : serviceRoleKey;
  if (!key) {
    throw new Error(
      options.dryRun
        ? '환경 변수 누락: SUPABASE_SERVICE_ROLE_KEY 또는 NEXT_PUBLIC_SUPABASE_ANON_KEY가 필요합니다.'
        : '환경 변수 누락: DB 쓰기 모드에는 SUPABASE_SERVICE_ROLE_KEY가 반드시 필요합니다.',
    );
  }

  const globalWithWs = globalThis as { WebSocket?: unknown };
  if (typeof globalWithWs.WebSocket === 'undefined') {
    class DummyWebSocket {
      addEventListener(): void {}
      removeEventListener(): void {}
      close(): void {}
    }
    globalWithWs.WebSocket = DummyWebSocket;
  }

  return createClient(url, key, {
    auth: {
      autoRefreshToken: false,
      persistSession: false,
    },
  });
}

/**
 * 커버 이미지 URL에서 Steam AppID(`/apps/{appid}/`)를 추출한다.
 */
export function extractAppIdFromCoverUrl(coverImageUrl: string | null | undefined): string | null {
  if (!coverImageUrl) return null;
  const match = coverImageUrl.match(/\/apps\/(\d+)\//);
  return match ? match[1] : null;
}

/**
 * 대시·아포스트로피·상표 기호를 표준 아스키 형태로 정리한다.
 */
function normalizePunctuation(raw: string): string {
  return raw
    .replace(/[\u2122\u00AE\u00A9]/g, ' ')
    .normalize('NFD')
    .replace(/\p{M}+/gu, '')
    .replace(/[\u2018\u2019\u201B\u2032`]/g, "'")
    .replace(/[\u2013\u2014\u2015\u2212]/g, '-')
    .replace(/\s+/g, ' ')
    .trim();
}

/**
 * 제목 끝에 붙은 에디션 접미사(`Complete Edition`, `Remastered`, `GOTY` 등)를 안전하게 제거한다.
 */
export function stripEditionSuffix(title: string): string {
  let current = normalizePunctuation(title);
  let changed = true;

  while (changed) {
    changed = false;
    for (const pattern of EDITION_SUFFIX_PATTERNS) {
      const next = current.replace(pattern, '').trim();
      if (next.length > 0 && next !== current) {
        current = next;
        changed = true;
      }
    }
  }

  return current;
}

/**
 * 비교용 정규화 영숫자 토큰 배열을 생성한다.
 * - 단어 내부 아포스트로피 제거 (`Samurai's` -> `samurais`)
 * - 단독 후속작 로마 숫자 토큰을 아라비아 숫자로 통일 (`II` -> `2`, `III` -> `3`)
 */
export function normalizeTitleTokens(
  title: string,
  options: { stripEdition?: boolean } = {},
): string[] {
  const prepared = options.stripEdition ? stripEditionSuffix(title) : normalizePunctuation(title);
  const collapsedPossessives = prepared
    .toLowerCase()
    .replace(/([a-z0-9])'([a-z0-9])/g, '$1$2');

  const rawTokens = collapsedPossessives.match(/[\p{L}\p{N}]+/gu) ?? [];
  return rawTokens.map((token) => ROMAN_TO_DIGIT[token] ?? token);
}

/**
 * 정규화된 토큰 목록에서 후속작/버전 숫자 토큰만 순서대로 추출한다.
 */
export function extractSequelNumbers(tokens: readonly string[]): string[] {
  return tokens.filter((token) => /^\d+$/.test(token));
}

function tokensEqual(left: readonly string[], right: readonly string[]): boolean {
  if (left.length !== right.length) return false;
  for (let i = 0; i < left.length; i++) {
    if (left[i] !== right[i]) return false;
  }
  return true;
}

/**
 * 후보 게임 제목과 Steam 검색 결과 항목명이 동일 게임인지 엄격히 판별한다.
 * - 전체 정규화 제목 또는 에디션 제거 기본 제목의 토큰 시퀀스가 완전히 일치해야 한다.
 * - 후속작 숫자(`2` vs 없음, `2` vs `1` 등)가 조금이라도 다르면 즉시 거부한다.
 */
export function isStrictSteamTitleMatch(queryTitle: string, steamItemName: string): boolean {
  const queryFull = normalizeTitleTokens(queryTitle, { stripEdition: false });
  const steamFull = normalizeTitleTokens(steamItemName, { stripEdition: false });
  const queryBase = normalizeTitleTokens(queryTitle, { stripEdition: true });
  const steamBase = normalizeTitleTokens(steamItemName, { stripEdition: true });

  if (queryBase.length === 0 || steamBase.length === 0) {
    return false;
  }

  const queryNumbers = extractSequelNumbers(queryBase);
  const steamNumbers = extractSequelNumbers(steamBase);
  if (!tokensEqual(queryNumbers, steamNumbers)) {
    return false;
  }

  return tokensEqual(queryFull, steamFull) || tokensEqual(queryBase, steamBase);
}

/**
 * Steam Store Search API에 순차 질의할 정제된 제목 후보 목록을 생성한다.
 */
export function buildSteamSearchCandidates(titleEn: string): string[] {
  const seen = new Set<string>();
  const push = (value: string): void => {
    const trimmed = value.replace(/\s+/g, ' ').trim();
    if (trimmed.length > 0 && !seen.has(trimmed)) {
      seen.add(trimmed);
    }
  };

  const trimmedOriginal = titleEn.trim();
  const cleanPunct = normalizePunctuation(trimmedOriginal);
  const baseTitle = stripEditionSuffix(trimmedOriginal);

  push(trimmedOriginal);
  push(cleanPunct);
  push(baseTitle);

  // 로마 숫자 <-> 숫자 상호 변형 후보 추가 (II <-> 2, III <-> 3)
  for (const seed of [cleanPunct, baseTitle]) {
    push(seed.replace(/\bIII\b/g, '3'));
    push(seed.replace(/\bII\b/g, '2'));
    push(seed.replace(/\b3\b/g, 'III'));
    push(seed.replace(/\b2\b/g, 'II'));
  }

  return [...seen];
}

/**
 * Steam 검색 결과 목록에서 엄격한 제목 가드를 통과하는 첫 번째 항목을 선택한다.
 */
export function selectMatchingSteamSearchItem(
  titleEn: string,
  items: readonly SteamSearchItem[],
): SteamSearchItem | null {
  for (const item of items) {
    if (!Number.isSafeInteger(item.id) || item.id <= 0 || isBlankText(item.name)) {
      continue;
    }
    if (isStrictSteamTitleMatch(titleEn, item.name)) {
      return item;
    }
  }
  return null;
}

/**
 * 해당 게임 행이 SEO 메타데이터 백필 대상인지 판별한다.
 */
export function needsSeoBackfill(game: SeoGameRow): boolean {
  return (
    isBlankText(game.description_en) ||
    isBlankText(game.description_ko) ||
    isBlankText(game.description_ja) ||
    isBlankText(game.description_de) ||
    isBlankText(game.description_es) ||
    isEmptyStringArray(game.genres) ||
    isBlankText(game.cover_image_url) ||
    game.cover_image_url === DEFAULT_COVER_URL
  );
}

/**
 * 불필요한 Steam API 호출을 줄이기 위해 실제로 비어 있는 언어 키만 반환한다.
 * (`genres` 또는 `tags`가 비어 있으면 `en`을 포함하고, `title_ko`가 비어 있으면 `ko`를 포함한다.)
 */
export function getMissingSteamLanguages(game: SeoGameRow): SteamLocaleKey[] {
  const needed: SteamLocaleKey[] = [];

  if (
    isBlankText(game.description_en) ||
    isEmptyStringArray(game.genres) ||
    isEmptyStringArray(game.tags)
  ) {
    needed.push('en');
  }
  if (isBlankText(game.description_ko) || isBlankText(game.title_ko)) {
    needed.push('ko');
  }
  if (isBlankText(game.description_ja)) {
    needed.push('ja');
  }
  if (isBlankText(game.description_de)) {
    needed.push('de');
  }
  if (isBlankText(game.description_es)) {
    needed.push('es');
  }

  return needed;
}

/**
 * 기존 DB 값을 절대 덮어쓰지 않는 비파괴(non-destructive) 업데이트 객체를 생성한다.
 */
export function buildNonDestructiveUpdatePayload(
  game: SeoGameRow,
  fetched: FetchedSteamMetadata,
): SeoUpdatePayload {
  const payload: SeoUpdatePayload = {};

  const langKeys: readonly SteamLocaleKey[] = ['en', 'ko', 'ja', 'de', 'es'];
  for (const lang of langKeys) {
    const col: DescriptionColumn = `description_${lang}`;
    const currentVal = game[col];
    const nextVal = fetched.descriptions[col]?.trim() ?? '';
    if (isBlankText(currentVal) && nextVal.length > 0) {
      payload[col] = nextVal;
    }
  }

  const cleanGenres = fetched.genres.map((g) => g.trim()).filter((g) => g.length > 0);
  if (isEmptyStringArray(game.genres) && cleanGenres.length > 0) {
    payload.genres = cleanGenres;
  }

  const cleanTags = fetched.tags.map((t) => t.trim()).filter((t) => t.length > 0);
  if (isEmptyStringArray(game.tags) && cleanTags.length > 0) {
    payload.tags = cleanTags;
  }

  const nextTitleKo = fetched.titleKo?.trim() ?? '';
  if (isBlankText(game.title_ko) && nextTitleKo.length > 0) {
    payload.title_ko = nextTitleKo;
  }

  const needsCover = isBlankText(game.cover_image_url) || game.cover_image_url === DEFAULT_COVER_URL;
  if (needsCover && fetched.accessibleHeaderUrl) {
    payload.cover_image_url = fetched.accessibleHeaderUrl;
  }

  return payload;
}

async function delay(ms: number): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, ms));
}

function parseSteamSearchItems(raw: unknown): SteamSearchItem[] {
  if (!isRecord(raw) || !Array.isArray(raw.items)) {
    return [];
  }
  const items: SteamSearchItem[] = [];
  for (const entry of raw.items) {
    if (!isRecord(entry)) continue;
    const id = entry.id;
    const name = entry.name;
    const type = typeof entry.type === 'string' ? entry.type : undefined;
    if (typeof id === 'number' && Number.isSafeInteger(id) && typeof name === 'string') {
      items.push({ id, name, type });
    }
  }
  return items;
}

interface ParsedSteamAppDetails {
  name: string;
  shortDescription: string;
  genres: string[];
  categories: string[];
}

function parseSteamAppDetails(raw: unknown, appid: string): ParsedSteamAppDetails | null {
  if (!isRecord(raw)) return null;
  const entry = raw[appid];
  if (!isRecord(entry) || entry.success !== true || !isRecord(entry.data)) {
    return null;
  }
  const data = entry.data;
  const name = typeof data.name === 'string' ? data.name.trim() : '';
  const shortDescription =
    typeof data.short_description === 'string' ? data.short_description.trim() : '';

  const genres: string[] = [];
  if (Array.isArray(data.genres)) {
    for (const item of data.genres) {
      if (isRecord(item) && typeof item.description === 'string' && item.description.trim()) {
        genres.push(item.description.trim());
      }
    }
  }

  const categories: string[] = [];
  if (Array.isArray(data.categories)) {
    for (const item of data.categories) {
      if (isRecord(item) && typeof item.description === 'string' && item.description.trim()) {
        categories.push(item.description.trim());
      }
    }
  }

  return { name, shortDescription, genres, categories };
}

/**
 * 커버 URL 또는 Steam Store Search API(엄격한 제목 가드 적용)를 통해 Steam AppID를 해석한다.
 */
async function resolveSteamAppId(
  game: SeoGameRow,
): Promise<{ appid: string; source: 'cover_url' | 'steam_search' } | null> {
  const fromCover = extractAppIdFromCoverUrl(game.cover_image_url);
  if (fromCover) {
    return { appid: fromCover, source: 'cover_url' };
  }

  const candidates = buildSteamSearchCandidates(game.title_en);
  for (const query of candidates) {
    const searchUrl = `https://store.steampowered.com/api/storesearch/?term=${encodeURIComponent(
      query,
    )}&l=english&cc=US`;

    try {
      const res = await fetch(searchUrl, {
        headers: FETCH_HEADERS,
        signal: AbortSignal.timeout(8000),
      });
      if (res.ok) {
        const raw: unknown = await res.json();
        const items = parseSteamSearchItems(raw);
        const matched = selectMatchingSteamSearchItem(game.title_en, items);
        if (matched) {
          await delay(400);
          return { appid: String(matched.id), source: 'steam_search' };
        }
      }
    } catch {
      // 개별 검색어 네트워크 오류 시 다음 후보 검색어로 진행한다.
    }
    await delay(400);
  }

  return null;
}

async function checkSteamHeaderAccessible(appid: string): Promise<string | null> {
  const headerUrl = `https://cdn.cloudflare.steamstatic.com/steam/apps/${appid}/header.jpg`;
  try {
    const res = await fetch(headerUrl, {
      method: 'HEAD',
      headers: FETCH_HEADERS,
      signal: AbortSignal.timeout(8000),
    });
    return res.status === 200 ? headerUrl : null;
  } catch {
    return null;
  }
}

/**
 * 게임에 실제로 누락된 언어에 대해서만 Steam `appdetails`를 조회한다.
 */
async function fetchMissingSteamMetadata(
  game: SeoGameRow,
  appid: string,
): Promise<FetchedSteamMetadata> {
  const missingLanguages = getMissingSteamLanguages(game);
  const metadata: FetchedSteamMetadata = {
    descriptions: {},
    genres: [],
    tags: [],
    titleKo: null,
    accessibleHeaderUrl: null,
  };

  for (const langKey of missingLanguages) {
    const steamLang = STEAM_LANGUAGES[langKey];
    const detailsUrl = `https://store.steampowered.com/api/appdetails?appids=${appid}&l=${steamLang}`;

    try {
      const res = await fetch(detailsUrl, {
        headers: FETCH_HEADERS,
        signal: AbortSignal.timeout(8000),
      });
      if (res.ok) {
        const raw: unknown = await res.json();
        const parsed = parseSteamAppDetails(raw, appid);
        if (parsed) {
          if (parsed.shortDescription) {
            metadata.descriptions[`description_${langKey}`] = parsed.shortDescription;
          }
          if (langKey === 'en') {
            metadata.genres = parsed.genres;
            metadata.tags = parsed.categories;
          }
          if (langKey === 'ko' && parsed.name) {
            metadata.titleKo = parsed.name;
          }
        }
      }
    } catch {
      console.warn(`  [!] Steam appdetails 조회 실패 (appid=${appid}, lang=${steamLang})`);
    }

    await delay(650);
  }

  const needsCover = isBlankText(game.cover_image_url) || game.cover_image_url === DEFAULT_COVER_URL;
  if (needsCover) {
    metadata.accessibleHeaderUrl = await checkSteamHeaderAccessible(appid);
  }

  return metadata;
}

/**
 * Supabase `games` 전체 행을 1,000건 단위 페이지네이션으로 조회한다.
 */
async function fetchAllGamesPaginated(supabase: SupabaseClient): Promise<SeoGameRow[]> {
  const allGames: SeoGameRow[] = [];
  const pageSize = 1000;
  let offset = 0;

  while (true) {
    const { data, error } = await supabase
      .from('games')
      .select(
        'id, slug, title_en, title_ko, cover_image_url, description_en, description_ko, description_ja, description_de, description_es, genres, tags',
      )
      .order('id', { ascending: true })
      .range(offset, offset + pageSize - 1);

    if (error) {
      throw new Error(`Supabase games 조회 실패: ${error.message}`);
    }
    if (!data || data.length === 0) {
      break;
    }

    for (const row of data) {
      if (isRecord(row) && typeof row.id === 'number' && typeof row.title_en === 'string') {
        allGames.push({
          id: row.id,
          slug: typeof row.slug === 'string' ? row.slug : '',
          title_en: row.title_en,
          title_ko: typeof row.title_ko === 'string' ? row.title_ko : null,
          cover_image_url: typeof row.cover_image_url === 'string' ? row.cover_image_url : null,
          description_en: typeof row.description_en === 'string' ? row.description_en : null,
          description_ko: typeof row.description_ko === 'string' ? row.description_ko : null,
          description_ja: typeof row.description_ja === 'string' ? row.description_ja : null,
          description_de: typeof row.description_de === 'string' ? row.description_de : null,
          description_es: typeof row.description_es === 'string' ? row.description_es : null,
          genres: Array.isArray(row.genres)
            ? row.genres.filter((g): g is string => typeof g === 'string')
            : null,
          tags: Array.isArray(row.tags)
            ? row.tags.filter((t): t is string => typeof t === 'string')
            : null,
        });
      }
    }

    if (data.length < pageSize) {
      break;
    }
    offset += pageSize;
  }

  return allGames;
}

function rotateSlice<T>(items: readonly T[], offset: number): T[] {
  if (items.length <= 1) return [...items];
  const normalizedOffset = ((offset % items.length) + items.length) % items.length;
  if (normalizedOffset === 0) return [...items];
  return [...items.slice(normalizedOffset), ...items.slice(0, normalizedOffset)];
}

/**
 * 백필 후보 목록에서 이번 실행 대상을 선택한다.
 * - `limit === null`이면 전체 후보를 최신 ID 순으로 반환한다.
 * - `limit !== null`이면 `/apps/\d+/` Steam 커버 URL이 이미 확인된 후보를 최우선 배치하고,
 *   2일 주기(`maintenance.yml`)마다 오프셋을 순환시켜 비-Steam/미출시 신작 25건이
 *   기존 백필 가능 게임을 기아(starvation) 상태로 만들지 않도록 분산한다.
 */
export function selectBackfillTargets(
  candidates: readonly SeoGameRow[],
  limit: number | null,
  epochDay: number = Math.floor(Date.now() / 86_400_000),
): SeoGameRow[] {
  const sorted = [...candidates].sort((a, b) => b.id - a.id);
  if (limit === null || sorted.length <= limit) {
    return sorted;
  }

  const withSteamCover: SeoGameRow[] = [];
  const withoutSteamCover: SeoGameRow[] = [];
  for (const game of sorted) {
    if (extractAppIdFromCoverUrl(game.cover_image_url) !== null) {
      withSteamCover.push(game);
    } else {
      withoutSteamCover.push(game);
    }
  }

  const scheduleSlot = Math.max(0, Math.floor(epochDay / 2));
  const orderedSteamCover =
    withSteamCover.length > limit
      ? rotateSlice(withSteamCover, scheduleSlot * limit)
      : withSteamCover;
  const remainingSlots = Math.max(0, limit - orderedSteamCover.length);
  const orderedSearchCandidates =
    remainingSlots > 0 && withoutSteamCover.length > remainingSlots
      ? rotateSlice(withoutSteamCover, scheduleSlot * remainingSlots)
      : withoutSteamCover;

  return [...orderedSteamCover, ...orderedSearchCandidates].slice(0, limit);
}

/**
 * 메인 백필 실행 루프
 */
export async function main(argv: readonly string[] = process.argv.slice(2)): Promise<void> {
  loadEnvLocalIfNeeded();
  const options = parseCliArgs(argv);
  const supabase = initSupabase({ dryRun: options.dryRun });

  console.log(
    `[*] Steam SEO 메타데이터 백필 시작 (mode=${options.dryRun ? 'DRY-RUN' : 'WRITE'}, limit=${options.limit ?? 'ALL'})`,
  );

  const allGames = await fetchAllGamesPaginated(supabase);
  const candidates = allGames.filter(needsSeoBackfill);
  const targets = selectBackfillTargets(candidates, options.limit);

  console.log(
    `[*] 전체 ${allGames.length}개 게임 중 백필 필요 ${candidates.length}건 감지 (이번 실행 대상: ${targets.length}건)`,
  );

  let updatedCount = 0;
  let skippedNoAppId = 0;
  let skippedNoNewData = 0;
  let failedUpdates = 0;
  const fieldCounts: Record<string, number> = {};

  for (let idx = 0; idx < targets.length; idx++) {
    const game = targets[idx];
    const progress = `[${idx + 1}/${targets.length}]`;
    const resolved = await resolveSteamAppId(game);

    if (!resolved) {
      skippedNoAppId++;
      console.log(`${progress} [-] Skip (안전 일치 Steam AppID 없음): ${game.title_en} (${game.slug})`);
      continue;
    }

    const missingLangs = getMissingSteamLanguages(game);
    const fetched = await fetchMissingSteamMetadata(game, resolved.appid);
    const payload = buildNonDestructiveUpdatePayload(game, fetched);
    const updatedFields = Object.keys(payload);

    if (updatedFields.length === 0) {
      skippedNoNewData++;
      console.log(
        `${progress} [=] 추가 가능한 신규 비공백 필드 없음 (appid=${resolved.appid}, source=${resolved.source}, queried=${missingLangs.join(',') || 'cover_only'}): ${game.title_en}`,
      );
      continue;
    }

    if (options.dryRun) {
      updatedCount++;
      for (const field of updatedFields) {
        fieldCounts[field] = (fieldCounts[field] ?? 0) + 1;
      }
      console.log(
        `${progress} [DRY-RUN] ${game.title_en} (appid=${resolved.appid}, source=${resolved.source}) -> fields=[${updatedFields.join(', ')}]`,
      );
      continue;
    }

    const { error: updateError } = await supabase
      .from('games')
      .update(payload)
      .eq('id', game.id);

    if (updateError) {
      failedUpdates++;
      console.error(`${progress} [!] DB 업데이트 실패 (${game.title_en}): ${updateError.message}`);
    } else {
      updatedCount++;
      for (const field of updatedFields) {
        fieldCounts[field] = (fieldCounts[field] ?? 0) + 1;
      }
      console.log(
        `${progress} [+] 업데이트 완료 (${game.title_en}, appid=${resolved.appid}, source=${resolved.source}): [${updatedFields.join(', ')}]`,
      );
    }

    await delay(500);
  }

  console.log(
    `[*] 백필 요약: ${options.dryRun ? '갱신 예정' : '갱신 완료'}=${updatedCount}, AppID 미매칭 스킵=${skippedNoAppId}, 신규 데이터 없음=${skippedNoNewData}, 실패=${failedUpdates}`,
  );
  console.log(`[*] 필드별 반영 건수: ${JSON.stringify(fieldCounts)}`);
}

function isDirectCliExecution(): boolean {
  const entry = process.argv[1];
  if (!entry) return false;
  const normalized = entry.replace(/\\/g, '/');
  return normalized.endsWith('/backfill-seo.ts') || normalized === 'backfill-seo.ts';
}

if (isDirectCliExecution()) {
  main().catch((err: unknown) => {
    const message = err instanceof Error ? err.message : '알 수 없는 오류';
    console.error(`[!] backfill-seo 실행 실패: ${message}`);
    process.exit(1);
  });
}
