-- 실시간 수집 구간(2026-07-01 UTC 이후)과 아카이브 백필 구간을 구분해
-- 6개 핵심 RPC 전체의 최신 트레이너 판정 기준을 lib/supabase.ts와 단일 규칙으로 통일한다.
-- 2026-06-28~29 초기 백필(아카이브)은 구버전들이 역순 삽입되었으므로 버전 끝점 비교가 필요하지만,
-- 2026-07-01 이후 실시간 수집은 FLiNG 최신 바이너리를 시간순으로 적재하므로
-- v2026xxxx 날짜 태그와 v1.1/v2.1 semver 혼용 시에도 실시간 최신 created_at이 우선해야 한다.
begin;

-- 트레이너 version_str의 마지막 v 버전 토큰을 비교 가능한 numeric[] 배열로 정규화한다.
create or replace function public.trainer_version_parts(p_version_str text)
returns numeric[]
language sql
immutable
set search_path = ''
as $$
  select coalesce(
    pg_catalog.string_to_array(
      nullif(
        pg_catalog.regexp_replace(
          coalesce((pg_catalog.regexp_match(coalesce(p_version_str, ''), '.*v([0-9]+(?:[.][0-9]+)*)', 'i'))[1], '0'),
          '(?:[.]0)+$',
          ''
        ),
        '0'
      ),
      '.'
    )::numeric[],
    '{}'::numeric[]
  );
$$;

-- 1. noindex 안전 재큐잉 RPC: 실시간 수집 구간 우선 + trainer_version_parts 정렬로 최신 트레이너를 선택한다.
create or replace function public.requeue_safe_noindex_translation_candidates(
  p_limit integer default 100
)
returns table(queued_count integer, preserved_count integer)
language plpgsql
security definer
set search_path = ''
as $$
declare
  selected_count integer := 0;
  changed_count integer := 0;
begin
  if auth.role() <> 'service_role' or p_limit is null or p_limit not between 1 and 500 then
    raise exception 'SAFE_NOINDEX_REQUEUE_UNAUTHORIZED_OR_INVALID_LIMIT'
      using errcode = 'P0001';
  end if;

  -- 화면·사이트맵과 동일하게 실시간 구간(created_at >= 2026-07-01) 우선,
  -- 이후 버전 끝점과 id 역순으로 최신 trainer를 선택한다. 엘든 링은 canonical/source 게임을 병합한다.
  with game_groups as (
    select game.id as requested_game_id,
           case when game.slug = 'elden-ring' then array[game.id, source_game.id]
                else array[game.id] end as trainer_game_ids
      from public.games game
      left join public.games source_game
        on game.slug = 'elden-ring'
       and source_game.slug = 'elden-ring-shadow-of-the-erdtree-trainer-1768067282'
  ), trainer_versions as (
    select groups.requested_game_id,
           trainer.id as trainer_id,
           trainer.option_count,
           trainer.version_str,
           trainer.created_at
      from game_groups groups
      join public.trainers trainer on trainer.game_id = any(groups.trainer_game_ids)
  ), ranked_trainers as (
    select versioned.requested_game_id,
           versioned.trainer_id,
           versioned.option_count,
           row_number() over (
             partition by versioned.requested_game_id
             order by
               case when versioned.created_at >= timestamp '2026-07-01 00:00:00' then 1 else 0 end desc,
               case when versioned.created_at >= timestamp '2026-07-01 00:00:00' then versioned.created_at else null end desc nulls last,
               public.trainer_version_parts(versioned.version_str) desc,
               versioned.trainer_id desc
           ) as latest_rank
      from trainer_versions versioned
  ), latest_trainers as (
    select requested_game_id, trainer_id
      from ranked_trainers
     where latest_rank = 1
       and option_count > 0
  ), safe_candidates as (
    -- canonical 엘든 링과 legacy source 행이 같은 최신 trainer를 가리킬 수 있다.
    -- retry queue PK마다 정확히 한 행만 upsert하도록 여기서 먼저 중복을 없앤다.
    select distinct latest.trainer_id, locale.language_code
      from latest_trainers latest
      cross join (values ('ko'::text), ('ja'::text), ('de'::text), ('es'::text)) locale(language_code)
     where not exists (
       -- 승인된 완전/불완전 매핑 모두 보호한다. 불완전 승인본을 자동 초안으로
       -- 바꾸면 사람이 검수한 원문과 복구 이력을 훼손할 수 있다.
       select 1 from public.translation_mappings mapping
        where mapping.trainer_id = latest.trainer_id
          and mapping.language_code = locale.language_code
          and (mapping.is_approved = true or mapping.translation_provider = 'manual')
     )
       and not exists (
       -- 빈 행 또는 자동 pending/rejected만 안전 후보이다. legacy/알 수 없는 상태는
       -- 자동으로 덮어쓰지 않고 운영 검토 대상으로 남긴다.
       select 1 from public.translation_mappings mapping
        where mapping.trainer_id = latest.trainer_id
          and mapping.language_code = locale.language_code
          and not (
            mapping.translation_provider is distinct from 'manual'
            and (
              mapping.translation_status in ('pending', 'rejected')
              or coalesce(btrim(mapping.original_text), '') = ''
              or coalesce(btrim(mapping.translated_text), '') = ''
            )
          )
        )
       and not exists (
       -- 이미 작업자가 claim한 lease, 미래 재시도, quota 대기, 차단 항목은 후보
       -- 단계에서 제외한다. 여러 청크 실행 중 같은 PK를 계속 세지 않게 한다.
       select 1 from public.translation_retry_queue queue
        where queue.trainer_id = latest.trainer_id
          and queue.language_code = locale.language_code
          and (
            queue.state = 'blocked'
            or (queue.state = 'ready' and queue.next_retry_at > now())
            or (queue.state = 'deferred' and queue.next_retry_at > now())
            or (queue.state = 'deferred' and queue.last_failure_code = 'TRANSLATION_QUOTA')
            -- 이 명시 복구가 이미 준비한 항목도 다음 청크에서 반복하지 않는다.
            or (queue.state = 'ready' and queue.last_failure_code = 'NOINDEX_SAFE_RECOVERY')
          )
       )
     order by latest.trainer_id desc, locale.language_code
     limit p_limit
  ), upserted as (
    insert into public.translation_retry_queue as queue (
      trainer_id, language_code, state, next_retry_at, last_failure_code
    )
    select candidate.trainer_id, candidate.language_code, 'ready', now(), 'NOINDEX_SAFE_RECOVERY'
      from safe_candidates candidate
    on conflict (trainer_id, language_code) do update
      set state = 'ready',
          next_retry_at = now(),
          last_failure_code = 'NOINDEX_SAFE_RECOVERY',
          updated_at = now()
      where not (
        -- 방어적 이중 보호: 후보 조회와 충돌 갱신 사이에 상태가 바뀌어도 보존한다.
        (queue.state = 'ready' and queue.next_retry_at > now())
        or (queue.state = 'deferred' and queue.next_retry_at > now())
        or queue.state = 'blocked'
        or (queue.state = 'deferred' and queue.last_failure_code = 'TRANSLATION_QUOTA')
      )
    returning 1
  )
  select (select count(*)::integer from safe_candidates), (select count(*)::integer from upserted)
    into selected_count, changed_count;

  return query select changed_count, greatest(selected_count - changed_count, 0);
