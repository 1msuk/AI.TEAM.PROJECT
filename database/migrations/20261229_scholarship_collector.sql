-- =============================================================================
-- 외부 API 자동 수집: 한국장학재단 학자금 지원정보(대학생) (2026-12-29)
--
-- 흐름: pg_cron(매시 7분) → public.request_scholarship_collect('cron')
--       → pg_net으로 Edge Function `collect-scholarships` 호출 (Vault의 호출 토큰을 헤더에 넣음)
--       → Edge Function이 토큰 확인 → 공공데이터포털 API 호출 → 검증 → scholarships에 upsert
--       → collect_runs에 성공 여부·건수·오류·수집 시간 기록
-- 실패하면 매시 37분 public.retry_failed_scholarship_collect()가 최대 2번까지 다시 수집한다.
--
-- 비밀 값 위치
--   공공데이터포털 인증키   → Edge Function Secret `DATA_GO_KR_SERVICE_KEY` (DB·저장소에 없음)
--   Edge Function 호출 토큰 → Vault `scholarship_collector_token` (이 파일이 무작위로 만듦)
--   프로젝트 주소          → Vault `project_url` (아래 0번을 프로젝트마다 한 번 실행)
--
-- 권한: 두 표 모두 RLS를 켜고 정책을 만들지 않는다 → anon·authenticated 키로는 읽기·쓰기 불가.
--       Edge Function은 service_role, 우리 서버(Render)는 DB 비밀번호(postgres)로만 접근한다.
-- 여러 번 실행해도 안전하다 (if not exists / or replace / 같은 이름 cron은 덮어씀).
-- =============================================================================

-- 0) 프로젝트마다 한 번: 프로젝트 주소를 Vault에 넣는다 (이미 있으면 건너뜀)
--    select vault.create_secret('https://<project-ref>.supabase.co', 'project_url', 'Edge Function 호출 주소');

create extension if not exists pg_cron;
create extension if not exists pg_net with schema extensions;
create extension if not exists pgcrypto with schema extensions;

-- 1) 수집한 장학금 ------------------------------------------------------------
create table if not exists public.scholarships (
  id                    bigint generated always as identity primary key,
  source_key            text not null unique,          -- 고유 키: sha256(운영기관명|상품명). 같은 장학금은 덮어쓴다
  provider              text not null,                 -- 운영기관명
  name                  text not null,                 -- 상품명
  provider_type         text,                          -- 운영기관구분 (지자체, 민간장학재단, 대학 …)
  product_type          text,                          -- 상품구분 (장학금, 학자금대출 …)
  aid_type              text,                          -- 학자금유형구분
  univ_type             text,                          -- 대학구분
  grade_type            text,                          -- 학년구분
  major_type            text,                          -- 학과구분
  grade_criteria        text,                          -- 성적기준 상세내용
  income_criteria       text,                          -- 소득기준 상세내용
  support_detail        text,                          -- 지원내역 상세내용
  special_qualification text,                          -- 특정자격 상세내용
  residency             text,                          -- 지역거주여부 상세내용
  selection_method      text,                          -- 선발방법 상세내용
  selection_count       text,                          -- 선발인원 상세내용
  restriction           text,                          -- 자격제한 상세내용
  recommendation        text,                          -- 추천필요여부 상세내용
  documents             text,                          -- 제출서류 상세내용
  homepage              text,                          -- 홈페이지 주소 (http/https만)
  apply_start           date,                          -- 모집시작일
  apply_end             date,                          -- 모집종료일
  source_file           text not null,                 -- 원본 파일 기준일 (예: 20261110)
  raw                   jsonb not null,                -- 원본 한 줄 (검증 전 값 그대로, 디버깅용)
  first_seen_at         timestamptz not null default now(),
  collected_at          timestamptz not null default now(),   -- 마지막으로 수집해 확인한 시각
  constraint scholarships_dates_ok check (apply_start is null or apply_end is null or apply_start <= apply_end),
  constraint scholarships_homepage_ok check (homepage is null or homepage ~* '^https?://')
);
create index if not exists idx_scholarships_apply_end on public.scholarships (apply_end);
create index if not exists idx_scholarships_provider_type on public.scholarships (provider_type);

-- 2) 수집 기록 (실행 1번 = 1줄) -------------------------------------------------
create table if not exists public.collect_runs (
  id           bigint generated always as identity primary key,
  job          text not null default 'scholarships',
  trigger      text not null check (trigger in ('cron', 'manual', 'retry')),
  retry_of     bigint references public.collect_runs(id) on delete set null,   -- 재수집이면 실패한 실행 번호
  status       text not null default 'running' check (status in ('running', 'success', 'partial', 'failed')),
  started_at   timestamptz not null default now(),
  finished_at  timestamptz,
  duration_ms  integer,
  source_file  text,                 -- 이번에 읽은 원본 파일 기준일
  fetched      integer not null default 0,   -- API에서 받은 줄 수
  valid        integer not null default 0,   -- 검증 통과
  invalid      integer not null default 0,   -- 검증 실패로 버린 줄
  upserted     integer not null default 0,   -- 저장(새로 추가 + 덮어쓰기)
  attempts     integer not null default 0,   -- API 호출 횟수 (재시도 포함)
  error        text                          -- 실패 이유 (인증키 같은 비밀 값은 지우고 저장)
);
create index if not exists idx_collect_runs_started on public.collect_runs (job, started_at desc);

