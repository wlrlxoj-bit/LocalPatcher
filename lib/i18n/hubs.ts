import type { Locale } from './types';

/** 인기·최신 우선순위 SEO 허브 페이지당 최대 노출 게임 수입니다. */
export const PRIORITY_HUB_LIMIT = 120;

export type PriorityHubKind = 'popular' | 'latest';

/** 사이트맵·스위처 내비게이션에서 순회하는 우선순위 SEO 허브 종류입니다. */
export const PRIORITY_HUB_KINDS: readonly PriorityHubKind[] = ['popular', 'latest'] as const;

export interface PriorityHubSeoCopy {
  navLabel: string;
  title: string;
  description: string;
  h1: string;
  intro: string;
  breadcrumbHome: string;
  switcherAriaLabel: string;
  countBadge: (count: number) => string;
  emptyMessage: string;
  backToHome: string;
}

export interface HubTrainerSummary {
  id: number;
  version_str: string;
  option_count: number;
}

export interface HubSortableGame {
  id: number;
  slug: string;
  title_en: string;
  title_ko: string;
  title_ja?: string;
  title_de?: string;
  title_es?: string;
  cover_image_url: string;
  anti_cheat: string;
  is_popular?: boolean;
  popularity_index?: number | null;
  download_count?: number | null;
  trainers?: HubTrainerSummary[];
}

export interface MinimalHubCardGame {
  id: number;
  title_en: string;
  title_ko: string;
  title_ja?: string;
  title_de?: string;
  title_es?: string;
  slug: string;
  cover_image_url: string;
  anti_cheat: string;
}

/**
 * 인기·최신 우선순위 SEO 허브의 메타데이터·H1·소개 문구·내비게이션 라벨을 로케일별로 반환합니다.
 * @param kind 허브 종류 ('popular' | 'latest')
 * @param locale 대상 로케일 ('ko' | 'ja' | 'de' | 'es' | 'en')
 */