end;
$$;

-- 2. 무결성 복구 적용 RPC: 최신 트레이너 판정에 실시간 구간 우선 규칙을 적용한다.
create or replace function public.apply_translation_integrity_recovery_v2(
  p_trainer_id bigint,
  p_lease_token uuid,
  p_batch jsonb
)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
  queue_row public.translation_integrity_recovery_queue%rowtype;
  current_trainer public.trainers%rowtype;
  latest_trainer_id bigint;
  item jsonb;
  mapping jsonb;
  source jsonb;
  lease_checked_at timestamptz;
  applied_count integer := 0;
begin
  if auth.role() <> 'service_role'
     or p_trainer_id is null
     or p_lease_token is null
     or p_batch is null
     or jsonb_typeof(p_batch) is distinct from 'array' then
    raise exception 'invalid integrity recovery input';
  end if;
  if coalesce(jsonb_array_length(p_batch), 0) not between 1 and 64 then
    raise exception 'invalid integrity recovery input';
  end if;
  if exists (
    select 1 from jsonb_array_elements(p_batch) input(value)
     where jsonb_typeof(value->'mapping') <> 'object'
        or jsonb_typeof(value->'source') <> 'object'
        or coalesce(value->'mapping'->>'trainer_id','') <> p_trainer_id::text
        or coalesce(value->'mapping'->>'language_code','') not in ('ko','ja','de','es')
        or coalesce(value->'mapping'->>'offset_dec','') !~ '^(0|[1-9][0-9]*)$'
        or coalesce(value->'mapping'->>'max_char_len','') !~ '^[1-9][0-9]*$'
        or coalesce(value->'mapping'->>'encoding','') not in ('ASCII','UTF-8','UTF-16LE')
        or nullif(value->'mapping'->>'original_text','') is null
        or nullif(value->'mapping'->>'translated_text','') is null
        or coalesce(value->'mapping'->>'translation_provider','') not in ('azure','gemini','openai_paid')
        or value->'source'->>'offset_dec' is distinct from value->'mapping'->>'offset_dec'
        or value->'source'->>'encoding' is distinct from value->'mapping'->>'encoding'
        or value->'source'->>'max_char_len' is distinct from value->'mapping'->>'max_char_len'
        or value->'source'->>'original_text' is distinct from value->'mapping'->>'original_text'
  ) then raise exception 'invalid integrity recovery batch'; end if;
  if exists (
    select 1 from jsonb_array_elements(p_batch) input(value)
     where (value->'mapping'->>'offset_dec')::numeric > 2147483647
        or (value->'mapping'->>'max_char_len')::numeric > 2147483647
  ) then raise exception 'integrity recovery numeric range'; end if;
  if (select count(distinct ((value->'mapping'->>'language_code'), (value->'mapping'->>'offset_dec')::integer)) from jsonb_array_elements(p_batch) input(value)) <> jsonb_array_length(p_batch) then
    raise exception 'duplicate integrity recovery target slot';
  end if;

  select * into queue_row from public.translation_integrity_recovery_queue
   where trainer_id=p_trainer_id and lease_token=p_lease_token and state='ready'
   for update;
  lease_checked_at := pg_catalog.clock_timestamp();
  if not found
     or queue_row.lease_expires_at is null
     or queue_row.lease_expires_at <= lease_checked_at then
    raise exception 'integrity recovery lease invalid';
  end if;
  select * into current_trainer from public.trainers where id=p_trainer_id for share;
  if not found then raise exception 'integrity recovery trainer missing'; end if;
  select candidate.id into latest_trainer_id
    from public.trainers candidate
   where candidate.option_count > 0
     and candidate.game_id in (
       select grouped_game.id from public.games grouped_game
        join public.games current_game on current_game.id=current_trainer.game_id
        where grouped_game.id=current_trainer.game_id
           or (current_game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')
               and grouped_game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282'))
     )
   order by
     case when candidate.created_at >= timestamp '2026-07-01 00:00:00' then 1 else 0 end desc,
     case when candidate.created_at >= timestamp '2026-07-01 00:00:00' then candidate.created_at else null end desc nulls last,
     public.trainer_version_parts(candidate.version_str) desc,
     candidate.id desc
   limit 1;
  if latest_trainer_id is distinct from p_trainer_id then raise exception 'integrity recovery trainer stale'; end if;

  -- 1단계: 모든 target 부재 슬롯의 advisory lock을 결정적 순서로 먼저 잡는다.
  for item in select value from jsonb_array_elements(p_batch) input(value)
      order by value->'mapping'->>'language_code', (value->'mapping'->>'offset_dec')::integer loop
    mapping := item->'mapping'; source := item->'source';
    perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_trainer_id::text || ':' || (mapping->>'language_code') || ':' || (mapping->>'offset_dec'), 0));
  end loop;

  -- 2단계: source 승인 tuple의 실제 행을 offset/encoding/길이/text/id 순서로 잠근다.
  for item in select value from jsonb_array_elements(p_batch) input(value)
      order by (value->'source'->>'offset_dec')::integer, value->'source'->>'encoding',
        (value->'source'->>'max_char_len')::integer, value->'source'->>'original_text',
        value->'mapping'->>'language_code' loop
    source := item->'source';
    perform 1 from public.translation_mappings source_row
      where source_row.trainer_id=p_trainer_id and source_row.is_approved=true
        and source_row.offset_dec=(source->>'offset_dec')::integer
        and source_row.encoding=source->>'encoding'
        and source_row.max_char_len=(source->>'max_char_len')::integer
        and source_row.original_text=source->>'original_text'
      order by source_row.id for update;
    if not found then raise exception 'integrity recovery source snapshot changed'; end if;
  end loop;

  -- 3단계: 이미 생긴 target이 있다면 실제 행도 결정적 순서로 잠근 뒤 전체 batch를 중단한다.
  for item in select value from jsonb_array_elements(p_batch) input(value)
      order by value->'mapping'->>'language_code', (value->'mapping'->>'offset_dec')::integer loop
    mapping := item->'mapping';
    perform 1 from public.translation_mappings target_row
      where target_row.trainer_id=p_trainer_id
        and target_row.language_code=mapping->>'language_code'
        and target_row.offset_dec=(mapping->>'offset_dec')::integer
      order by target_row.id for update;
    if found then raise exception 'integrity recovery target appeared'; end if;
  end loop;

  -- 4단계: 잠금 이후 source와 target snapshot을 다시 읽어 worker가 본 원본과 현재 DB가 같은지 확인한다.
  for item in select value from jsonb_array_elements(p_batch) input(value)
      order by value->'mapping'->>'language_code', (value->'mapping'->>'offset_dec')::integer loop
    mapping := item->'mapping'; source := item->'source';
    if not exists (
      select 1 from public.translation_mappings source_row
       where source_row.trainer_id=p_trainer_id and source_row.is_approved=true
         and source_row.offset_dec=(source->>'offset_dec')::integer
         and source_row.encoding=source->>'encoding'
         and source_row.max_char_len=(source->>'max_char_len')::integer
         and source_row.original_text=source->>'original_text'
    ) then raise exception 'integrity recovery source snapshot changed'; end if;
    if exists (
      select 1 from public.translation_mappings target_row
       where target_row.trainer_id=p_trainer_id
         and target_row.language_code=mapping->>'language_code'
         and target_row.offset_dec=(mapping->>'offset_dec')::integer
    ) then raise exception 'integrity recovery target appeared'; end if;
  end loop;

  lease_checked_at := pg_catalog.clock_timestamp();
  update public.translation_integrity_recovery_queue
     set lease_expires_at=pg_catalog.clock_timestamp()+interval '30 minutes',
         next_retry_at=pg_catalog.clock_timestamp()+interval '30 minutes',
         updated_at=now()
   where trainer_id=p_trainer_id
     and lease_token=p_lease_token
     and state='ready'
     and lease_expires_at>pg_catalog.clock_timestamp();
  if not found then
    raise exception 'integrity recovery lease invalid';
  end if;

  -- 5단계: target이 모두 없음을 보장한 동일 트랜잭션 안에서만 pending 생성 후 승인한다.
  for item in select value from jsonb_array_elements(p_batch) input(value)
      order by value->'mapping'->>'language_code', (value->'mapping'->>'offset_dec')::integer loop
    mapping := item->'mapping';
    insert into public.translation_mappings(trainer_id,language_code,original_text,translated_text,offset_dec,encoding,max_char_len,is_approved,translation_provider,translation_status)
    values (p_trainer_id,mapping->>'language_code',mapping->>'original_text',mapping->>'translated_text',(mapping->>'offset_dec')::integer,mapping->>'encoding',(mapping->>'max_char_len')::integer,false,mapping->>'translation_provider','pending');
  end loop;
  for item in select value from jsonb_array_elements(p_batch) input(value) loop
    mapping := item->'mapping';
    update public.translation_mappings
       set is_approved=true, translation_status='approved'
     where trainer_id=p_trainer_id and language_code=mapping->>'language_code'
       and offset_dec=(mapping->>'offset_dec')::integer and is_approved=false and translation_status='pending'
       and translated_text=mapping->>'translated_text';
    if not found then raise exception 'integrity recovery finalize changed'; end if;
    applied_count := applied_count + 1;
  end loop;
  update public.translation_integrity_recovery_queue
     set state='completed',next_retry_at=null,last_failure_code=null,lease_token=null,lease_expires_at=null,updated_at=now()
   where trainer_id=p_trainer_id and lease_token=p_lease_token and state='ready';
  if not found then raise exception 'integrity recovery queue completion failed'; end if;
  return jsonb_build_object('applied', applied_count);