-- 3) RLS: 정책 없음 = anon/authenticated 차단 -----------------------------------
alter table public.scholarships enable row level security;
alter table public.collect_runs enable row level security;
revoke all on public.scholarships, public.collect_runs from anon, authenticated;

-- 4) Edge Function 호출 토큰 (Vault) -------------------------------------------
do $$
begin
  if not exists (select 1 from vault.secrets where name = 'scholarship_collector_token') then
    perform vault.create_secret(encode(extensions.gen_random_bytes(32), 'hex'),
                                'scholarship_collector_token', 'collect-scholarships 호출 권한 확인용');
  end if;
end $$;

-- Edge Function이 받은 토큰이 맞는지 확인 (토큰 값은 밖으로 내보내지 않고 참/거짓만)
create or replace function public.collector_token_ok(p_token text)
returns boolean
language sql
security definer
set search_path = ''
as $$
  select coalesce(p_token, '') <> '' and exists (
    select 1 from vault.decrypted_secrets
    where name = 'scholarship_collector_token' and decrypted_secret = p_token);
$$;
revoke all on function public.collector_token_ok(text) from public, anon, authenticated;
grant execute on function public.collector_token_ok(text) to service_role;

-- 5) 수집 요청 (cron·관리자 '다시 수집'·자동 재수집이 모두 이 함수를 부른다) --------
create or replace function public.request_scholarship_collect(p_trigger text default 'manual',
                                                              p_retry_of bigint default null)
returns bigint
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_url   text;
  v_token text;
begin
  if p_trigger not in ('cron', 'manual', 'retry') then
    raise exception 'trigger는 cron, manual, retry 중 하나여야 합니다: %', p_trigger;
  end if;
  select decrypted_secret into v_url from vault.decrypted_secrets where name = 'project_url';
  select decrypted_secret into v_token from vault.decrypted_secrets where name = 'scholarship_collector_token';
  if v_url is null or v_token is null then
    raise exception 'Vault에 project_url 또는 scholarship_collector_token이 없습니다';
  end if;
  -- pg_net은 비동기: 요청 번호만 돌려주고, 결과는 Edge Function이 collect_runs에 남긴다
  return net.http_post(
    url := rtrim(v_url, '/') || '/functions/v1/collect-scholarships',
    headers := jsonb_build_object('Content-Type', 'application/json', 'x-collector-token', v_token),
    body := jsonb_build_object('trigger', p_trigger, 'retry_of', p_retry_of),
    timeout_milliseconds := 120000);
end;
$$;
revoke all on function public.request_scholarship_collect(text, bigint) from public, anon, authenticated;
grant execute on function public.request_scholarship_collect(text, bigint) to service_role;

-- 6) 실패하면 제한적으로 다시 수집 ---------------------------------------------
--    - 15분 넘게 running인 실행(함수가 중간에 죽음)은 failed로 바꾼다
--    - 가장 최근 실행이 failed이고, 마지막 성공 뒤 재수집이 2번 미만이면 1번 더 요청한다
create or replace function public.retry_failed_scholarship_collect()
returns text
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_last    public.collect_runs;
  v_retries integer;
begin
  update public.collect_runs
     set status = 'failed', finished_at = now(), error = coalesce(error, '15분 안에 끝나지 않음 (시간 초과)')
   where job = 'scholarships' and status = 'running' and started_at < now() - interval '15 minutes';

  select * into v_last from public.collect_runs where job = 'scholarships' order by started_at desc limit 1;
  if v_last.id is null or v_last.status <> 'failed' then
    return 'skip: 최근 실행이 실패가 아님';
  end if;
  select count(*) into v_retries from public.collect_runs
   where job = 'scholarships' and trigger = 'retry'
     and started_at > coalesce((select max(started_at) from public.collect_runs
                                where job = 'scholarships' and status in ('success', 'partial')), '-infinity');
  if v_retries >= 2 then
    return 'skip: 재수집 한도(2번) 도달, 다음 정시 수집을 기다림';
  end if;
  perform public.request_scholarship_collect('retry', v_last.id);
  return 'retry requested for run ' || v_last.id;
end;
$$;
revoke all on function public.retry_failed_scholarship_collect() from public, anon, authenticated;

-- 7) 1시간마다 자동 실행 (같은 이름이면 덮어씀) -------------------------------------
select cron.schedule('collect-scholarships-hourly', '7 * * * *',
                     $$select public.request_scholarship_collect('cron')$$);
select cron.schedule('collect-scholarships-retry', '37 * * * *',
                     $$select public.retry_failed_scholarship_collect()$$);