export function getPriorityHubSeoCopy(kind: PriorityHubKind, locale: Locale): PriorityHubSeoCopy {
  if (kind === 'popular') {
    switch (locale) {
      case 'ko':
        return {
          navLabel: '인기 트레이너',
          title: '인기 PC 게임 트레이너 한글 패치 TOP 120 — LocalPatcher',
          description:
            '가장 많이 찾는 인기 PC 게임 FLiNG 트레이너 한글화 패치 TOP 120 목록입니다. 브라우저 로컬 패치로 파일 업로드 없이 안전하게 한글 버전을 적용하세요.',
          h1: '인기 게임 트레이너 한글 패치',
          intro:
            '유저들이 가장 많이 사용하는 인기 PC 게임 FLiNG 트레이너의 승인된 한글 패치 상위 120개 목록입니다. 모든 패치는 서버 업로드 없이 브라우저 로컬 메모리에서 안전하게 처리됩니다.',
          breadcrumbHome: '홈',
          switcherAriaLabel: '트레이너 허브 바로가기',
          countBadge: (count) => `상위 ${count.toLocaleString('ko')}개 인기 게임`,
          emptyMessage: '현재 표시할 승인된 인기 트레이너가 없습니다.',
          backToHome: '전체 게임 목록 보기',
        };
      case 'ja':
        return {
          navLabel: '人気トレーナー',
          title: '人気PCゲーム トレーナー日本語化パッチ TOP 120 — LocalPatcher',
          description:
            '定番・人気のPCゲーム向けFLiNGトレーナー日本語化パッチTOP 120一覧。ファイル送信なしのブラウザローカル処理で安全に日本語版へ変換できます。',
          h1: '人気ゲーム トレーナー日本語化パッチ',
          intro:
            '多くのプレイヤーに利用されている人気PCゲーム向けFLiNGトレーナーの承認済み日本語化パッチ上位120タイトルです。ファイルはサーバーへ送信されず、ブラウザ内で安全に処理されます。',
          breadcrumbHome: 'ホーム',
          switcherAriaLabel: 'トレーナーハブ切り替え',
          countBadge: (count) => `人気上位 ${count.toLocaleString('ja')}タイトル`,
          emptyMessage: '現在、承認済みの人気トレーナーはありません。',
          backToHome: 'すべてのゲームを見る',
        };
      case 'de':
        return {
          navLabel: 'Beliebte Trainer',
          title: 'Beliebte PC-Spiele Trainer Deutsch Patch TOP 120 — LocalPatcher',
          description:
            'Die TOP 120 beliebtesten FLiNG Trainer Deutsch-Patches für PC-Spiele. Sicher lokal im Browser ohne Datei-Upload auf Deutsch patchen.',
          h1: 'Beliebte Spiele Trainer Deutsch Patch',
          intro:
            'Entdecken Sie die 120 beliebtesten geprüften deutschen Übersetzungen für FLiNG PC-Spiele-Trainer. Das Patchen erfolgt vollständig lokal und sicher in Ihrem Browser.',
          breadcrumbHome: 'Startseite',
          switcherAriaLabel: 'Trainer-Hubs durchsuchen',
          countBadge: (count) => `Top ${count.toLocaleString('de')} Spiele`,
          emptyMessage: 'Derzeit sind keine freigegebenen beliebten Trainer verfügbar.',
          backToHome: 'Alle Spiele anzeigen',
        };
      case 'es':
        return {
          navLabel: 'Trainers Populares',
          title: 'Trainers Populares de Juegos de PC en Español TOP 120 — LocalPatcher',
          description:
            'Lista TOP 120 de parches en español para los trainers FLiNG más populares de PC. Parchea localmente en tu navegador sin subir archivos.',
          h1: 'Trainers Populares de Juegos en Español',
          intro:
            'Explora los 120 trainers FLiNG más populares con traducción verificada al español. Todo el proceso de parcheo se ejecuta localmente de forma segura en tu navegador.',
          breadcrumbHome: 'Inicio',
          switcherAriaLabel: 'Explorar hubs de trainers',
          countBadge: (count) => `Top ${count.toLocaleString('es')} juegos`,
          emptyMessage: 'Actualmente no hay trainers populares aprobados disponibles.',
          backToHome: 'Ver todos los juegos',
        };
      default:
        return {
          navLabel: 'Popular Trainers',
          title: 'Top 120 Popular PC Game Trainers — LocalPatcher',
          description:
            'Browse the top 120 most popular FLiNG PC game trainers supported by LocalPatcher browser localization patches.',
          h1: 'Popular Game Trainers',
          intro:
            'Browse the top 120 most popular supported FLiNG PC game trainers. All localization patches run safely inside your browser without file uploads.',
          breadcrumbHome: 'Home',
          switcherAriaLabel: 'Browse Trainer Hubs',
          countBadge: (count) => `Top ${count.toLocaleString('en')} games`,
          emptyMessage: 'No popular trainers are currently listed.',
          backToHome: 'View all games',
        };
    }
  }

  switch (locale) {
    case 'ko':
      return {
        navLabel: '최신 업데이트',
        title: '최신 게임 트레이너 한글 패치 업데이트 — LocalPatcher',
        description:
          '최근 신규 등록되거나 버전이 업데이트된 PC 게임 FLiNG 트레이너 한글화 패치 최신 120개 목록입니다. 브라우저에서 즉시 한글 패치를 적용하세요.',
        h1: '최신 트레이너 한글 패치',
        intro:
          '가장 최근에 추가되거나 신규 빌드로 업데이트된 승인 완료 FLiNG 트레이너 한글 패치 최신 120개 목록입니다. 서버 업로드 없이 브라우저에서 즉시 변환할 수 있습니다.',
        breadcrumbHome: '홈',
        switcherAriaLabel: '트레이너 허브 바로가기',
        countBadge: (count) => `최신 ${count.toLocaleString('ko')}개 업데이트`,
        emptyMessage: '현재 표시할 최신 승인 트레이너가 없습니다.',
        backToHome: '전체 게임 목록 보기',
      };
    case 'ja':
      return {
        navLabel: '最新アップデート',
        title: '最新ゲーム トレーナー日本語化パッチ更新一覧 — LocalPatcher',
        description:
          '最近追加・バージョン更新されたPCゲーム向けFLiNGトレーナー日本語化パッチ最新120件。ブラウザ上のローカル処理で安全に日本語化できます。',
        h1: '最新トレーナー日本語化パッチ',
        intro:
          '直近で新規対応または新バージョンへ更新された承認済みFLiNGトレーナー日本語化パッチ最新120タイトルです。ファイルをアップロードせずブラウザ内で即座に変換できます。',
        breadcrumbHome: 'ホーム',
        switcherAriaLabel: 'トレーナーハブ切り替え',
        countBadge: (count) => `最新 ${count.toLocaleString('ja')}タイトル`,
        emptyMessage: '現在、承認済みの最新トレーナーはありません。',
        backToHome: 'すべてのゲームを見る',
      };
    case 'de':
      return {
        navLabel: 'Neueste Updates',
        title: 'Neueste Spiele Trainer Deutsch Patch Updates — LocalPatcher',
        description:
          'Die 120 neuesten und zuletzt aktualisierten FLiNG Trainer Deutsch-Patches für PC-Spiele. Sicher lokal im Browser ohne Upload patchen.',
        h1: 'Neueste Trainer Deutsch Patches',
        intro:
          'Hier finden Sie die 120 zuletzt hinzugefügten oder aktualisierten FLiNG Trainer mit geprüfter deutscher Übersetzung. Alle Patches laufen lokal in Ihrem Browser.',
        breadcrumbHome: 'Startseite',
        switcherAriaLabel: 'Trainer-Hubs durchsuchen',
        countBadge: (count) => `Neueste ${count.toLocaleString('de')} Spiele`,
        emptyMessage: 'Derzeit sind keine neuen freigegebenen Trainer verfügbar.',
        backToHome: 'Alle Spiele anzeigen',
      };
    case 'es':
      return {
        navLabel: 'Últimas Actualizaciones',
        title: 'Últimas Actualizaciones de Trainers en Español — LocalPatcher',
        description:
          'Los 120 parches en español más recientes y actualizados para trainers FLiNG de PC. Aplica el parche localmente en tu navegador de forma segura.',
        h1: 'Últimos Trainers en Español',
        intro:
          'Consulta los 120 trainers FLiNG añadidos o actualizados más recientemente con traducción verificada al español. El parcheo se realiza localmente sin subir archivos.',
        breadcrumbHome: 'Inicio',
        switcherAriaLabel: 'Explorar hubs de trainers',
        countBadge: (count) => `Últimos ${count.toLocaleString('es')} juegos`,
        emptyMessage: 'Actualmente no hay trainers recientes aprobados disponibles.',
        backToHome: 'Ver todos los juegos',
      };
    default:
      return {
        navLabel: 'Latest Updates',
        title: 'Latest PC Game Trainer Updates — LocalPatcher',
        description:
          'Browse the 120 most recently added or updated FLiNG PC game trainers supported by LocalPatcher local browser patches.',
        h1: 'Latest Trainer Updates',
        intro:
          'Explore the 120 most recently added or updated FLiNG PC game trainers. All localization patches run locally in your browser without uploading files.',
        breadcrumbHome: 'Home',
        switcherAriaLabel: 'Browse Trainer Hubs',
        countBadge: (count) => `Latest ${count.toLocaleString('en')} games`,
        emptyMessage: 'No recent trainer updates are currently listed.',
        backToHome: 'View all games',
      };
  }
}