end;
$$;

-- 3. 패처 색인 자격 스냅샷 갱신 RPC: 실시간 수집 구간 우선 규칙 + 원문/번역문 옵션 수 검증을 유지한다.
create or replace function public.refresh_patcher_index_eligibility_snapshot(p_trainer_id bigint default null::bigint)
returns integer
language plpgsql
security definer
set search_path = ''
as $$
declare refreshed_count integer := 0;
begin
  if auth.role() <> 'service_role' then raise exception 'forbidden'; end if;

  with game_catalog as (
    select g.id, g.slug,
      btrim(regexp_replace(regexp_replace(regexp_replace(regexp_replace(lower(g.title_en), '\mtrainer\M', ' ', 'gi'), '\mversion[[:space:]]*v?[0-9]+([.][0-9]+)*\M|\mv[0-9]+([.][0-9]+)*\M', ' ', 'gi'), '[^[:alnum:]]+', ' ', 'g'), '[[:space:]]+', ' ', 'g')) as normalized_title
      from public.games g
  ), canonical_candidates as (
    select source.id as source_game_id,
      case
        when source.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree','elden-ring-shadow-of-the-erdtree-1768067282','elden-ring-shadow-of-the-erdtree-trainer-1768067282') then 'elden-ring'
        when source.slug ~ '-trainer(-[0-9]{6,})?$'
          and base.id is not null and source.normalized_title <> '' and source.normalized_title = base.normalized_title
          then regexp_replace(source.slug, '-trainer(-[0-9]{6,})?$', '')
        else source.slug
      end as canonical_slug
      from game_catalog source
      left join game_catalog base
        on base.slug = regexp_replace(source.slug, '-trainer(-[0-9]{6,})?$', '')
  ), requested_games as (
    select distinct on (canonical.id) canonical.id, canonical.slug
      from canonical_candidates candidate
      join game_catalog canonical on canonical.slug = candidate.canonical_slug
     where p_trainer_id is null
        or candidate.source_game_id in (
          select trainer.game_id from public.trainers trainer where trainer.id = p_trainer_id
        )
     order by canonical.id, candidate.source_game_id
  ), candidate_trainers as (
    select requested.id as requested_game_id, t.id as trainer_id, t.option_count, t.version_str, t.created_at
      from requested_games requested
      join public.games trainer_game on trainer_game.id = requested.id
      join public.trainers t on t.game_id = trainer_game.id
    union all
    select requested.id as requested_game_id, t.id as trainer_id, t.option_count, t.version_str, t.created_at
      from requested_games requested
      join public.games source_game
        on requested.slug = 'elden-ring'
       and source_game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')
      join public.trainers t on t.game_id = source_game.id
  ), ranked_trainers as (
    select distinct on (requested_game_id) requested_game_id, trainer_id, option_count, version_str
      from candidate_trainers
     order by requested_game_id,
       case when created_at >= timestamp '2026-07-01 00:00:00' then 1 else 0 end desc,
       case when created_at >= timestamp '2026-07-01 00:00:00' then created_at else null end desc nulls last,
       public.trainer_version_parts(version_str) desc,
       trainer_id desc
  ), locales(language_code) as (
    values ('ko'::text), ('ja'::text), ('de'::text), ('es'::text)
  ), coverage as (
    select requested.id as game_id, requested.slug as canonical_slug, locale.language_code,
      latest.trainer_id as latest_trainer_id, latest.version_str as latest_version,
      latest.option_count,
      count(mapping.id) as mapping_count,
      count(*) filter (where mapping.id is not null and (
        mapping.is_approved is distinct from true
        or nullif(btrim(mapping.original_text), '') is null
        or nullif(btrim(mapping.translated_text), '') is null
      )) as invalid_mapping_count,
      coalesce(sum(label.option_count), 0) as approved_option_count,
      coalesce(sum(translated_label.option_count), 0) as approved_translated_option_count,
      max(mapping.updated_at) as content_updated_at,
      md5(string_agg(coalesce(mapping.id::text, '') || ':' || coalesce(mapping.updated_at::text, '') || ':' || coalesce(mapping.is_approved::text, ''), ',' order by mapping.id)) as coverage_fingerprint
    from requested_games requested
    join ranked_trainers latest on latest.requested_game_id = requested.id
    cross join locales locale
    left join public.translation_mappings mapping
      on mapping.trainer_id = latest.trainer_id and mapping.language_code = locale.language_code
    left join lateral (
      select count(*)::integer as option_count
        from pg_catalog.regexp_matches(
          mapping.original_text,
          '^[ \t]*(Num(Pad)?[ \t]*([0-9]|Plus|Minus|Decimal|Divide|Multiply|[+\-./*])|F([1-9]|1[0-9]|2[0-4])|Ctrl|Alt|Shift|Home|End|Insert|Delete|PageUp|PageDown|Up|Down|Left|Right|Arrow(Up|Down|Left|Right)|Bracket(Left|Right)|[\[\]]|[A-Z0-9+\-=.,/])([ \t]*[+][ \t]*(Num(Pad)?[ \t]*([0-9]|Plus|Minus|Decimal|Divide|Multiply|[+\-./*])|F([1-9]|1[0-9]|2[0-4])|Ctrl|Alt|Shift|Home|End|Insert|Delete|PageUp|PageDown|Up|Down|Left|Right|Arrow(Up|Down|Left|Right)|Bracket(Left|Right)|[\[\]]|[A-Z0-9+\-=.,/]))*[ \t]*(->|—|–|→|-|:)[ \t]*[^[:space:]]',
          'gim'
        )
    ) label on mapping.is_approved is true
      and nullif(btrim(mapping.original_text), '') is not null
      and nullif(btrim(mapping.translated_text), '') is not null
    left join lateral (
      select count(*)::integer as option_count
        from pg_catalog.regexp_matches(
          mapping.translated_text,
          '^[ \t]*(Num(Pad)?[ \t]*([0-9]|Plus|Minus|Decimal|Divide|Multiply|[+\-./*])|F([1-9]|1[0-9]|2[0-4])|Ctrl|Alt|Shift|Home|End|Insert|Delete|PageUp|PageDown|Up|Down|Left|Right|Arrow(Up|Down|Left|Right)|Bracket(Left|Right)|[\[\]]|[A-Z0-9+\-=.,/])([ \t]*[+][ \t]*(Num(Pad)?[ \t]*([0-9]|Plus|Minus|Decimal|Divide|Multiply|[+\-./*])|F([1-9]|1[0-9]|2[0-4])|Ctrl|Alt|Shift|Home|End|Insert|Delete|PageUp|PageDown|Up|Down|Left|Right|Arrow(Up|Down|Left|Right)|Bracket(Left|Right)|[\[\]]|[A-Z0-9+\-=.,/]))*[ \t]*(->|—|–|→|-|:)[ \t]*[^[:space:]]',
          'gim'
        )
    ) translated_label on mapping.is_approved is true
      and nullif(btrim(mapping.original_text), '') is not null
      and nullif(btrim(mapping.translated_text), '') is not null
    group by requested.id, requested.slug, locale.language_code, latest.trainer_id, latest.version_str, latest.option_count
  ), published as (
    insert into public.patcher_index_eligibility_snapshot as snapshot(
      game_id, language_code, canonical_slug, latest_trainer_id, latest_version,
      coverage_fingerprint, is_indexable, content_updated_at, verified_at
    )
    select game_id, language_code, canonical_slug, latest_trainer_id, latest_version,
      coalesce(coverage_fingerprint, md5(game_id::text || ':' || language_code || ':' || latest_trainer_id::text)),
      option_count > 0
        and mapping_count > 0
        and invalid_mapping_count = 0
        and approved_option_count >= option_count
        and approved_translated_option_count >= option_count,
      coalesce(content_updated_at, clock_timestamp()), clock_timestamp()
      from coverage
    on conflict (game_id, language_code) do update set
      canonical_slug = excluded.canonical_slug,
      latest_trainer_id = excluded.latest_trainer_id,
      latest_version = excluded.latest_version,
      coverage_fingerprint = excluded.coverage_fingerprint,
      is_indexable = excluded.is_indexable,
      content_updated_at = excluded.content_updated_at,
      verified_at = excluded.verified_at
    returning 1
  ), removed as (
    delete from public.patcher_index_eligibility_snapshot snapshot
     where p_trainer_id is null
       and not exists (select 1 from coverage where coverage.game_id = snapshot.game_id)
    returning 1
  )
  select count(*) into refreshed_count from published;
  if p_trainer_id is null then
    insert into public.patcher_index_eligibility_snapshot_state as state(
      singleton, last_full_refresh_at, refreshed_entry_count
    ) values (true, clock_timestamp(), refreshed_count)
    on conflict (singleton) do update set
      last_full_refresh_at = excluded.last_full_refresh_at,
      refreshed_entry_count = excluded.refreshed_entry_count;
  end if;
  return refreshed_count;
