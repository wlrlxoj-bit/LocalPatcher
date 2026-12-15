import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { readFile } from 'node:fs/promises';
import test from 'node:test';

const root = process.cwd();
const read = (file) => readFile(new URL(`../${file}`, import.meta.url), 'utf8');

function extractOutboxDrainScript(workflow) {
  const normalized = workflow.replace(/\r\n/g, '\n');
  const job = normalized
    .split('  drain-patcher-revalidation-outbox:\n')[1]
    ?.split('\n  crawl:')[0];
  assert.ok(job, 'drain-patcher-revalidation-outbox job이 있어야 한다');
  const script = job.split('        run: |\n')[1];
  assert.ok(script, 'drain-patcher-revalidation-outbox run 스크립트가 있어야 한다');
  return script.replace(/^          /gm, '');
}

function resolveNonWslBash() {
  if (process.platform === 'linux' || process.platform === 'darwin') {
    return existsSync('/bin/bash') ? '/bin/bash' : null;
  }
  const candidates = [
    'C:/Program Files/Git/bin/bash.exe',
    'C:/Program Files/Git/usr/bin/bash.exe',
  ];
  return candidates.find((candidate) => existsSync(candidate)) ?? null;
}

test('일반 수동 동기화는 수집 뒤 재시도 큐를 처리하고, 단일 URL 수집은 섞지 않는다', async () => {
  const workflow = await read('.github/workflows/scraper.yml');
  assert.match(workflow, /github\.event_name == 'schedule'/);
  assert.match(workflow, /github\.event_name == 'workflow_dispatch'/);
  assert.match(workflow, /github\.event\.inputs\.target_url == ''/);
  assert.match(workflow, /python scripts\/reprocess_pending_translations\.py --apply --provider gemini --limit 4/);
  assert.match(workflow, /concurrency:\s*[\s\S]*?cancel-in-progress: false/);
});

test('자동 저장·무결성 복구 작업은 비밀 인증된 내부 ISR 웹훅만 요청한다', async () => {
  const [scraper, workflow, route] = await Promise.all([
    read('scripts/scraper.py'),
    read('.github/workflows/scraper.yml'),
    read('app/api/internal/revalidate-patcher/route.ts'),
  ]);
  assert.match(scraper, /def revalidate_patcher_after_automation\(trainer_id, db=None, notify_indexnow=True\)/);
  assert.match(scraper, /Authorization.*Bearer \{PATCHER_REVALIDATE_SECRET\}/);
  assert.match(scraper, /db\.rpc\(\s*"refresh_patcher_index_and_enqueue",\s*\{\s*"p_trainer_id":\s*trainer_id\s*\}\s*\)\.execute\(\)/);
  assert.match(
    scraper,
    /if trainer_ok or any_locale_approved or trainer_inserted:\s*\n\s*revalidate_patcher_after_automation\(\s*\n?\s*trainer_id,\s*\n?\s*db=db,\s*\n?\s*notify_indexnow=\(trainer_ok or any_locale_approved\),?\s*\n?\s*\)/,
  );
  assert.match(workflow, /PATCHER_REVALIDATE_URL: https:\/\/localpatcher\.com\/api\/internal\/revalidate-patcher/);
  assert.ok((workflow.match(/PATCHER_REVALIDATE_SECRET: \$\{\{ secrets\.PATCHER_REVALIDATE_SECRET \}\}/g) || []).length >= 2);
  assert.match(route, /timingSafeEqual/);
  assert.match(route, /authorization\?\.startsWith\('Bearer '\)/);
  assert.match(route, /typeof trainerId !== 'number' \|\| !Number\.isSafeInteger\(trainerId\) \|\| trainerId <= 0/);
  assert.match(route, /revalidatePatcherForTrainer/);
  assert.match(route, /private, no-store/);
});

