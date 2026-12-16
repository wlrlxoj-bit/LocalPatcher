import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import ts from 'typescript';

const root = process.cwd();

async function loadSupabaseExports() {
  const source = await readFile(path.join(root, 'lib/supabase.ts'), 'utf8');
  const transpiled = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const exportsObj = {};
  vm.runInNewContext(transpiled, {
    exports: exportsObj,
    module: { exports: exportsObj },
    process: { env: {} },
    console,
    require(name) {
      if (name === '@supabase/supabase-js') return { createClient: () => null };
      if (name === 'next/cache') return { unstable_cache: (fn) => fn };
      if (name === '@/lib/patcher-cache-tags') {
        return {
          getPatcherMappingCacheTag: (id, lang) => `m:${id}:${lang}`,
          getPatcherTrainerListCacheTag: (id) => `t:${id}`,
        };
      }
      if (name === '@/lib/game-slug-aliases') {
        return {
          getNumericTrainerBaseSlug: () => null,
          hasSameNormalizedGameTitle: () => false,
          resolveStaticGameSlugAlias: () => null,
        };
      }
      throw new Error(`예상하지 않은 모듈: ${name}`);
    },
  });
  return exportsObj;
}

test('sortTrainersLatestFirst는 실시간 구간 최신 semver가 이전 날짜 태그보다 우선한다', async () => {
  const { sortTrainersLatestFirst } = await loadSupabaseExports();
  const sorted = sortTrainersLatestFirst([
    { id: 1001, version_str: 'v1.0-v20260824 Plus 30', created_at: '2026-09-14 17:35:34.462776' },
    { id: 1002, version_str: 'v1.0-v1.1 Plus 32', created_at: '2026-09-17 08:12:00.000000' },
  ]);
  assert.deepEqual(Array.from(sorted, (item) => item.id), [1002, 1001]);
});

test('sortTrainersLatestFirst는 실시간 구간 트레이너가 아카이브 백필 트레이너보다 우선한다', async () => {
  const { sortTrainersLatestFirst } = await loadSupabaseExports();
  const sorted = sortTrainersLatestFirst([
    { id: 50, version_str: 'v1.0 Plus 15', created_at: '2026-06-29T12:00:00Z' },
    { id: 40, version_str: 'v1.0-v20261103 Plus 16', created_at: '2026-11-11T09:00:00Z' },
  ]);
  assert.deepEqual(Array.from(sorted, (item) => item.id), [40, 50]);
});

test('sortTrainersLatestFirst는 아카이브 백필 구간에서 id가 낮아도 높은 버전을 우선한다', async () => {
  const { sortTrainersLatestFirst } = await loadSupabaseExports();
  const sorted = sortTrainersLatestFirst([
    { id: 900, version_str: 'v1.02 Plus 20', created_at: '2026-06-29 10:00:00' },
    { id: 100, version_str: 'v1.02-v1.16.1 Plus 35', created_at: '2026-06-28 08:00:00' },
  ]);
  assert.deepEqual(Array.from(sorted, (item) => item.id), [100, 900]);
});

test('sortTrainersLatestFirst는 created_at 생략 시 기존 버전·id 정렬 호환성을 유지한다', async () => {
  const { sortTrainersLatestFirst } = await loadSupabaseExports();
  const sorted = sortTrainersLatestFirst([
    { id: 10, version_str: 'v1.0 Plus 10' },
    { id: 20, version_str: 'v1.0-v2.1 Plus 12' },
    { id: 15, version_str: 'v1.0-v2.1.0 Plus 12' },
  ]);
  assert.deepEqual(Array.from(sorted, (item) => item.id), [20, 15, 10]);
});

test('관리자 트레이너 API와 content-eligibility는 created_at을 조회해 최신순 정렬을 공유한다', async () => {
  const [adminRouteSource, eligibilitySource] = await Promise.all([
    readFile(path.join(root, 'app/api/admin/translations/trainers/route.ts'), 'utf8'),
    readFile(path.join(root, 'lib/content-eligibility.ts'), 'utf8'),
  ]);
  assert.match(adminRouteSource, /select\('id,version_str,created_at'\)/);
  assert.match(adminRouteSource, /sortTrainersLatestFirst\(/);
  assert.doesNotMatch(adminRouteSource, /\.order\('version_str'/);
  assert.equal(
    (eligibilitySource.match(/select\('id,game_id,option_count,version_str,created_at'\)/g) ?? []).length,
    2,
    'content-eligibility의 두 trainers 조회 모두 created_at을 포함해야 합니다.',
  );
});