end;
$$;

-- 4. 구버전·완료 큐 정리 RPC: 3개 ranked CTE 모두 실시간 수집 구간 우선 규칙으로 통일한다.
create or replace function public.prune_superseded_translation_queues()
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
  retry_deleted integer := 0;
  recovery_deleted integer := 0;
  recovery_completed integer := 0;
  option_pattern constant text := '^[[:space:]]*(Num(Pad)?[[:space:]]*([0-9]|Plus|Minus|Decimal|Divide|Multiply|[+\-./*])|F([1-9]|1[0-9]|2[0-4])|Ctrl|Alt|Shift|Home|End|Insert|Delete|PageUp|PageDown|Up|Down|Left|Right|Arrow(Up|Down|Left|Right)|Bracket(Left|Right)|[\[\]]|[A-Z0-9+\-=.,/])([[:space:]]*[+][[:space:]]*(Num(Pad)?[[:space:]]*([0-9]|Plus|Minus|Decimal|Divide|Multiply|[+\-./*])|F([1-9]|1[0-9]|2[0-4])|Ctrl|Alt|Shift|Home|End|Insert|Delete|PageUp|PageDown|Up|Down|Left|Right|Arrow(Up|Down|Left|Right)|Bracket(Left|Right)|[\[\]]|[A-Z0-9+\-=.,/]))*[[:space:]]*(->|—|–|→|-|:)[[:space:]]*[^[:space:]]';
