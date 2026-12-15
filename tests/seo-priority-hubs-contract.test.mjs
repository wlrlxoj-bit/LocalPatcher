import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import test from 'node:test';
import { promisify } from 'node:util';
import vm from 'node:vm';
import ts from 'typescript';

const execFileAsync = promisify(execFile);
const root = process.cwd();
const read = (file) => readFile(path.join(root, file), 'utf8');

const plain = (value) => JSON.parse(JSON.stringify(value));

/** `<Link ...>` 여는 태그 문자열을 모두 추출합니다. */
function extractLinkOpenTags(source) {
  return source.match(/<Link\b[\s\S]*?>/g) ?? [];
}

/** TypeScript/TSX 모듈을 메모리에서 트랜스파일해 실행합니다. */
async function loadTsModule(file, dependencies = {}) {
  const source = await read(file);
  const compiled = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      jsx: ts.JsxEmit.ReactJSX,
    },
  }).outputText;

  const jsx = (type, props, key) => ({ type, props, key });
  const moduleRecord = { exports: {} };
  vm.runInNewContext(
    compiled,
    {
      module: moduleRecord,
      exports: moduleRecord.exports,
      process: { env: {} },
      require(specifier) {
        if (specifier === 'react/jsx-runtime') {
          return { jsx, jsxs: jsx, Fragment: 'fragment' };
        }
        if (Object.hasOwn(dependencies, specifier)) {
          return dependencies[specifier];
        }
        throw new Error(`예상하지 않은 의존성: ${specifier}`);
      },
    },
    { filename: file },
  );
  return moduleRecord.exports;
}

test('1. hubs.ts는 popular·latest 허브의 5개 언어 SEO 카피와 내비게이션 라벨을 정확히 제공한다', async () => {
  const script = `
    import {
      PRIORITY_HUB_LIMIT,
      PRIORITY_HUB_KINDS,
      getPriorityHubSeoCopy,
      getPriorityHubNavLabels,
    } from './lib/i18n/hubs.ts';

    const locales = ['ko', 'ja', 'de', 'es', 'en'];
    const copyByKind = Object.fromEntries(
      PRIORITY_HUB_KINDS.map((kind) => [
        kind,
        Object.fromEntries(locales.map((locale) => {
          const copy = getPriorityHubSeoCopy(kind, locale);
          return [locale, { ...copy, sampleBadge: copy.countBadge(120) }];
        })),
      ]),
    );
    const navByLocale = Object.fromEntries(
      locales.map((locale) => [locale, getPriorityHubNavLabels(locale)]),
    );

    console.log(JSON.stringify({
      limit: PRIORITY_HUB_LIMIT,
      kinds: PRIORITY_HUB_KINDS,
      copyByKind,
      navByLocale,
    }));
  `;

  const { stdout } = await execFileAsync(
    process.execPath,
    ['--experimental-strip-types', '--input-type=module', '-e', script],
    { cwd: root },
  );
  const parsed = JSON.parse(stdout);

  assert.equal(parsed.limit, 120, '우선순위 허브 최대 노출 개수는 120개여야 합니다.');
  assert.deepEqual(parsed.kinds, ['popular', 'latest']);

  assert.equal(parsed.copyByKind.popular.ko.title, '인기 PC 게임 트레이너 한글 패치 TOP 120 — LocalPatcher');
  assert.equal(parsed.copyByKind.popular.ko.h1, '인기 게임 트레이너 한글 패치');
  assert.equal(parsed.copyByKind.popular.ko.navLabel, '인기 트레이너');

  assert.equal(parsed.copyByKind.latest.ko.title, '최신 게임 트레이너 한글 패치 업데이트 — LocalPatcher');
  assert.equal(parsed.copyByKind.latest.ko.h1, '최신 트레이너 한글 패치');
  assert.equal(parsed.copyByKind.latest.ko.navLabel, '최신 업데이트');

  for (const kind of ['popular', 'latest']) {
    for (const locale of ['ko', 'ja', 'de', 'es', 'en']) {
      const copy = parsed.copyByKind[kind][locale];
      assert.ok(copy.title && copy.description && copy.h1 && copy.intro && copy.navLabel && copy.sampleBadge);
      assert.equal(parsed.navByLocale[locale][kind], copy.navLabel);
      if (locale !== 'en') {
        assert.notEqual(copy.title, parsed.copyByKind[kind].en.title, `${kind}/${locale} 제목이 현지화되어야 합니다.`);
        assert.notEqual(copy.h1, parsed.copyByKind[kind].en.h1, `${kind}/${locale} H1이 현지화되어야 합니다.`);
      }
    }
  }
});

