import React from 'react';
import Link from 'next/link';
import type { Metadata } from 'next';
import { ChevronRight, Flame, Sparkles } from 'lucide-react';
import GameCard from '@/components/GameCard';
import { isAutoLocalizationLocale } from '@/lib/content-eligibility';
import { Locale, getPatcherDict } from '@/lib/i18n/index';
import { GENRE_HUBS } from '@/lib/i18n/genres';
import {
  MinimalHubCardGame,
  PriorityHubKind,
  getPriorityHubNavLabels,
  getPriorityHubSeoCopy,
} from '@/lib/i18n/hubs';
import { SITE_URL, localizedAlternates } from '@/lib/site';

export interface PriorityHubCardEntry {
  game: MinimalHubCardGame;
  trainerVersion: string;
  optionCount: number;
}

interface PriorityHubSectionProps {
  kind: PriorityHubKind;
  locale: Locale;
  isIndexable: boolean;
  entries: readonly PriorityHubCardEntry[];
}

const OG_LOCALE_MAP: Record<Locale, string> = {
  ko: 'ko_KR',
  ja: 'ja_JP',
  de: 'de_DE',
  es: 'es_ES',
  en: 'en_US',
};

/** URL 파라미터 로케일 문자열을 유효한 Locale 유니온으로 정규화합니다. */
export function resolveHubLocale(locale: string): Locale {
  return locale === 'en' || locale === 'ja' || locale === 'ko' || locale === 'de' || locale === 'es'
    ? locale
    : 'ko';
}

/**
 * 인기·최신 우선순위 SEO 허브의 Next.js Metadata를 생성합니다.
 * /en 로케일은 noindex, follow를 발행하고, 4개 현지화 로케일은 canonical·hreflang·openGraph와 index, follow를 발행합니다.
 */
export function buildPriorityHubMetadata(kind: PriorityHubKind, rawLocale: string): Metadata {
  const currentLocale = resolveHubLocale(rawLocale);
  const copy = getPriorityHubSeoCopy(kind, currentLocale);
  const isIndexable = isAutoLocalizationLocale(currentLocale);
  const canonicalPath = `/${currentLocale}/${kind}`;
  const canonicalUrl = `${SITE_URL}${canonicalPath}`;

  return {
    title: copy.title,
    description: copy.description,
    robots: isIndexable ? { index: true, follow: true } : { index: false, follow: true },
    alternates: {
      canonical: canonicalPath,
      languages: localizedAlternates(`/${kind}`),
    },
    openGraph: {
      type: 'website',
      siteName: 'LocalPatcher',
      locale: OG_LOCALE_MAP[currentLocale],
      title: copy.title,
      description: copy.description,
      url: canonicalUrl,
    },
    twitter: {
      card: 'summary',
      title: copy.title,
      description: copy.description,
    },
  };
}

/**
 * 인기(/popular) 및 최신(/latest) 우선순위 SEO 허브의 공통 서버 렌더링 레이아웃입니다.
 * 모든 내부 Link 컴포넌트에 prefetch={false}를 강제해 프리페치 비용을 차단합니다.
 */
