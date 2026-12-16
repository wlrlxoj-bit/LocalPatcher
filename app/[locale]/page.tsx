import React from 'react';
import Link from 'next/link';
import GamesListClient from '@/components/GamesListClient';
import { getGamesWithTrainers } from '@/lib/supabase';
import { Locale, getCommonDict, getLayoutMetadata } from '@/lib/i18n/index';
import { GENRE_HUBS, getGenreNavLabel } from '@/lib/i18n/genres';
import { getPriorityHubNavLabels } from '@/lib/i18n/hubs';
import { SITE_URL } from '@/lib/site';
import { ShieldCheck, Zap, Info, Flame, Sparkles } from 'lucide-react';
import GamesListSkeleton from '@/components/GamesListSkeleton';
import PatcherLinkDirectory from '@/components/PatcherLinkDirectory';
import { canonicalizeListedGameSlug } from '@/lib/game-slug-aliases';
import { getEligiblePatcherSlugsForListedGames } from '@/lib/content-eligibility';

// 홈 페이지는 2일 ISR로 캐시해 크롤러 재방문에 의한 ISR 쓰기 누적을 줄입니다.
export const revalidate = 172800;

async function GamesFetcher({ locale }: { locale: Locale }) {
  const gamesData = await getGamesWithTrainers();
  // 이미 목록에 포함된 trainer 데이터를 재사용해 자격 판정용 전체 DB 스캔을 추가로 하지 않습니다.
  const eligibleSlugs = new Set(await getEligiblePatcherSlugsForListedGames(gamesData, locale));
  const directoryCandidates = gamesData
    .filter(g => g.trainers?.some((trainer: { option_count: number }) => trainer.option_count > 0));
  const existingSlugs = new Set(directoryCandidates.map(game => game.slug));
  const titleBySlug = new Map(directoryCandidates.map(game => [game.slug, game.title_en]));
  const eligibleGamesData = directoryCandidates.filter((game) =>
    eligibleSlugs.has(canonicalizeListedGameSlug(game.slug, existingSlugs, titleBySlug))
  );
  const games = eligibleGamesData.map(({ trainers, genres, download_count, ...game }) => {
    void trainers;
    void genres;
    void download_count;
    return game;
  });
  const gameBySlug = new Map(eligibleGamesData.map(game => [game.slug, game]));
  const directoryGames = [...new Map(eligibleGamesData.map(game => {
    const canonicalSlug = canonicalizeListedGameSlug(game.slug, existingSlugs, titleBySlug);
    const canonicalGame = gameBySlug.get(canonicalSlug) || game;
    return [canonicalSlug, { ...canonicalGame, slug: canonicalSlug }] as const;
  })).values()];
  const trainersList = eligibleGamesData
    .filter(g => g.trainers && g.trainers.length > 0)
    .map(g => ({
      id: g.trainers[0].id,
      game_id: g.id,
      version_str: g.trainers[0].version_str,
      option_count: g.trainers[0].option_count
    }));

  return (
    <>
      <GamesListClient games={games} trainers={trainersList} locale={locale} />
      <PatcherLinkDirectory games={directoryGames} locale={locale} />
    </>
  );
}