begin
  if auth.role() <> 'service_role' then
    return jsonb_build_object(
      'retry_deleted', 0,
      'recovery_deleted', 0,
      'recovery_completed', 0
    );
  end if;

  -- 1. 재시도 큐에서 구버전 트레이너 또는 이미 승인 완료된 (trainer_id, language_code) 행을 삭제한다.
  with game_groups as (
    select game.id as requested_game_id,
      case when game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')
        then array_remove(array[game.id, source_game.id], null)
        else array[game.id] end as trainer_game_ids
    from public.games game
    left join public.games source_game
      on game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')
     and source_game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')
     and source_game.id <> game.id
  ), trainer_versions as (
    select groups.requested_game_id, trainer.id, trainer.option_count,
      trainer.version_str, trainer.created_at
    from game_groups groups
    join public.trainers trainer on trainer.game_id = any(groups.trainer_game_ids)
    where trainer.option_count > 0
  ), ranked as (
    select versioned.id, versioned.option_count,
      row_number() over (
        partition by versioned.requested_game_id
        order by
          case when versioned.created_at >= timestamp '2026-07-01 00:00:00' then 1 else 0 end desc,
          case when versioned.created_at >= timestamp '2026-07-01 00:00:00' then versioned.created_at else null end desc nulls last,
          public.trainer_version_parts(versioned.version_str) desc,
          versioned.id desc
      ) as position
    from trainer_versions versioned
  ), latest_trainers as (
    select distinct id, option_count from ranked where position = 1
  ), deleted_retry as (
    delete from public.translation_retry_queue q
     where not exists (
       select 1 from latest_trainers lt where lt.id = q.trainer_id
     )
        or exists (
          select 1
            from latest_trainers lt
           where lt.id = q.trainer_id
             and coalesce((
               select count(*)
                 from public.translation_mappings m
                cross join lateral pg_catalog.regexp_matches(m.original_text, option_pattern, 'gim') as option_label(match)
                where m.trainer_id = q.trainer_id
                  and m.language_code = q.language_code
                  and m.is_approved = true
                  and btrim(coalesce(m.original_text, '')) <> ''
                  and btrim(coalesce(m.translated_text, '')) <> ''
             ), 0) >= lt.option_count
        )
    returning 1
  )
  select count(*) into retry_deleted from deleted_retry;

  -- 2. 무결성 복구 큐에서 미완료 상태인 구버전 트레이너 행을 삭제한다.
  with game_groups as (
    select game.id as requested_game_id,
      case when game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')
        then array_remove(array[game.id, source_game.id], null)
        else array[game.id] end as trainer_game_ids
    from public.games game
    left join public.games source_game
      on game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')
     and source_game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')
     and source_game.id <> game.id
  ), trainer_versions as (
    select groups.requested_game_id, trainer.id, trainer.option_count,
      trainer.version_str, trainer.created_at
    from game_groups groups
    join public.trainers trainer on trainer.game_id = any(groups.trainer_game_ids)
    where trainer.option_count > 0
  ), ranked as (
    select versioned.id, versioned.option_count,
      row_number() over (
        partition by versioned.requested_game_id
        order by
          case when versioned.created_at >= timestamp '2026-07-01 00:00:00' then 1 else 0 end desc,
          case when versioned.created_at >= timestamp '2026-07-01 00:00:00' then versioned.created_at else null end desc nulls last,
          public.trainer_version_parts(versioned.version_str) desc,
          versioned.id desc
      ) as position
    from trainer_versions versioned
  ), latest_trainers as (
    select distinct id, option_count from ranked where position = 1
  ), deleted_recovery as (
    delete from public.translation_integrity_recovery_queue q
     where q.state <> 'completed'
       and not exists (
         select 1 from latest_trainers lt where lt.id = q.trainer_id
       )
    returning 1
  )
  select count(*) into recovery_deleted from deleted_recovery;

  -- 3. 무결성 복구 큐에서 4개 언어 모두 이미 option_count를 충족한 최신 트레이너를 먼저 completed로 전환한다.
  with game_groups as (
    select game.id as requested_game_id,
      case when game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')
        then array_remove(array[game.id, source_game.id], null)
        else array[game.id] end as trainer_game_ids
    from public.games game
    left join public.games source_game
      on game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')
     and source_game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')
     and source_game.id <> game.id
  ), trainer_versions as (
    select groups.requested_game_id, trainer.id, trainer.option_count,
      trainer.version_str, trainer.created_at
    from game_groups groups
    join public.trainers trainer on trainer.game_id = any(groups.trainer_game_ids)
    where trainer.option_count > 0
  ), ranked as (
    select versioned.id, versioned.option_count,
      row_number() over (
        partition by versioned.requested_game_id
        order by
          case when versioned.created_at >= timestamp '2026-07-01 00:00:00' then 1 else 0 end desc,
          case when versioned.created_at >= timestamp '2026-07-01 00:00:00' then versioned.created_at else null end desc nulls last,
          public.trainer_version_parts(versioned.version_str) desc,
          versioned.id desc
      ) as position
    from trainer_versions versioned
  ), latest_trainers as (
    select distinct id, option_count from ranked where position = 1
  ), completed_recovery as (
    update public.translation_integrity_recovery_queue q
       set state = 'completed',
           next_retry_at = null,
           last_failure_code = null,
           lease_token = null,
           lease_expires_at = null,
           updated_at = now()
      from latest_trainers lt
     where q.trainer_id = lt.id
       and q.state <> 'completed'
       and not exists (
         select 1
           from (values ('ko'::text), ('ja'::text), ('de'::text), ('es'::text)) locale(language_code)
          where coalesce((
            select count(*)
              from public.translation_mappings m
             cross join lateral pg_catalog.regexp_matches(m.original_text, option_pattern, 'gim') as option_label(match)
             where m.trainer_id = lt.id
               and m.language_code = locale.language_code
               and m.is_approved = true
               and btrim(coalesce(m.original_text, '')) <> ''
               and btrim(coalesce(m.translated_text, '')) <> ''
          ), 0) < lt.option_count
       )
    returning 1
  )
  select count(*) into recovery_completed from completed_recovery;

  -- 4. 4개 언어 모두 이미 비어 있지 않은 승인 행을 보유했지만 option_count를 못 채운 미완료 레거시 행은
  --    복구 워커가 채울 누락 슬롯이 없으므로 completed로 바꾸지 않고 큐 항목만 삭제한다.
  with deleted_unactionable_recovery as (
    delete from public.translation_integrity_recovery_queue q
     where q.state <> 'completed'
       and not exists (
         select 1
           from (values ('ko'::text), ('ja'::text), ('de'::text), ('es'::text)) locale(language_code)
          where not exists (
            select 1
              from public.translation_mappings m
             where m.trainer_id = q.trainer_id
               and m.language_code = locale.language_code
               and m.is_approved = true
               and btrim(coalesce(m.original_text, '')) <> ''
               and btrim(coalesce(m.translated_text, '')) <> ''
          )
       )
    returning 1
  )
  select recovery_deleted + count(*) into recovery_deleted from deleted_unactionable_recovery;

  return jsonb_build_object(
    'retry_deleted', retry_deleted,
    'recovery_deleted', recovery_deleted,
    'recovery_completed', recovery_completed
  );