export default function PriorityHubSection({
  kind,
  locale,
  isIndexable,
  entries,
}: PriorityHubSectionProps) {
  const copy = getPriorityHubSeoCopy(kind, locale);
  const navLabels = getPriorityHubNavLabels(locale);
  const pt = getPatcherDict(locale);
  const BadgeIcon = kind === 'popular' ? Flame : Sparkles;

  const canonicalUrl = `${SITE_URL}/${locale}/${kind}`;
  const jsonLd = {
    '@context': 'https://schema.org',
    '@graph': [
      {
        '@type': 'CollectionPage',
        name: copy.h1,
        description: copy.description,
        url: canonicalUrl,
        inLanguage: locale,
        numberOfItems: entries.length,
      },
      {
        '@type': 'BreadcrumbList',
        itemListElement: [
          {
            '@type': 'ListItem',
            position: 1,
            name: copy.breadcrumbHome,
            item: `${SITE_URL}/${locale}`,
          },
          {
            '@type': 'ListItem',
            position: 2,
            name: copy.navLabel,
            item: canonicalUrl,
          },
        ],
      },
    ],
  };

  return (
    <div className="max-w-7xl mx-auto px-6 py-10">
      {isIndexable && (
        <script
          type="application/ld+json"
          dangerouslySetInnerHTML={{ __html: JSON.stringify(jsonLd).replace(/</g, '\\u003c') }}
        />
      )}

      {/* 브레드크럼 내비게이션 */}
      <nav aria-label="Breadcrumb" className="mb-6 flex items-center gap-2 text-xs text-slate-400">
        <Link
          href={`/${locale}`}
          prefetch={false}
          className="hover:text-cyan-400 transition-colors"
        >
          {copy.breadcrumbHome}
        </Link>
        <ChevronRight className="w-3.5 h-3.5 text-slate-600" aria-hidden="true" />
        <span className="text-slate-200 font-medium" aria-current="page">
          {copy.navLabel}
        </span>
      </nav>

      {/* 허브 헤더 (검색 의도 H1 + 소개 + 노출 수 배지) */}
      <header className="mb-8 pb-6 border-b border-slate-800/80">
        <div className="flex flex-wrap items-center gap-3 mb-3">
          <div className="inline-flex items-center gap-1.5 px-3 py-1 rounded-full border border-cyan-500/30 bg-cyan-950/40 text-xs font-semibold text-cyan-400">
            <BadgeIcon className="w-3.5 h-3.5" aria-hidden="true" />
            <span>{copy.navLabel}</span>
          </div>
          <span className="text-xs font-medium text-slate-400 px-2.5 py-1 rounded-full border border-slate-800 bg-slate-900/60">
            {copy.countBadge(entries.length)}
          </span>
        </div>
        <h1 className="font-bold text-3xl sm:text-4xl tracking-tight text-white font-outfit mb-3">
          {copy.h1}
        </h1>
        <p className="text-slate-400 text-sm sm:text-base max-w-3xl leading-relaxed">
          {copy.intro}
        </p>
      </header>

      {/* 인기·최신·10개 장르 허브 빠른 전환 필 */}
      <nav aria-label={copy.switcherAriaLabel} className="mb-10 flex flex-wrap gap-2">
        <Link
          href={`/${locale}/popular`}
          prefetch={false}
          aria-current={kind === 'popular' ? 'page' : undefined}
          className={`inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-full text-xs font-semibold border transition-colors ${
            kind === 'popular'
              ? 'border-cyan-500/60 bg-cyan-500/15 text-cyan-300'
              : 'border-slate-800 bg-slate-900/40 text-slate-300 hover:border-cyan-500/40 hover:text-cyan-300'
          }`}
        >
          <Flame className="w-3.5 h-3.5" aria-hidden="true" />
          <span>{navLabels.popular}</span>
        </Link>
        <Link
          href={`/${locale}/latest`}
          prefetch={false}
          aria-current={kind === 'latest' ? 'page' : undefined}
          className={`inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-full text-xs font-semibold border transition-colors ${
            kind === 'latest'
              ? 'border-cyan-500/60 bg-cyan-500/15 text-cyan-300'
              : 'border-slate-800 bg-slate-900/40 text-slate-300 hover:border-cyan-500/40 hover:text-cyan-300'
          }`}
        >
          <Sparkles className="w-3.5 h-3.5" aria-hidden="true" />
          <span>{navLabels.latest}</span>
        </Link>
        {GENRE_HUBS.map((item) => (
          <Link
            key={item.slug}
            href={`/${locale}/genre/${item.slug}`}
            prefetch={false}
            className="px-3.5 py-1.5 rounded-full text-xs font-semibold border border-slate-800 bg-slate-900/40 text-slate-300 hover:border-cyan-500/40 hover:text-cyan-300 transition-colors"
          >
            {item.labels[locale] || item.labels.en}
          </Link>
        ))}
      </nav>

      {/* 크롤링 가능한 GameCard 그리드 (최대 120개) */}
      {entries.length > 0 ? (
        <section aria-label={copy.h1} className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-4 gap-6">
          {entries.map((entry, index) => (
            <GameCard
              key={entry.game.id}
              game={entry.game}
              trainerVersion={entry.trainerVersion}
              optionCount={entry.optionCount}
              locale={locale}
              optionsLabel={pt.optionsCount}
              priority={index === 0}
            />
          ))}
        </section>
      ) : (
        <div className="rounded-2xl border border-slate-800 bg-slate-900/40 p-10 text-center">
          <p className="text-sm text-slate-400 mb-4">{copy.emptyMessage}</p>
          <Link
            href={`/${locale}`}
            prefetch={false}
            className="inline-flex items-center px-4 py-2 rounded-xl border border-cyan-500/40 bg-cyan-500/10 text-xs font-semibold text-cyan-300 hover:bg-cyan-500/20 transition-colors"
          >
            {copy.backToHome}
          </Link>
        </div>
      )}
    </div>
  );
}
