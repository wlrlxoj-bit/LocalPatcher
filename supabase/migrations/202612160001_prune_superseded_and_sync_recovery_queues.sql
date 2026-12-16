-- 구버전 트레이너 및 이미 4개 언어 승인이 완료된 큐 항목을 자동 정리하고,
-- 무결성 복구/재시도 큐의 최신 트레이너 판정·차단 행 제외·배치 상한(1~10)을 동기화한다.
begin;

-- 구버전으로 대체됐거나 이미 승인이 완료된 재시도·무결성 복구 큐 항목을 정리한다.
-- public.translation_mappings 테이블은 읽기만 수행하며 절대 수정·삭제하지 않는다.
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
      coalesce((regexp_match(trainer.version_str, '.*v([0-9]+(?:[.][0-9]+)*)', 'i'))[1], '0') as version_end
    from game_groups groups
    join public.trainers trainer on trainer.game_id = any(groups.trainer_game_ids)
    where trainer.option_count > 0
  ), ranked as (
    select versioned.id, versioned.option_count,
      row_number() over (
        partition by versioned.requested_game_id
        order by
          coalesce(string_to_array(nullif(regexp_replace(versioned.version_end, '(?:[.]0)+$', ''), '0'), '.')::numeric[], '{}'::numeric[]) desc,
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
      coalesce((regexp_match(trainer.version_str, '.*v([0-9]+(?:[.][0-9]+)*)', 'i'))[1], '0') as version_end
    from game_groups groups
    join public.trainers trainer on trainer.game_id = any(groups.trainer_game_ids)
    where trainer.option_count > 0
  ), ranked as (
    select versioned.id, versioned.option_count,
      row_number() over (
        partition by versioned.requested_game_id
        order by
          coalesce(string_to_array(nullif(regexp_replace(versioned.version_end, '(?:[.]0)+$', ''), '0'), '.')::numeric[], '{}'::numeric[]) desc,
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

  -- 3. 무결성 복구 큐에서 4개 언어 모두 이미 option_count를 충족한 최신 트레이너를 completed로 전환한다.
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
      coalesce((regexp_match(trainer.version_str, '.*v([0-9]+(?:[.][0-9]+)*)', 'i'))[1], '0') as version_end
    from game_groups groups
    join public.trainers trainer on trainer.game_id = any(groups.trainer_game_ids)
    where trainer.option_count > 0
  ), ranked as (
    select versioned.id, versioned.option_count,
      row_number() over (
        partition by versioned.requested_game_id
        order by
          coalesce(string_to_array(nullif(regexp_replace(versioned.version_end, '(?:[.]0)+$', ''), '0'), '.')::numeric[], '{}'::numeric[]) desc,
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

  return jsonb_build_object(
    'retry_deleted', retry_deleted,
    'recovery_deleted', recovery_deleted,
    'recovery_completed', recovery_completed
  );
end;
$$;

-- 후보 등록 전에 구버전·완료 큐 항목을 먼저 정리하고, 이미 blocked인 행은 LIMIT 계산 전에 제외한다.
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
      coalesce((regexp_match(trainer.version_str, '.*v([0-9]+(?:[.][0-9]+)*)', 'i'))[1], '0') as version_end
    from game_groups groups join public.trainers trainer on trainer.game_id = any(groups.trainer_game_ids)
    where trainer.option_count > 0
  ), ranked as (
    select versioned.id, versioned.option_count,
      row_number() over (partition by versioned.requested_game_id order by
        coalesce(string_to_array(nullif(regexp_replace(versioned.version_end, '(?:[.]0)+$', ''), '0'), '.')::numeric[], '{}'::numeric[]) desc,
        versioned.id desc) as position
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
        where coalesce((
          select count(*)
          from public.translation_mappings m
          cross join lateral pg_catalog.regexp_matches(
            m.original_text,
            '^[[:space:]]*(Num(Pad)?[[:space:]]*([0-9]|Plus|Minus|Decimal|Divide|Multiply|[+\-./*])|F([1-9]|1[0-9]|2[0-4])|Ctrl|Alt|Shift|Home|End|Insert|Delete|PageUp|PageDown|Up|Down|Left|Right|Arrow(Up|Down|Left|Right)|Bracket(Left|Right)|[\[\]]|[A-Z0-9+\-=.,/])([[:space:]]*[+][[:space:]]*(Num(Pad)?[[:space:]]*([0-9]|Plus|Minus|Decimal|Divide|Multiply|[+\-./*])|F([1-9]|1[0-9]|2[0-4])|Ctrl|Alt|Shift|Home|End|Insert|Delete|PageUp|PageDown|Up|Down|Left|Right|Arrow(Up|Down|Left|Right)|Bracket(Left|Right)|[\[\]]|[A-Z0-9+\-=.,/]))*[[:space:]]*(->|—|–|→|-|:)[[:space:]]*[^[:space:]]',
            'gim'
          ) as option_label(match)
          where m.trainer_id = r.id and m.language_code = locale.language_code
            and m.is_approved = true and btrim(coalesce(m.original_text, '')) <> '' and btrim(coalesce(m.translated_text, '')) <> ''
        ), 0) < r.option_count
      )
    order by r.id desc limit p_limit
  ), written as (
    insert into public.translation_integrity_recovery_queue as q(trainer_id,state,next_retry_at,last_failure_code,lease_token,lease_expires_at)
    select c.trainer_id,'ready',now(),'OPTION_COVERAGE_INCOMPLETE',null,null from candidates c
    on conflict (trainer_id) do update set state='ready',next_retry_at=now(),last_failure_code='OPTION_COVERAGE_INCOMPLETE',lease_token=null,lease_expires_at=null,updated_at=now()
      where q.state='completed' or (q.state in ('ready','deferred') and q.next_retry_at<=now())
    returning 1
  ) select count(*) into changed_count from written;
  return changed_count;
end;
$$;

-- 무결성 복구 claim의 배치 상한을 1~10으로 확장하고, 최신 트레이너 판정에 option_count > 0을 일치시킨다.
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
    where q.state in ('ready','deferred') and q.next_retry_at <= pg_catalog.clock_timestamp()
      and trainer.option_count > 0
      and trainer.id = (
        select candidate.id
          from public.trainers candidate
          join public.games candidate_game on candidate_game.id = candidate.game_id
         where candidate.option_count > 0
           and candidate.game_id in (
             select grouped_game.id
               from public.games grouped_game
              where grouped_game.id = trainer.game_id
                 or (
                   (candidate_game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282'))
                   and grouped_game.slug in ('elden-ring','elden-ring-shadow-of-the-erdtree-trainer-1768067282')
                 )
           )
         order by coalesce(string_to_array(nullif(regexp_replace(coalesce((regexp_match(candidate.version_str, '.*v([0-9]+(?:[.][0-9]+)*)', 'i'))[1], '0'), '(?:[.]0)+$', ''), '0'), '.')::numeric[], '{}'::numeric[]) desc,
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

-- 재시도 claim 직전에 구버전·완료 항목을 정리해 SOURCE_IDENTITY_MISMATCH 낭비를 차단한다.
create or replace function public.claim_due_translation_retries(p_limit integer default 5)
returns table(trainer_id bigint, language_code text, fling_url text)
language plpgsql
security definer
set search_path = ''
as $$
begin
  if auth.role() <> 'service_role' or p_limit is null or p_limit not between 1 and 20 then
    return;
  end if;

  perform public.prune_superseded_translation_queues();

  return query
  with due as (
    select queue.trainer_id, queue.language_code
      from public.translation_retry_queue queue
     where queue.state in ('ready', 'deferred')
       and queue.next_retry_at <= now()
     order by queue.next_retry_at, queue.trainer_id, queue.language_code
     for update skip locked
     limit p_limit
  ), claimed as (
    update public.translation_retry_queue queue
       set state = 'ready',
           next_retry_at = now() + interval '30 minutes',
           attempt_count = queue.attempt_count + 1,
           updated_at = now()
      from due
     where queue.trainer_id = due.trainer_id
       and queue.language_code = due.language_code
    returning queue.trainer_id, queue.language_code
  )
  select claimed.trainer_id::bigint, claimed.language_code::text, game.fling_url::text
    from claimed
    join public.trainers trainer on trainer.id = claimed.trainer_id
    left join public.games game on game.id = trainer.game_id;
end;
$$;

revoke all on function public.prune_superseded_translation_queues() from public, anon, authenticated;
revoke all on function public.enqueue_translation_integrity_recovery_candidates(integer) from public, anon, authenticated;
revoke all on function public.claim_translation_integrity_recovery_v2(integer) from public, anon, authenticated;
revoke all on function public.claim_due_translation_retries(integer) from public, anon, authenticated;

grant execute on function public.prune_superseded_translation_queues() to service_role;
grant execute on function public.enqueue_translation_integrity_recovery_candidates(integer) to service_role;
grant execute on function public.claim_translation_integrity_recovery_v2(integer) to service_role;
grant execute on function public.claim_due_translation_retries(integer) to service_role;

notify pgrst, 'reload schema';
commit;