test('2. hubs.ts 정렬·중복 제거·상위 120 제한·최소 카드 필드 직렬화 계약을 검증한다', async () => {
  const hubs = await loadTsModule('lib/i18n/hubs.ts');
  const aliases = await loadTsModule('lib/game-slug-aliases.ts');

  const popularFixtures = [
    {
      id: 1,
      slug: 'non-pop-high-dl',
      title_en: 'Non Pop High DL',
      title_ko: '비인기 고다운로드',
      cover_image_url: '/1.jpg',
      anti_cheat: 'none',
      is_popular: false,
      popularity_index: 1,
      download_count: 99999,
      trainers: [{ id: 500, version_str: 'v1.0', option_count: 10 }],
    },
    {
      id: 2,
      slug: 'pop-null-idx-low-dl',
      title_en: 'Pop Null Idx Low DL',
      title_ko: '인기 인덱스없음 저다운',
      cover_image_url: '/2.jpg',
      anti_cheat: 'none',
      is_popular: true,
      popularity_index: null,
      download_count: 20,
      trainers: [{ id: 10, version_str: 'v1.0', option_count: 5 }],
    },
    {
      id: 3,
      slug: 'pop-null-idx-high-dl',
      title_en: 'Pop Null Idx High DL',
      title_ko: '인기 인덱스없음 고다운',
      cover_image_url: '/3.jpg',
      anti_cheat: 'none',
      is_popular: true,
      popularity_index: undefined,
      download_count: 300,
      trainers: [{ id: 5, version_str: 'v1.0', option_count: 5 }],
    },
    {
      id: 4,
      slug: 'pop-idx-2',
      title_en: 'Pop Idx 2',
      title_ko: '인기 2위',
      cover_image_url: '/4.jpg',
      anti_cheat: 'none',
      is_popular: true,
      popularity_index: 2,
      download_count: 1,
      trainers: [{ id: 1, version_str: 'v1.0', option_count: 5 }],
    },
    {
      id: 5,
      slug: 'pop-idx-1',
      title_en: 'Pop Idx 1',
      title_ko: '인기 1위',
      cover_image_url: '/5.jpg',
      anti_cheat: 'EAC',
      is_popular: true,
      popularity_index: 1,
      download_count: 0,
      trainers: [{ id: 2, version_str: 'v1.0', option_count: 5 }],
    },
    {
      id: 6,
      slug: 'non-pop-tie-dl-older-trainer',
      title_en: 'Tie DL Older Trainer',
      title_ko: '동일다운 구트레이너',
      cover_image_url: '/6.jpg',
      anti_cheat: 'none',
      is_popular: false,
      popularity_index: null,
      download_count: 50,
      trainers: [{ id: 100, version_str: 'v1.0', option_count: 5 }],
    },
    {
      id: 7,
      slug: 'non-pop-tie-dl-newer-trainer',
      title_en: 'Tie DL Newer Trainer',
      title_ko: '동일다운 신트레이너',
      cover_image_url: '/7.jpg',
      anti_cheat: 'none',
      is_popular: false,
      popularity_index: null,
      download_count: 50,
      trainers: [{ id: 250, version_str: 'v1.2', option_count: 8 }],
    },
  ];

  const sortedPopular = hubs.sortPopularHubGames(popularFixtures);
  assert.deepEqual(
    plain(sortedPopular.map((g) => g.id)),
    [5, 4, 3, 2, 1, 7, 6],
    'popular 정렬은 is_popular desc -> popularity_index asc(nulls last) -> download_count desc -> max trainer id desc 순서여야 합니다.',
  );

  // latest 정렬: 최신 trainer.id 내림차순, 동률 시 game.id 내림차순
  const latestFixtures = [
    { ...popularFixtures[0], id: 10, trainers: [{ id: 40, version_str: 'v1.0', option_count: 4 }] },
    { ...popularFixtures[0], id: 3, trainers: [{ id: 999, version_str: 'v2.0', option_count: 12 }] },
    { ...popularFixtures[0], id: 25, trainers: [{ id: 40, version_str: 'v1.0', option_count: 4 }] },
  ];
  const sortedLatest = hubs.sortLatestHubGames(latestFixtures);
  assert.deepEqual(
    plain(sortedLatest.map((g) => g.id)),
    [3, 25, 10],
    'latest 정렬은 최신 trainer.id desc -> game.id desc 순서여야 합니다.',
  );

  // 상위 120개 제한 검증
  const manyGames = Array.from({ length: 150 }, (_, index) => ({
    ...popularFixtures[0],
    id: index + 1,
    slug: `game-${index + 1}`,
    trainers: [{ id: (index + 1) * 10, version_str: 'v1.0', option_count: 6 }],
  }));
  assert.equal(hubs.sortPopularHubGames(manyGames).length, 120);
  assert.equal(hubs.sortLatestHubGames(manyGames).length, 120);
  assert.equal(hubs.sortLatestHubGames(manyGames)[0].id, 150);

  // canonical slug 중복 제거 및 별칭 트레이너 병합 검증
  const dedupInput = [
    {
      ...popularFixtures[0],
      id: 100,
      slug: 'same-game',
      title_en: 'Same Game',
      trainers: [{ id: 10, version_str: 'v1.0', option_count: 5 }],
    },
    {
      ...popularFixtures[0],
      id: 101,
      slug: 'same-game-trainer-123456',
      title_en: 'Same Game Trainer',
      trainers: [{ id: 950, version_str: 'v2.0', option_count: 9 }],
    },
    {
      ...popularFixtures[0],
      id: 102,
      slug: 'zero-option-game',
      title_en: 'Zero Option Game',
      trainers: [{ id: 999, version_str: 'v1.0', option_count: 0 }],
    },
  ];
  const deduped = hubs.deduplicateEligibleHubGames(
    dedupInput,
    new Set(['same-game', 'zero-option-game']),
    aliases.canonicalizeListedGameSlug,
  );
  assert.equal(deduped.length, 1);
  assert.equal(deduped[0].slug, 'same-game');
  assert.equal(hubs.getMaxTrainerId(deduped[0]), 950, '별칭 행의 최신 트레이너 ID가 병합되어야 합니다.');

  // 무거운 미사용 필드 제거 검증
  const heavyGame = {
    ...popularFixtures[4],
    title_ja: 'ゲーム',
    genres: ['Action', 'RPG'],
    tags: ['Soulslike'],
    description_en: 'X'.repeat(5000),
    fling_url: 'https://flingtrainer.com/trainer/test/',
  };
  const minimalCard = hubs.toMinimalHubCardGame(heavyGame);
  assert.deepEqual(plain(Object.keys(minimalCard).sort()), [
    'anti_cheat',
    'cover_image_url',
    'id',
    'slug',
    'title_en',
    'title_ja',
    'title_ko',
  ]);
});