end;
$$;

-- 5. 무결성 복구 후보 등록 RPC: 실시간 수집 구간 우선 규칙으로 최신 트레이너를 판정한다.
create or replace function public.enqueue_translation_integrity_recovery_candidates(p_limit integer default 20)
returns integer
language plpgsql
security definer
set search_path = ''
as $$
declare changed_count integer := 0;
begin
  if auth.role() <> 'service_role' or p_limit is null or p_limit not between 1 and 200 then return 0; end if;
  perform public.prune_superseded_translation_queues();

  with game_groups as (
    select game.id as requested_game_id,
      case when game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')
        then array_remove(array[game.id, source_game.id], null)
        else array[game.id] end as trainer_game_ids
    from public.games game
    left join public.games source_game
      on game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')
     and source_game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')
     and source_game.id <> game.id
  ), trainer_versions as (
    select groups.requested_game_id, trainer.id, trainer.option_count,
      trainer.version_str, trainer.created_at
    from game_groups groups join public.trainers trainer on trainer.game_id = any(groups.trainer_game_ids)
    where trainer.option_count > 0
  ), ranked as (
    select versioned.id, versioned.option_count,
      row_number() over (
        partition by versioned.requested_game_id
        order by
          case when versioned.created_at >= timestamp '2026-07-01 00:00:00' then 1 else 0 end desc,
          case when versioned.created_at >= timestamp '2026-07-01 00:00:00' then versioned.created_at else null end desc nulls last,
          public.trainer_version_parts(versioned.version_str) desc,
          versioned.id desc
      ) as position
    from trainer_versions versioned
  ), latest_trainers as (
    select distinct id, option_count from ranked where position = 1
  ), candidates as (
    select r.id as trainer_id
    from latest_trainers r
    where exists (select 1 from public.translation_mappings m where m.trainer_id = r.id and m.is_approved = true)
      and not exists (
        select 1 from public.translation_integrity_recovery_queue existing
        where existing.trainer_id = r.id and existing.state = 'blocked'
      )
      and exists (
        select 1 from (values ('ko'::text), ('ja'::text), ('de'::text), ('es'::text)) locale(language_code)
        where not exists (
          select 1
          from public.translation_mappings m
          where m.trainer_id = r.id
            and m.language_code = locale.language_code
            and m.is_approved = true
            and btrim(coalesce(m.original_text, '')) <> ''
            and btrim(coalesce(m.translated_text, '')) <> ''
        )
      )
    order by r.id desc limit p_limit
  ), written as (
    insert into public.translation_integrity_recovery_queue as q(trainer_id,state,next_retry_at,last_failure_code,lease_token,lease_expires_at)
    select c.trainer_id,'ready',now(),'MISSING_LANGUAGE_SLOT',null,null from candidates c
    on conflict (trainer_id) do update set state='ready',next_retry_at=now(),last_failure_code='MISSING_LANGUAGE_SLOT',lease_token=null,lease_expires_at=null,updated_at=now()
      where q.state='completed' or (q.state in ('ready','deferred') and q.next_retry_at<=now())
    returning 1
  ) select count(*) into changed_count from written;
  return changed_count;
