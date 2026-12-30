-- 콘텐츠 제작 Agent(장학금 소식) 결과 표 (2026-12-30)
-- 서버(pg_store.py)가 시작할 때 없으면 자동으로 만든다. 권한 문제로 자동 생성이 안 될 때만 Supabase SQL Editor에서 실행한다.
-- 상태: pending(승인 대기) → published(관리자 승인, 공지 배너에 반영) / rejected(반려)
--       skipped(모집 중 장학금 없음 등으로 만들지 않음) / failed(데이터를 불러오지 못함)

create table if not exists content_posts (
  id             bigserial primary key,
  created_at     timestamptz not null default now(),
  created_by     text not null,                -- 실행한 관리자 아이디 (예약 실행이면 'schedule')
  trigger        text not null,                -- manual(버튼) / schedule(예약)
  status         text not null check (status in ('pending', 'published', 'rejected', 'skipped', 'failed')),
  mode           text not null,                -- ai(Gemini 문안) / template(AI 없이 표 형식) / none
  item_count     integer not null default 0,   -- 콘텐츠에 넣은 장학금 수
  payload_json   text not null default '{}',   -- 제목·게시글·배너 문구·카드뉴스·장학금 목록
  trace_json     text not null default '[]',   -- 실행 과정 (목표 이해 → … → 종료)
  decided_at     timestamptz,
  decided_by     text,
  decision_note  text
);
create index if not exists idx_content_posts_created_at on content_posts (created_at);

-- RLS를 켜고 정책을 만들지 않는다: 공개 키(anon)·로그인 키로는 읽기·쓰기 불가, 서버만 사용
alter table content_posts enable row level security;