test('3. /popular(3일)·/latest(2일) 라우트와 PriorityHubSection은 ISR·prefetch={false}·/en noindex·JSON-LD·캐시 재사용을 준수한다', async () => {
  const [popularSource, latestSource, sectionSource, supabaseSource] = await Promise.all([
    read('app/[locale]/popular/page.tsx'),
    read('app/[locale]/latest/page.tsx'),
    read('components/PriorityHubSection.tsx'),
    read('lib/supabase.ts'),
  ]);

  for (const [label, source, expectedRevalidate] of [
    ['popular/page.tsx', popularSource, 259200],
    ['latest/page.tsx', latestSource, 172800],
  ]) {
    assert.match(source, new RegExp(`export const revalidate = ${expectedRevalidate};`), `${label} revalidate = ${expectedRevalidate} 누락`);
    assert.match(source, /export async function generateStaticParams\(\)/, `${label} generateStaticParams 누락`);
    assert.match(source, /AUTO_LOCALIZATION_LOCALES\.map\(\(locale\) => \(\{ locale \}\)\)/, `${label} 4개 색인 로케일 정적 파라미터 계약 누락`);
    assert.match(source, /getGamesWithTrainers\(\)/, `${label} 기존 목록 캐시 재사용 누락`);
    assert.match(source, /getEligiblePatcherSlugsForListedGames\(/, `${label} 자격 슬러그 재사용 누락`);
    assert.doesNotMatch(source, /unstable_cache/, `${label}에 새 unstable_cache 키를 추가하면 안 됩니다.`);
  }
  assert.doesNotMatch(sectionSource, /unstable_cache/);
  assert.equal(
    (supabaseSource.match(/unstable_cache\(/g) ?? []).length,
    6,
    'lib/supabase.ts의 unstable_cache 호출 수는 기존 6개에서 늘어나면 안 됩니다.',
  );
  assert.match(supabaseSource, /download_count:\s*game\.download_count/);

  // 모든 <Link>에 prefetch={false} 확인
  for (const [file, source, minLinks] of [
    ['components/PriorityHubSection.tsx', sectionSource, 5],
    ['app/[locale]/popular/page.tsx', popularSource, 0],
    ['app/[locale]/latest/page.tsx', latestSource, 0],
  ]) {
    const links = extractLinkOpenTags(source);
    assert.ok(links.length >= minLinks, `${file}의 <Link> 수가 예상(${minLinks})보다 적습니다.`);
    for (const tag of links) {
      assert.match(tag, /\bprefetch=\{false\}/, `${file}의 <Link>에 prefetch={false} 누락: ${tag}`);
    }
  }

  // JSON-LD @graph (CollectionPage + BreadcrumbList) 및 \u003c 이스케이프 확인
  assert.match(sectionSource, /'@type':\s*'CollectionPage'/);
  assert.match(sectionSource, /'@type':\s*'BreadcrumbList'/);
  assert.match(sectionSource, /'@graph':\s*\[/);
  assert.match(sectionSource, /\.replace\(\/<\/g,\s*'\\\\u003c'\)/);

  // generateMetadata 및 렌더링 런타임 검증 (/en noindex vs ko/ja/de/es index + JSON-LD 유무)
  const hubs = await loadTsModule('lib/i18n/hubs.ts');
  const genres = await loadTsModule('lib/i18n/genres.ts');
  const site = await loadTsModule('lib/site.ts');
  const sectionMod = await loadTsModule('components/PriorityHubSection.tsx', {
    react: { default: {} },
    'next/link': { default: 'Link' },
    'lucide-react': { ChevronRight: 'ChevronRight', Flame: 'Flame', Sparkles: 'Sparkles' },
    '@/components/GameCard': { default: 'GameCard' },
    '@/lib/content-eligibility': {
      isAutoLocalizationLocale: (loc) => ['ko', 'ja', 'de', 'es'].includes(loc),
    },
    '@/lib/i18n/index': {
      getPatcherDict: () => ({ optionsCount: '개 옵션' }),
    },
    '@/lib/i18n/genres': genres,
    '@/lib/i18n/hubs': hubs,
    '@/lib/site': site,
  });

  for (const kind of ['popular', 'latest']) {
    const enMeta = sectionMod.buildPriorityHubMetadata(kind, 'en');
    assert.deepEqual(plain(enMeta.robots), { index: false, follow: true });

    for (const locale of ['ko', 'ja', 'de', 'es']) {
      const meta = sectionMod.buildPriorityHubMetadata(kind, locale);
      assert.deepEqual(plain(meta.robots), { index: true, follow: true });
      assert.equal(meta.alternates.canonical, `/${locale}/${kind}`);
      assert.equal(meta.alternates.languages.ko, `${site.SITE_URL}/ko/${kind}`);
      assert.equal(meta.alternates.languages['x-default'], `${site.SITE_URL}/ko/${kind}`);
      assert.equal('en' in meta.alternates.languages, false);
      assert.equal(meta.openGraph.url, `${site.SITE_URL}/${locale}/${kind}`);
    }

    const walk = (node) =>
      Array.isArray(node)
        ? node.flatMap(walk)
        : node && typeof node === 'object'
          ? [node, ...walk(node.props?.children)]
          : [];

    const koTree = sectionMod.default({
      kind,
      locale: 'ko',
      isIndexable: true,
      entries: [
        {
          game: {
            id: 1,
            slug: 'elden-ring',
            title_en: 'Elden Ring',
            title_ko: '엘든 링',
            cover_image_url: '/er.jpg',
            anti_cheat: 'EAC',
          },
          trainerVersion: 'v1.10',
          optionCount: 35,
        },
      ],
    });
    const koNodes = walk(koTree);
    const scripts = koNodes.filter((n) => n.type === 'script');
    assert.equal(scripts.length, 1, '색인 로케일은 JSON-LD 스크립트를 1개 렌더링해야 합니다.');
    assert.ok(scripts[0].props.dangerouslySetInnerHTML.__html.includes('"CollectionPage"'));
    assert.ok(scripts[0].props.dangerouslySetInnerHTML.__html.includes('"BreadcrumbList"'));

    const linkHrefs = koNodes.filter((n) => n.type === 'Link').map((n) => n.props.href);
    assert.ok(linkHrefs.includes('/ko'), '브레드크럼 홈 링크가 있어야 합니다.');
    assert.ok(linkHrefs.includes('/ko/popular'), '인기 허브 스위처 필이 있어야 합니다.');
    assert.ok(linkHrefs.includes('/ko/latest'), '최신 허브 스위처 필이 있어야 합니다.');
    assert.ok(linkHrefs.includes('/ko/genre/action'), '10개 장르 허브 스위처 필이 포함되어야 합니다.');

    const enTree = sectionMod.default({
      kind,
      locale: 'en',
      isIndexable: false,
      entries: [],
    });
    const enScripts = walk(enTree).filter((n) => n.type === 'script');
    assert.equal(enScripts.length, 0, '/en 비색인 로케일은 JSON-LD를 내보내지 않아야 합니다.');
  }
});

test('4. Header·Footer·홈·Sitemap 내부 링크 퍼널이 /popular·/latest를 prefetch={false} 및 priority 0.9로 연결한다', async () => {
  const [headerSource, footerSource, homeSource, sitemapSource] = await Promise.all([
    read('layouts/Header.tsx'),
    read('layouts/Footer.tsx'),
    read('app/[locale]/page.tsx'),
    read('app/sitemap.ts'),
  ]);

  // Header: 데스크톱 + 모바일 드로어 모두 /popular·/latest 포함 및 모든 <Link> prefetch={false}
  assert.ok((headerSource.match(/\/\$\{locale\}\/popular/g) ?? []).length >= 2);
  assert.ok((headerSource.match(/\/\$\{locale\}\/latest/g) ?? []).length >= 2);
  for (const tag of extractLinkOpenTags(headerSource)) {
    assert.match(tag, /\bprefetch=\{false\}/, `Header <Link>에 prefetch={false} 누락: ${tag}`);
  }

  // Footer: /popular·/latest 포함 및 모든 <Link> prefetch={false}
  assert.match(footerSource, /\/\$\{locale\}\/popular/);
  assert.match(footerSource, /\/\$\{locale\}\/latest/);
  for (const tag of extractLinkOpenTags(footerSource)) {
    assert.match(tag, /\bprefetch=\{false\}/, `Footer <Link>에 prefetch={false} 누락: ${tag}`);
  }

  // 홈: 장르 허브 바 맨 앞에 /popular·/latest 필 배치 및 모든 <Link> prefetch={false}
  const popIdx = homeSource.indexOf('/${currentLocale}/popular');
  const latIdx = homeSource.indexOf('/${currentLocale}/latest');
  const genreIdx = homeSource.indexOf('/${currentLocale}/genre/${hub.slug}');
  assert.ok(popIdx > 0 && latIdx > popIdx && genreIdx > latIdx, '홈 허브 내비게이션 바 맨 앞에 Popular -> Latest -> Genre 순서로 배치되어야 합니다.');
  for (const tag of extractLinkOpenTags(homeSource)) {
    assert.match(tag, /\bprefetch=\{false\}/, `홈 <Link>에 prefetch={false} 누락: ${tag}`);
  }

  // Sitemap: 실제 sitemap() 실행 검증 (4개 색인 로케일 × 2개 허브 = 8개 URL, priority 0.9, daily, hreflang + x-default)
  const site = await loadTsModule('lib/site.ts');
  const genres = await loadTsModule('lib/i18n/genres.ts');
  const hubs = await loadTsModule('lib/i18n/hubs.ts');
  const sitemapMod = await loadTsModule('app/sitemap.ts', {
    '@/lib/site': site,
    '@/lib/content-eligibility': {
      AUTO_LOCALIZATION_LOCALES: ['ko', 'ja', 'de', 'es'],
      getPatcherSitemapSnapshotEntries: async () => [],
    },
    '@/lib/i18n/genres': genres,
    '@/lib/i18n/hubs': hubs,
  });

  const entries = await sitemapMod.default();
  const priorityHubEntries = entries.filter((entry) => /\/(popular|latest)$/.test(entry.url));
  assert.equal(priorityHubEntries.length, 8, '4개 색인 로케일 × 2개 허브 = 8개 URL이 포함되어야 합니다.');
  for (const entry of priorityHubEntries) {
    assert.equal(entry.priority, 0.9);
    assert.equal(entry.changeFrequency, 'daily');
    assert.doesNotMatch(entry.url, /\/en\/(popular|latest)$/);
    assert.ok(entry.alternates?.languages?.ko);
    assert.ok(entry.alternates?.languages?.ja);
    assert.ok(entry.alternates?.languages?.de);
    assert.ok(entry.alternates?.languages?.es);
    assert.equal(entry.alternates?.languages?.['x-default'], entry.alternates?.languages?.ko);
    assert.equal('en' in (entry.alternates?.languages ?? {}), false);
  }
});