end;
$$;

-- 6. 무결성 복구 claim RPC: 바깥 trainer_game.slug 기준 엘든 링 묶음 + 실시간 구간 우선 규칙으로 최신 트레이너를 판정한다.
create or replace function public.claim_translation_integrity_recovery_v2(p_limit integer default 1)
returns table(trainer_id bigint,fling_url text,original_file_hash text,original_file_size bigint,option_count integer,lease_token uuid)
language plpgsql
security definer
set search_path = ''
as $$
begin
  if auth.role() <> 'service_role' or p_limit is null or p_limit not between 1 and 10 then return; end if;
  return query with due as (
    select q.trainer_id from public.translation_integrity_recovery_queue q
    join public.trainers trainer on trainer.id = q.trainer_id
    join public.games trainer_game on trainer_game.id = trainer.game_id
    where q.state in ('ready','deferred') and q.next_retry_at <= pg_catalog.clock_timestamp()
      and trainer.option_count > 0
      and trainer.id = (
        select candidate.id
          from public.trainers candidate
         where candidate.option_count > 0
           and candidate.game_id in (
             select grouped_game.id
               from public.games grouped_game
              where grouped_game.id = trainer.game_id
                 or (
                   (trainer_game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282'))
                   and grouped_game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')
                 )
           )
         order by
           case when candidate.created_at >= timestamp '2026-07-01 00:00:00' then 1 else 0 end desc,
           case when candidate.created_at >= timestamp '2026-07-01 00:00:00' then candidate.created_at else null end desc nulls last,
           public.trainer_version_parts(candidate.version_str) desc,
           candidate.id desc
         limit 1
      )
    order by q.next_retry_at,q.trainer_id for update skip locked limit p_limit
  ), claimed as (
    update public.translation_integrity_recovery_queue q
      set state='ready',next_retry_at=pg_catalog.clock_timestamp()+interval '30 minutes',lease_token=(pg_catalog.md5(pg_catalog.random()::text||pg_catalog.clock_timestamp()::text))::uuid,
          lease_expires_at=pg_catalog.clock_timestamp()+interval '30 minutes',attempt_count=q.attempt_count+1,updated_at=now()
    from due where q.trainer_id = due.trainer_id
    returning q.trainer_id,q.lease_token
  ) select c.trainer_id::bigint,g.fling_url::text,t.original_file_hash::text,t.original_file_size::bigint,t.option_count::integer,c.lease_token::uuid
    from claimed c join public.trainers t on t.id = c.trainer_id join public.games g on g.id = t.game_id;
end;
$$;

revoke all on function public.trainer_version_parts(text) from public, anon, authenticated;
revoke all on function public.requeue_safe_noindex_translation_candidates(integer) from public, anon, authenticated;
revoke all on function public.apply_translation_integrity_recovery_v2(bigint, uuid, jsonb) from public, anon, authenticated;
revoke all on function public.refresh_patcher_index_eligibility_snapshot(bigint) from public, anon, authenticated;
revoke all on function public.prune_superseded_translation_queues() from public, anon, authenticated;
revoke all on function public.enqueue_translation_integrity_recovery_candidates(integer) from public, anon, authenticated;
revoke all on function public.claim_translation_integrity_recovery_v2(integer) from public, anon, authenticated;

grant execute on function public.trainer_version_parts(text) to service_role;
grant execute on function public.requeue_safe_noindex_translation_candidates(integer) to service_role;
grant execute on function public.apply_translation_integrity_recovery_v2(bigint, uuid, jsonb) to service_role;
grant execute on function public.refresh_patcher_index_eligibility_snapshot(bigint) to service_role;
grant execute on function public.prune_superseded_translation_queues() to service_role;
grant execute on function public.enqueue_translation_integrity_recovery_candidates(integer) to service_role;
grant execute on function public.claim_translation_integrity_recovery_v2(integer) to service_role;

notify pgrst, 'reload schema';
commit;
