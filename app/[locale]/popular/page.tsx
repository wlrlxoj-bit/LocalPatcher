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
  sortPopularHubGames,
  toMinimalHubCardGame,
} from '@/lib/i18n/hubs';

// 인기 허브 페이지는 24시간 ISR로 캐시하며, 기존 86400초 게임 목록 캐시를 재사용합니다.
export const revalidate = 86400;

export async function generateStaticParams() {
  return AUTO_LOCALIZATION_LOCALES.map((locale) => ({ locale }));
}

interface PopularHubPageProps {
  params: Promise<{
    locale: string;
  }>;
}

export async function generateMetadata({ params }: PopularHubPageProps): Promise<Metadata> {
  const { locale } = await params;
  return buildPriorityHubMetadata('popular', locale);
}

/** 인기 상위 120개 승인 트레이너 허브 페이지입니다. */
export default async function PopularHubPage({ params }: PopularHubPageProps) {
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
  const topPopularGames = sortPopularHubGames(deduplicatedGames, PRIORITY_HUB_LIMIT);

  const entries = topPopularGames.map((game) => {
    const latestTrainer = sortTrainersLatestFirst(game.trainers ?? [])[0];
    return {
      game: toMinimalHubCardGame(game),
      trainerVersion: latestTrainer?.version_str ?? 'v1.0',
      optionCount: latestTrainer?.option_count ?? 0,
    };
  });

  return (
    <PriorityHubSection
      kind="popular"
      locale={currentLocale}
      isIndexable={isIndexable}
      entries={entries}
    />
  );
}
