import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import ts from 'typescript';

const root = process.cwd();
const read = (relPath) => readFile(path.join(root, relPath), 'utf8');
const EXPECTED_INDEXNOW_KEY = 'c7e9a4b281d6405fa3c8e2719b04d65a';

async function loadBackfillModule() {
  const source = await read('scripts/backfill-seo.ts');
  const transpiled = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  });
  const moduleExports = {};
  const moduleObj = { exports: moduleExports };
  const requireFn = createRequire(path.join(root, 'scripts', 'backfill-seo.ts'));
  vm.runInNewContext(transpiled.outputText, {
    exports: moduleExports,
    module: moduleObj,
    require: requireFn,
    process: { ...process, argv: ['node', 'test-runner'] },
    console,
    fetch,
    AbortController,
    AbortSignal,
    setTimeout,
    clearTimeout,
    Buffer,
    URL,
    globalThis: {},
  });
  return moduleObj.exports;
}

test('IndexNow 정적 공개 키 파일이 UTF-8(no BOM)으로 존재하며 robots.txt 및 미들웨어에서 차단되지 않는다', async () => {
  const keyFilePath = path.join(root, 'public', `${EXPECTED_INDEXNOW_KEY}.txt`);
  const rawBuffer = await readFile(keyFilePath);

  // UTF-8 BOM(EF BB BF) 없음을 검증한다.
  assert.equal(
    rawBuffer.length >= 3 && rawBuffer[0] === 0xef && rawBuffer[1] === 0xbb && rawBuffer[2] === 0xbf,
    false,
    'IndexNow 키 파일에 UTF-8 BOM이 포함되면 안 됩니다.',
  );
  assert.equal(rawBuffer.toString('utf8'), EXPECTED_INDEXNOW_KEY);

  const [robotsSource, middlewareSource] = await Promise.all([
    read('app/robots.ts'),
    read('middleware.ts'),
  ]);

  assert.match(robotsSource, /allow:\s*['"]\/['"]/);
  assert.doesNotMatch(robotsSource, new RegExp(EXPECTED_INDEXNOW_KEY));
  assert.doesNotMatch(robotsSource, /['"]\/\*\.txt['"]/);

  // middleware.ts matcher가 .txt 정적 자산을 우회하여 Vercel Function CPU 소모가 0인지 검증한다.
  const matcherLiteral = middlewareSource.match(/matcher:\s*\[\s*(?:\/\/[^\n]*\n\s*)*'([^']+)'/)?.[1];
  assert.ok(matcherLiteral, 'middleware.ts matcher를 찾을 수 있어야 합니다.');
  const matcherRegex = new RegExp(`^${matcherLiteral.replace(/\\\\/g, '\\')}$`);
  assert.equal(
    matcherRegex.test(`/${EXPECTED_INDEXNOW_KEY}.txt`),
    false,
    'IndexNow 공개 키 정적 파일은 middleware matcher에서 제외되어야 합니다.',
  );
});

test('backfill-seo.ts는 후속작 숫자 불일치를 엄격히 차단하고 에디션·아포스트로피 변형은 정확히 매칭한다', async () => {
  const backfill = await loadBackfillModule();

  assert.equal(typeof backfill.isStrictSteamTitleMatch, 'function');
  assert.equal(typeof backfill.buildSteamSearchCandidates, 'function');
  assert.equal(typeof backfill.buildNonDestructiveUpdatePayload, 'function');

  // 절대 오매칭되면 안 되는 후속작/전작 케이스
  assert.equal(backfill.isStrictSteamTitleMatch('Planet Zoo 2', 'Planet Zoo'), false);
  assert.equal(backfill.isStrictSteamTitleMatch('Graveyard Keeper 2', 'Graveyard Keeper'), false);
  assert.equal(backfill.isStrictSteamTitleMatch('Planet Zoo 2', 'Planet Zoo: Deluxe Edition'), false);
  assert.equal(backfill.isStrictSteamTitleMatch('Frostpunk 2', 'Frostpunk'), false);
  assert.equal(backfill.isStrictSteamTitleMatch('Subnautica 2', 'Subnautica'), false);
  assert.equal(backfill.isStrictSteamTitleMatch('Nioh 2', 'Nioh: Complete Edition'), false);
  assert.equal(backfill.isStrictSteamTitleMatch('Mega Man X', 'Mega Man 10'), false);
  assert.equal(backfill.isStrictSteamTitleMatch('Mega Man X', 'Mega Man X'), true);

  // 정상 매칭되어야 하는 에디션 접미사·대소문자·특수 아포스트로피·로마 숫자 케이스
  assert.equal(
    backfill.isStrictSteamTitleMatch('Total War: Shogun 2 Complete Edition', 'Total War: SHOGUN 2'),
    true,
  );
  assert.equal(
    backfill.isStrictSteamTitleMatch('Onimusha 2: Samurai’s Destiny', "Onimusha 2: Samurai's Destiny"),
    true,
  );
  assert.equal(
    backfill.isStrictSteamTitleMatch('Horizon Forbidden West Complete Edition', 'Horizon Forbidden West™ Complete Edition'),
    true,
  );
  assert.equal(
    backfill.isStrictSteamTitleMatch('Age of Empires II: Definitive Edition', 'Age of Empires 2'),
    true,
  );

  const candidates = backfill.buildSteamSearchCandidates('Total War: Shogun 2 Complete Edition');
  assert.ok(candidates.includes('Total War: Shogun 2 Complete Edition'));
  assert.ok(candidates.includes('Total War: Shogun 2'));
});

test('backfill-seo.ts는 비어 있는 필드만 비파괴적으로 채우며 기존 메타데이터를 덮어쓰지 않는다', async () => {
  const backfill = await loadBackfillModule();

  const existingGame = {
    id: 101,
    slug: 'elden-ring',
    title_en: 'ELDEN RING',
    title_ko: '엘든 링',
    cover_image_url: '/images/default_cover.jpg',
    description_en: 'Existing EN description',
    description_ko: '',
    description_ja: null,
    description_de: 'Existing DE description',
    description_es: '   ',
    genres: [],
    tags: ['Single-player'],
  };

  const missingLangs = Array.from(backfill.getMissingSteamLanguages(existingGame));
  assert.deepEqual(
    new Set(missingLangs),
    new Set(['en', 'ko', 'ja', 'es']),
    '이미 채워진 de는 Steam API 호출 대상에서 제외하고 genres가 비어 있으므로 en은 포함해야 합니다.',
  );

  const payload = JSON.parse(JSON.stringify(backfill.buildNonDestructiveUpdatePayload(existingGame, {
    descriptions: {
      description_en: 'New Steam EN description',
      description_ko: '새로운 한국어 설명',
      description_ja: '新しい日本語の説明',
      description_de: 'Should not overwrite DE',
      description_es: '',
    },
    genres: ['Action', 'RPG'],
    tags: ['Single-player', 'Online Co-Op'],
    titleKo: '새로운 한국어 제목',
    accessibleHeaderUrl: 'https://cdn.cloudflare.steamstatic.com/steam/apps/1245620/header.jpg',
  })));

  assert.deepEqual(payload, {
    description_ko: '새로운 한국어 설명',
    description_ja: '新しい日本語の説明',
    genres: ['Action', 'RPG'],
    cover_image_url: 'https://cdn.cloudflare.steamstatic.com/steam/apps/1245620/header.jpg',
  });
});

test('maintenance.yml 워크플로는 update-covers.ts 이후 backfill-seo.ts --limit 25를 실행한다', async () => {
  const workflow = await read('.github/workflows/maintenance.yml');
  const coverIdx = workflow.indexOf('npx tsx scripts/update-covers.ts');
  const backfillIdx = workflow.indexOf('npx tsx scripts/backfill-seo.ts --limit 25');

  assert.ok(coverIdx !== -1, 'update-covers.ts 실행 단계가 존재해야 합니다.');
  assert.ok(backfillIdx !== -1, 'backfill-seo.ts --limit 25 실행 단계가 존재해야 합니다.');
  assert.ok(backfillIdx > coverIdx, 'backfill-seo.ts는 update-covers.ts 이후에 실행되어야 합니다.');

  const backfillStepBlock = workflow.slice(backfillIdx);
  assert.match(backfillStepBlock, /NEXT_PUBLIC_SUPABASE_URL:\s*\$\{\{\s*secrets\.NEXT_PUBLIC_SUPABASE_URL\s*\}\}/);
  assert.match(backfillStepBlock, /SUPABASE_SERVICE_ROLE_KEY:\s*\$\{\{\s*secrets\.SUPABASE_SERVICE_ROLE_KEY\s*\}\}/);
});

test('selectBackfillTargets는 --limit 지정 시 Steam 커버 보유 행을 우선하고 비-Steam 후보를 주기 순환시킨다', async () => {
  const backfill = await loadBackfillModule();
  assert.equal(typeof backfill.selectBackfillTargets, 'function');

  const makeRow = (id, coverUrl) => ({
    id,
    slug: `game-${id}`,
    title_en: `Game ${id}`,
    title_ko: null,
    cover_image_url: coverUrl,
    description_en: null,
    description_ko: null,
    description_ja: null,
    description_de: null,
    description_es: null,
    genres: [],
    tags: [],
  });

  // 최신 25개(id 101..125)는 커버 없음(비-Steam 가정), 이전 5개(id 1..5) 중 2개는 Steam 커버 보유, 3개는 커버 없음
  const nonSteamNewest = Array.from({ length: 25 }, (_, i) => makeRow(101 + i, '/images/default_cover.jpg'));
  const olderSteamCovers = [
    makeRow(5, 'https://cdn.cloudflare.steamstatic.com/steam/apps/1245620/header.jpg'),
    makeRow(4, 'https://cdn.cloudflare.steamstatic.com/steam/apps/1091500/header.jpg'),
  ];
  const olderSearchable = [
    makeRow(3, '/images/default_cover.jpg'),
    makeRow(2, '/images/default_cover.jpg'),
    makeRow(1, '/images/default_cover.jpg'),
  ];
  const pool = [...nonSteamNewest, ...olderSteamCovers, ...olderSearchable];

  const day0Batch = Array.from(backfill.selectBackfillTargets(pool, 25, 0)).map((g) => g.id);
  const day2Batch = Array.from(backfill.selectBackfillTargets(pool, 25, 2)).map((g) => g.id);

  // Steam 커버 AppID가 확인된 id 5, 4가 최우선 배치되어야 한다.
  assert.deepEqual(day0Batch.slice(0, 2), [5, 4]);
  assert.deepEqual(day2Batch.slice(0, 2), [5, 4]);

  // 첫 실행(day 0)에서 밀린 오래된 후보(id 3, 2, 1)가 다음 2일 주기(day 2)에는 반드시 포함되어야 한다.
  assert.equal(day0Batch.includes(1), false);
  assert.equal(day2Batch.includes(3), true);
  assert.equal(day2Batch.includes(2), true);
  assert.equal(day2Batch.includes(1), true);
});