/** 헤더·푸터·홈 허브 바에서 재사용하는 인기/최신 내비게이션 라벨 묶음을 반환합니다. */
export function getPriorityHubNavLabels(locale: Locale): Record<PriorityHubKind, string> {
  return {
    popular: getPriorityHubSeoCopy('popular', locale).navLabel,
    latest: getPriorityHubSeoCopy('latest', locale).navLabel,
  };
}

/** 게임에 연결된 트레이너 중 가장 최근(최대 ID) 트레이너 식별자를 반환합니다. */
export function getMaxTrainerId(game: { trainers?: readonly { id: number }[] | null }): number {
  if (!game.trainers || game.trainers.length === 0) return 0;
  let maxId = 0;
  for (const trainer of game.trainers) {
    if (typeof trainer.id === 'number' && trainer.id > maxId) {
      maxId = trainer.id;
    }
  }
  return maxId;
}

/**
 * 승인된 슬러그 집합과 canonical 별칭 해석기를 사용해 허브 노출 대상 게임을 필터링하고 중복을 제거합니다.
 * @param gamesData getGamesWithTrainers()가 반환한 전체 목록
 * @param eligibleSlugs 해당 로케일에서 색인 자격을 갖춘 canonical 슬러그 집합
 * @param canonicalizeSlug 슬러그 정규화 함수 (canonicalizeListedGameSlug)
 */