test('작업 번역 승인도 반환된 trainer id를 사용해 ISR을 즉시 무효화한다', async () => {
  const route = await read('app/api/admin/translations/approve/route.ts');
  assert.match(route, /requireTranslationAdmin\(request\)/);
  assert.match(route, /approve_translation_job/);
  assert.match(route, /Number\.isSafeInteger\(trainerId\) && trainerId > 0/);
  assert.match(route, /await revalidatePatcherForTrainer\(client, trainerId\)/);
  assert.match(route, /try \{\s*await revalidatePatcherForTrainer\(client, trainerId\);\s*\} catch \{/s);
  assert.match(route, /console\.error\('Patcher ISR revalidation failed after translation approval'\)/);
  assert.doesNotMatch(route, /console\.error\([^)]*error/);
  assert.ok(route.indexOf('return NextResponse.json(data)') > route.indexOf("console.error('Patcher ISR revalidation failed after translation approval')"));
});

test('outbox drain 워크플로는 402/502/503/504 및 연결 지연을 경고로 유예하고 401/500은 실패시킨다', async () => {
  const workflow = await read('.github/workflows/scraper.yml');
  const script = extractOutboxDrainScript(workflow);

  assert.doesNotMatch(script, /curl[^\n]*--fail/);
  assert.match(script, /--write-out '%\{http_code\}'/);
  assert.match(script, /2\[0-9\]\[0-9\]\)/);
  assert.match(script, /402\|502\|503\|504\)/);
  assert.match(script, /6\|7\|28\)/);
  assert.match(script, /echo "::warning::\[OUTBOX_DRAIN_DEFERRED\] status=\$\{HTTP_STATUS\}"/);
  assert.match(script, /\[OUTBOX_DRAIN_FAILED\] status=\$\{HTTP_STATUS\}/);

  const bashPath = resolveNonWslBash();
  if (!bashPath) {
    return;
  }

  const runWithMockCurl = ({ httpStatus, body = '', curlExit = 0 }) => {
    const mockPrelude = [
      'set -e',
      'curl() {',
      '  local out=""',
      '  while [ "$#" -gt 0 ]; do',
      '    if [ "$1" = "--output" ]; then out="$2"; shift 2; continue; fi',
      '    shift',
      '  done',
      '  if [ -n "$out" ]; then printf "%s" "$MOCK_BODY" > "$out"; fi',
      '  if [ -n "$MOCK_STATUS" ]; then printf "%s" "$MOCK_STATUS"; fi',
      '  return "$MOCK_CURL_EXIT"',
      '}',
    ].join('\n');

    return spawnSync(bashPath, ['--noprofile', '--norc', '-c', `${mockPrelude}\n${script}`], {
      encoding: 'utf8',
      env: {
        ...process.env,
        PATCHER_REVALIDATE_OUTBOX_URL: 'https://localpatcher.com/api/internal/drain-patcher-revalidation-outbox',
        PATCHER_REVALIDATE_SECRET: 'test-secret',
        MOCK_STATUS: httpStatus,
        MOCK_BODY: body,
        MOCK_CURL_EXIT: String(curlExit),
      },
      timeout: 5000,
    });
  };

  for (const status of ['200', '204']) {
    const ok = runWithMockCurl({ httpStatus: status, body: '{"drained":2}' });
    assert.equal(ok.status, 0, `HTTP ${status}는 종료 코드 0이어야 한다`);
    assert.equal(ok.stdout, '{"drained":2}');
  }

  for (const status of ['402', '502', '503', '504']) {
    const deferred = runWithMockCurl({ httpStatus: status, body: 'DEPLOYMENT_DISABLED' });
    assert.equal(deferred.status, 0, `HTTP ${status}는 유예 후 종료 코드 0이어야 한다`);
    assert.match(deferred.stdout, new RegExp(`::warning::\\[OUTBOX_DRAIN_DEFERRED\\] status=${status}`));
  }

  for (const curlExit of [6, 7, 28]) {
    const networkDeferred = runWithMockCurl({ httpStatus: '000', body: '', curlExit });
    assert.equal(networkDeferred.status, 0, `curl 종료 ${curlExit}는 유예 후 종료 코드 0이어야 한다`);
    assert.match(networkDeferred.stdout, /::warning::\[OUTBOX_DRAIN_DEFERRED\] status=000/);
  }

  for (const status of ['400', '401', '403', '404', '500']) {
    const failed = runWithMockCurl({ httpStatus: status, body: `err_${status}` });
    assert.equal(failed.status, 1, `HTTP ${status}는 종료 코드 1이어야 한다`);
    assert.match(failed.stderr, new RegExp(`\\[OUTBOX_DRAIN_FAILED\\] status=${status}`));
    assert.match(failed.stderr, new RegExp(`err_${status}`));
  }
});
