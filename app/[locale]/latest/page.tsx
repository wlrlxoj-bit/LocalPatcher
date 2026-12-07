import React from 'react';
import type { Metadata } from 'next';
import PriorityHubSection, {
  buildPriorityHubMetadata,
  resolveHubLocale,
} from '@/components/PriorityHubSection';
import { getGamesWithTrainers, sortTrainersLatestFirst } from '@/lib/supabase';
import {
  AUTO_LOCALIZATION_LOCALES,
  getEligiblePatcherSlugsForListedGames,
  isAutoLocalizationLocale,
} from '@/lib/content-eligibility';
import { canonicalizeListedGameSlug } from '@/lib/game-slug-aliases';
import {
  PRIORITY_HUB_LIMIT,
  deduplicateEligibleHubGames,
  sortLatestHubGames,
  toMinimalHubCardGame,
} from '@/lib/i18n/hubs';

// 최신 업데이트 허브 페이지는 24시간 ISR로 캐시하며, 기존 86400초 게임 목록 캐시를 재사용합니다.
export const revalidate = 86400;

export async function generateStaticParams() {
  return AUTO_LOCALIZATION_LOCALES.map((locale) => ({ locale }));
}

interface LatestHubPageProps {
  params: Promise<{
    locale: string;
  }>;
}

export async function generateMetadata({ params }: LatestHubPageProps): Promise<Metadata> {
  const { locale } = await params;
  return buildPriorityHubMetadata('latest', locale);
}

/** 최근 추가·업데이트된 상위 120개 승인 트레이너 허브 페이지입니다. */
export default async function LatestHubPage({ params }: LatestHubPageProps) {
  const { locale } = await params;
  const currentLocale = resolveHubLocale(locale);
  const isIndexable = isAutoLocalizationLocale(currentLocale);

  // 새 Data Cache 키를 만들지 않고 기존 getGamesWithTrainers() 캐시를 재사용합니다.
  const gamesData = await getGamesWithTrainers();
  const eligibleSlugs = new Set(await getEligiblePatcherSlugsForListedGames(gamesData, currentLocale));
  const deduplicatedGames = deduplicateEligibleHubGames(
    gamesData,
    eligibleSlugs,
    canonicalizeListedGameSlug,
  );
  const topLatestGames = sortLatestHubGames(deduplicatedGames, PRIORITY_HUB_LIMIT);

  const entries = topLatestGames.map((game) => {
    const latestTrainer = sortTrainersLatestFirst(game.trainers ?? [])[0];
    return {
      game: toMinimalHubCardGame(game),
      trainerVersion: latestTrainer?.version_str ?? 'v1.0',
      optionCount: latestTrainer?.option_count ?? 0,
    };
  });

  return (
    <PriorityHubSection
      kind="latest"
      locale={currentLocale}
      isIndexable={isIndexable}
      entries={entries}
    />
  );
}