export function deduplicateEligibleHubGames<T extends HubSortableGame>(
  gamesData: readonly T[],
  eligibleSlugs: ReadonlySet<string>,
  canonicalizeSlug: (
    slug: string,
    existingSlugs: ReadonlySet<string>,
    titleBySlug: ReadonlyMap<string, string>,
  ) => string,
): T[] {
  const directoryCandidates = gamesData.filter((game) =>
    game.trainers?.some((trainer) => trainer.option_count > 0),
  );
  const existingSlugs = new Set(directoryCandidates.map((game) => game.slug));
  const titleBySlug = new Map(directoryCandidates.map((game) => [game.slug, game.title_en]));
  const candidateBySlug = new Map(directoryCandidates.map((game) => [game.slug, game]));

  const eligibleGames = directoryCandidates.filter((game) => {
    const canonicalSlug = canonicalizeSlug(game.slug, existingSlugs, titleBySlug);
    return eligibleSlugs.has(canonicalSlug);
  });

  const deduplicatedBySlug = new Map<string, T>();
  for (const game of eligibleGames) {
    const canonicalSlug = canonicalizeSlug(game.slug, existingSlugs, titleBySlug);
    const existing = deduplicatedBySlug.get(canonicalSlug);
    if (!existing) {
      const canonicalGame = candidateBySlug.get(canonicalSlug) || game;
      const seenTrainerIds = new Set<number>();
      const mergedTrainers: HubTrainerSummary[] = [];
      for (const trainer of [...(canonicalGame.trainers ?? []), ...(game.trainers ?? [])]) {
        if (!seenTrainerIds.has(trainer.id)) {
          seenTrainerIds.add(trainer.id);
          mergedTrainers.push(trainer);
        }
      }
      deduplicatedBySlug.set(canonicalSlug, {
        ...canonicalGame,
        slug: canonicalSlug,
        trainers: mergedTrainers,
      });
    } else {
      const seenTrainerIds = new Set((existing.trainers ?? []).map((trainer) => trainer.id));
      const additional = (game.trainers ?? []).filter((trainer) => !seenTrainerIds.has(trainer.id));
      if (additional.length > 0) {
        deduplicatedBySlug.set(canonicalSlug, {
          ...existing,
          trainers: [...(existing.trainers ?? []), ...additional],
        });
      }
    }
  }

  return [...deduplicatedBySlug.values()];
}

/**
 * 인기 허브 정렬: is_popular 내림차순 -> popularity_index 오름차순(nulls last)
 * -> download_count 내림차순 -> 최신 trainer ID 내림차순 -> game.id 내림차순 후 상위 limit개를 반환합니다.
 */
export function sortPopularHubGames<T extends HubSortableGame>(
  games: readonly T[],
  limit = PRIORITY_HUB_LIMIT,
): T[] {
  return [...games]
    .sort((left, right) => {
      const popularDiff = Number(Boolean(right.is_popular)) - Number(Boolean(left.is_popular));
      if (popularDiff !== 0) return popularDiff;

      const leftPopIndex =
        typeof left.popularity_index === 'number' && Number.isFinite(left.popularity_index)
          ? left.popularity_index
          : Number.MAX_SAFE_INTEGER;
      const rightPopIndex =
        typeof right.popularity_index === 'number' && Number.isFinite(right.popularity_index)
          ? right.popularity_index
          : Number.MAX_SAFE_INTEGER;
      if (leftPopIndex !== rightPopIndex) return leftPopIndex - rightPopIndex;

      const leftDownloads =
        typeof left.download_count === 'number' && Number.isFinite(left.download_count)
          ? left.download_count
          : 0;
      const rightDownloads =
        typeof right.download_count === 'number' && Number.isFinite(right.download_count)
          ? right.download_count
          : 0;
      if (leftDownloads !== rightDownloads) return rightDownloads - leftDownloads;

      const leftMaxTrainerId = getMaxTrainerId(left);
      const rightMaxTrainerId = getMaxTrainerId(right);
      if (leftMaxTrainerId !== rightMaxTrainerId) return rightMaxTrainerId - leftMaxTrainerId;

      return right.id - left.id;
    })
    .slice(0, limit);
}

/**
 * 최신 허브 정렬: 최신 trainer ID 내림차순(가장 최근 스크래핑·업데이트된 트레이너 우선),
 * 동률 시 game.id 내림차순 후 상위 limit개를 반환합니다.
 */
export function sortLatestHubGames<T extends HubSortableGame>(
  games: readonly T[],
  limit = PRIORITY_HUB_LIMIT,
): T[] {
  return [...games]
    .sort((left, right) => {
      const leftMaxTrainerId = getMaxTrainerId(left);
      const rightMaxTrainerId = getMaxTrainerId(right);
      if (leftMaxTrainerId !== rightMaxTrainerId) return rightMaxTrainerId - leftMaxTrainerId;

      return right.id - left.id;
    })
    .slice(0, limit);
}

/**
 * 클라이언트 컴포넌트인 GameCard로 직렬화되는 RSC 페이로드를 최소화하기 위해
 * 장르·설명·인기 지표·트레이너 배열 등 미사용 필드를 모두 제거합니다.
 */
export function toMinimalHubCardGame(game: HubSortableGame): MinimalHubCardGame {
  const card: MinimalHubCardGame = {
    id: game.id,
    title_en: game.title_en,
    title_ko: game.title_ko,
    slug: game.slug,
    cover_image_url: game.cover_image_url,
    anti_cheat: game.anti_cheat,
  };
  if (game.title_ja !== undefined) card.title_ja = game.title_ja;
  if (game.title_de !== undefined) card.title_de = game.title_de;
  if (game.title_es !== undefined) card.title_es = game.title_es;
  return card;
}
