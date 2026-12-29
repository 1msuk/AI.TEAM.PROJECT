// Supabase Edge Function: collect-scholarships
// 한국장학재단 학자금 지원정보(대학생)를 공공데이터포털 API에서 받아 검증한 뒤 scholarships 표에 upsert하고,
// 실행 결과를 collect_runs 표에 남긴다. pg_cron이 1시간마다 public.request_scholarship_collect()로 부른다.
//
// 호출 권한: 헤더 x-collector-token이 Vault의 scholarship_collector_token과 같아야 한다 (아니면 401).
//           배포할 때 verify_jwt=false로 두고 이 토큰으로 직접 확인한다 (pg_cron은 사용자 JWT가 없음).
// 비밀 값: DATA_GO_KR_SERVICE_KEY (Edge Function Secret). SUPABASE_URL·SUPABASE_SERVICE_ROLE_KEY는 Supabase가 넣어 줌.
import { createClient } from "npm:@supabase/supabase-js@2";
import {
  API_BASE, dedupe, FALLBACK_FILE, FALLBACK_PATH, normalize, pickLatestPath, retryable, type Row,
  type Scholarship, scrub, SPEC_URL,
} from "./lib.ts";

const PER_PAGE = 1000;
const MAX_PAGES = 10;            // 1,925줄(2026-11 기준) → 2쪽. 예상보다 커져도 1만 줄에서 멈춤
const MAX_ATTEMPTS = 3;          // 같은 요청은 최대 3번 (1초, 3초 쉬고 다시)
const BACKOFF_MS = [1000, 3000];
const TIMEOUT_MS = 20000;
const UPSERT_BATCH = 500;

const supabase = createClient(Deno.env.get("SUPABASE_URL")!, Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!, {
  auth: { persistSession: false },
});

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

class FetchError extends Error {
  constructor(message: string, readonly status: number | null) { super(message); }
}

/** 제한적인 재시도: 시간 초과·연결 오류·429·5xx만 최대 MAX_ATTEMPTS번 */
async function fetchJson(url: string, counter: { attempts: number }): Promise<any> {
  let last: FetchError | null = null;
  for (let i = 0; i < MAX_ATTEMPTS; i++) {
    counter.attempts++;
    try {
      const res = await fetch(url, { signal: AbortSignal.timeout(TIMEOUT_MS), headers: { Accept: "application/json" } });
      const text = await res.text();
      if (!res.ok) throw new FetchError(`HTTP ${res.status}: ${text.slice(0, 200)}`, res.status);
      try {
        return JSON.parse(text);
      } catch {
        // 공공데이터포털은 인증키 오류를 XML로 돌려줄 때가 있다
        throw new FetchError(`JSON이 아닌 응답: ${text.slice(0, 200)}`, 502);
      }
    } catch (e) {
      last = e instanceof FetchError ? e : new FetchError(`연결 오류: ${(e as Error).message}`, null);
      if (!retryable(last.status) || i === MAX_ATTEMPTS - 1) break;
      await new Promise((r) => setTimeout(r, BACKOFF_MS[i] ?? 3000));
    }
  }
  throw last!;
}

function serviceKey(): string | undefined {
  const raw = Deno.env.get("DATA_GO_KR_SERVICE_KEY")?.trim();
  if (!raw) return undefined;
  // 포털의 'Encoding' 키(%가 들어 있음)를 넣었어도 동작하게 한 번 풀어 둔다 (URLSearchParams가 다시 인코딩)
  try { return raw.includes("%") ? decodeURIComponent(raw) : raw; } catch { return raw; }
}