export default async function LocalePage({
  params,
}: {
  params: Promise<{ locale: string }>;
}) {
  const { locale } = await params;
  const currentLocale = (locale === 'en' || locale === 'ja' || locale === 'ko' || locale === 'de' || locale === 'es') ? (locale as Locale) : 'ko';
  const t = getCommonDict(currentLocale);
  const hubLabels = getPriorityHubNavLabels(currentLocale);
  const meta = getLayoutMetadata(currentLocale);
  const websiteJsonLd = {
    '@context': 'https://schema.org',
    '@type': 'WebSite',
    name: 'LocalPatcher',
    url: `${SITE_URL}/${currentLocale}`,
    inLanguage: currentLocale,
    description: meta.description,
  };

  return (
    <div className="max-w-7xl mx-auto px-6 py-12 flex flex-col items-center">
      {currentLocale !== 'en' && (
        <script
          type="application/ld+json"
          dangerouslySetInnerHTML={{ __html: JSON.stringify(websiteJsonLd).replace(/</g, '\\u003c') }}
        />
      )}
      {/* Hero Section */}
      <div className="text-center max-w-2xl mb-12">
        <div className="inline-flex items-center space-x-2 px-3 py-1 rounded-full border border-cyan-500/30 bg-cyan-950/40 text-xs font-semibold text-cyan-400 mb-4 tracking-wide glow-cyan">
          <span className="w-1.5 h-1.5 rounded-full bg-cyan-400 animate-pulse"></span>
          <span>{t.badgeSecure}</span>
        </div>
        <h1 className="font-bold text-4xl sm:text-5xl tracking-tight mb-4 text-transparent bg-clip-text bg-gradient-to-b from-white to-slate-300 font-outfit">
          {t.subtitle}
        </h1>
        <p className="text-slate-400 text-sm sm:text-base leading-relaxed">
          {t.desc}
        </p>
      </div>

      {/* Security Trust Badges Grid */}
      <div className="grid grid-cols-1 md:grid-cols-3 gap-4 max-w-4xl w-full mb-16">
        <div className="flex items-center space-x-3.5 p-4 rounded-xl border border-slate-800/80 bg-slate-900/40">
          <div className="p-2.5 rounded-lg bg-cyan-500/10 text-cyan-400">
            <ShieldCheck className="w-6 h-6" />
          </div>
          <div>
            <h4 className="text-xs font-bold text-slate-300 uppercase tracking-wider">{t.badgeAnonTitle}</h4>
            <p className="text-[11px] text-slate-500 mt-0.5 leading-relaxed">{t.badgeAnonDesc}</p>
          </div>
        </div>

        <div className="flex items-center space-x-3.5 p-4 rounded-xl border border-slate-800/80 bg-slate-900/40">
          <div className="p-2.5 rounded-lg bg-indigo-500/10 text-indigo-400">
            <Zap className="w-6 h-6" />
          </div>
          <div>
            <h4 className="text-xs font-bold text-slate-300 uppercase tracking-wider">{t.badgeSpeedTitle}</h4>
            <p className="text-[11px] text-slate-500 mt-0.5 leading-relaxed">{t.badgeSpeedDesc}</p>
          </div>
        </div>

        <div className="flex items-center space-x-3.5 p-4 rounded-xl border border-slate-800/80 bg-slate-900/40">
          <div className="p-2.5 rounded-lg bg-emerald-500/10 text-emerald-400">
            <Info className="w-6 h-6" />
          </div>
          <div>
            <h4 className="text-xs font-bold text-slate-300 uppercase tracking-wider">{t.badgeTechTitle}</h4>
            <p className="text-[11px] text-slate-500 mt-0.5 leading-relaxed">{t.badgeTechDesc}</p>
          </div>
        </div>
      </div>

      {/* Crawlable Priority & Genre Hub Navigation Bar */}
      <nav
        aria-label={getGenreNavLabel(currentLocale)}
        className="w-full max-w-5xl mb-10 flex flex-wrap items-center justify-center gap-2"
      >
        <Link
          href={`/${currentLocale}/popular`}
          prefetch={false}
          className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-full text-xs font-semibold border border-cyan-500/40 bg-cyan-950/40 text-cyan-300 hover:border-cyan-400/70 hover:bg-cyan-900/40 transition-colors"
        >
          <Flame className="w-3.5 h-3.5 text-cyan-400" aria-hidden="true" />
          <span>{hubLabels.popular}</span>
        </Link>
        <Link
          href={`/${currentLocale}/latest`}
          prefetch={false}
          className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-full text-xs font-semibold border border-indigo-500/40 bg-indigo-950/40 text-indigo-300 hover:border-indigo-400/70 hover:bg-indigo-900/40 transition-colors"
        >
          <Sparkles className="w-3.5 h-3.5 text-indigo-400" aria-hidden="true" />
          <span>{hubLabels.latest}</span>
        </Link>
        {GENRE_HUBS.map((hub) => (
          <Link
            key={hub.slug}
            href={`/${currentLocale}/genre/${hub.slug}`}
            prefetch={false}
            className="px-3.5 py-1.5 rounded-full text-xs font-semibold border border-slate-800 bg-slate-900/40 text-slate-300 hover:border-cyan-500/40 hover:text-cyan-300 transition-colors"
          >
            {hub.labels[currentLocale] || hub.labels.en}
          </Link>
        ))}
      </nav>

      <React.Suspense fallback={<GamesListSkeleton />}>
        <GamesFetcher locale={currentLocale} />
      </React.Suspense>

      {/* SEO Content Section for Thin Content requirements */}
      <section className="mt-24 max-w-4xl text-center px-4 md:px-0">
        <h2 className="text-xl font-bold text-slate-200 mb-4 tracking-tight">{t.seoTitle}</h2>
        <p className="text-sm text-slate-400 leading-relaxed text-justify md:text-center">
          {t.seoContent}
        </p>
      </section>
    </div>
  );
}