Deno.serve(async (req) => {
  if (req.method !== "POST") return json({ error: "POST만 받습니다" }, 405);

  // 1) 호출 권한 확인 (토큰 값은 Vault 안에서만 비교)
  const token = req.headers.get("x-collector-token") ?? "";
  const { data: allowed, error: authErr } = await supabase.rpc("collector_token_ok", { p_token: token });
  if (authErr) return json({ error: "권한 확인 실패" }, 500);
  if (!allowed) return json({ error: "호출 권한이 없습니다" }, 401);

  const body = await req.json().catch(() => ({}));
  const trigger = ["cron", "manual", "retry"].includes(body?.trigger) ? body.trigger : "manual";
  const retryOf = Number.isInteger(body?.retry_of) ? body.retry_of : null;

  // 2) 이미 도는 수집이 있으면 겹치지 않게 건너뜀 (정시 수집과 '다시 수집' 버튼이 겹칠 때)
  const { data: running } = await supabase.from("collect_runs").select("id")
    .eq("job", "scholarships").eq("status", "running")
    .gte("started_at", new Date(Date.now() - 10 * 60_000).toISOString()).limit(1);
  if (running?.length) return json({ skipped: true, reason: "이미 수집 중", run_id: running[0].id }, 409);

  const started = Date.now();
  const { data: run, error: runErr } = await supabase.from("collect_runs")
    .insert({ trigger, retry_of: retryOf, status: "running" }).select("id").single();
  if (runErr) return json({ error: `수집 기록을 만들지 못함: ${runErr.message}` }, 500);

  const key = serviceKey();
  const counter = { attempts: 0 };
  const stats = { fetched: 0, valid: 0, invalid: 0, upserted: 0 };
  let sourceFile = FALLBACK_FILE;
  let status: "success" | "partial" | "failed" = "success";
  let errorMsg: string | null = null;
  const invalidReasons: Record<string, number> = {};

  try {
    if (!key) throw new FetchError("DATA_GO_KR_SERVICE_KEY 비밀 값이 설정되지 않았습니다", 401);

    // 3) 최신 파일 주소 찾기 (못 찾으면 마지막으로 확인한 주소)
    let path = FALLBACK_PATH;
    try {
      const latest = pickLatestPath(await fetchJson(SPEC_URL, counter));
      if (latest) ({ path, file: sourceFile } = latest);
    } catch (e) {
      console.warn("사양 문서를 읽지 못해 마지막으로 확인한 주소를 씀:", (e as Error).message);
    }

    // 4) 쪽 단위로 받기
    const rows: Row[] = [];
    let pageError: FetchError | null = null;
    for (let page = 1; page <= MAX_PAGES; page++) {
      const url = `${API_BASE}${path}?${new URLSearchParams({
        page: String(page), perPage: String(PER_PAGE), returnType: "JSON", serviceKey: key,
      })}`;
      let res: any;
      try {
        res = await fetchJson(url, counter);
      } catch (e) {
        pageError = e as FetchError;   // 앞쪽은 받았으면 받은 만큼은 저장 (partial)
        break;
      }
      const data: Row[] = Array.isArray(res?.data) ? res.data : [];
      rows.push(...data);
      const total = Number(res?.totalCount ?? res?.matchCount ?? 0);
      if (!data.length || rows.length >= total) break;
    }
    stats.fetched = rows.length;
    if (!rows.length && pageError) throw pageError;

    // 5) 검증 → 같은 키 합치기 → upsert
    const now = new Date().toISOString();
    const good: Scholarship[] = [];
    for (const r of rows) {
      const out = await normalize(r, sourceFile, now);
      if ("ok" in out) good.push(out.ok);
      else invalidReasons[out.error] = (invalidReasons[out.error] ?? 0) + 1;
    }
    stats.invalid = rows.length - good.length;
    const unique = dedupe(good);
    stats.valid = unique.length;
    for (let i = 0; i < unique.length; i += UPSERT_BATCH) {
      const { error } = await supabase.from("scholarships")
        .upsert(unique.slice(i, i + UPSERT_BATCH), { onConflict: "source_key" });
      if (error) throw new FetchError(`저장 실패: ${error.message}`, 500);
      stats.upserted += Math.min(UPSERT_BATCH, unique.length - i);
    }

    if (pageError) {
      status = "partial";
      errorMsg = `일부 쪽을 받지 못함: ${pageError.message}`;
    } else if (stats.invalid) {
      status = "partial";
      errorMsg = `검증 실패 ${stats.invalid}줄: ${JSON.stringify(invalidReasons)}`;
    }
  } catch (e) {
    status = "failed";
    errorMsg = (e as Error).message;
  }

  const finished = { status, ...stats, attempts: counter.attempts, source_file: sourceFile,
    error: errorMsg ? scrub(errorMsg, [key, Deno.env.get("DATA_GO_KR_SERVICE_KEY")]) : null,
    finished_at: new Date().toISOString(), duration_ms: Date.now() - started };
  await supabase.from("collect_runs").update(finished).eq("id", run.id);
  return json({ run_id: run.id, trigger, ...finished }, status === "failed" ? 502 : 200);
});
