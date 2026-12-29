// 수집기의 순수 로직 (네트워크·DB 없이 테스트할 수 있는 부분). index.ts가 가져다 쓴다.

export const NAMESPACE = "15028252/v1"; // 공공데이터포털: 한국장학재단_학자금지원정보
export const SPEC_URL = `https://infuser.odcloud.kr/oas/docs?namespace=${NAMESPACE}`;
export const API_BASE = "https://api.odcloud.kr/api";
// 사양 문서를 못 읽을 때 쓰는 마지막으로 확인한 파일 (2026-12-29 확인: (대학생)_20261110)
export const FALLBACK_PATH = "/15028252/v1/uddi:5f7d9941-264f-4e3b-be06-94e9e863a54e";
export const FALLBACK_FILE = "20261110";

export type Row = Record<string, unknown>;

export interface Scholarship {
  source_key: string;
  provider: string;
  name: string;
  provider_type: string | null;
  product_type: string | null;
  aid_type: string | null;
  univ_type: string | null;
  grade_type: string | null;
  major_type: string | null;
  grade_criteria: string | null;
  income_criteria: string | null;
  support_detail: string | null;
  special_qualification: string | null;
  residency: string | null;
  selection_method: string | null;
  selection_count: string | null;
  restriction: string | null;
  recommendation: string | null;
  documents: string | null;
  homepage: string | null;
  apply_start: string | null;
  apply_end: string | null;
  source_file: string;
  raw: Row;
  collected_at: string;
}

/**
 * 공공데이터포털은 매달 새 파일을 올릴 때마다 주소(uddi)가 바뀐다.
 * 사양 문서(Swagger)의 paths에서 "(대학생)_YYYYMMDD"가 가장 늦은 것을 고른다.
 */
export function pickLatestPath(spec: { paths?: Record<string, Record<string, { summary?: string }>> }):
  { path: string; file: string } | null {
  let best: { path: string; file: string } | null = null;
  for (const [path, ops] of Object.entries(spec.paths ?? {})) {
    const summary = ops?.get?.summary ?? "";
    const m = summary.match(/\(대학생\)_(\d{8})/);
    if (m && (!best || m[1] > best.file)) best = { path, file: m[1] };
  }
  return best;
}

/** 칸 값 정리: 문자열로, 앞뒤 공백·연속 공백 제거, 최대 길이, 빈 값·"-"는 null */
export function clean(value: unknown, max = 2000): string | null {
  if (value === null || value === undefined) return null;
  const s = String(value).replace(/\s+/g, " ").trim();
  if (!s || s === "-" || s.toLowerCase() === "null") return null;
  return s.slice(0, max);
}

/** "2026-11-01", "2026.11.01", "20261101", "2026/11/1" → "2026-11-01". 실제 없는 날짜(2월 30일)는 null */
export function parseDate(value: unknown): string | null {
  const s = clean(value, 40);
  if (!s) return null;
  const m = s.match(/^(\d{4})[-./]?\s*(\d{1,2})[-./]?\s*(\d{1,2})/);
  if (!m) return null;
  const [y, mo, d] = [Number(m[1]), Number(m[2]), Number(m[3])];
  if (y < 2000 || y > 2100) return null;
  const dt = new Date(Date.UTC(y, mo - 1, d));
  if (dt.getUTCFullYear() !== y || dt.getUTCMonth() !== mo - 1 || dt.getUTCDate() !== d) return null;
  return dt.toISOString().slice(0, 10);
}

export function cleanUrl(value: unknown): string | null {
  let s = clean(value, 500);
  if (!s) return null;
  if (/^www\./i.test(s)) s = `https://${s}`;
  try {
    const u = new URL(s);
    return u.protocol === "http:" || u.protocol === "https:" ? u.toString() : null;
  } catch {
    return null;
  }
}

export async function sourceKey(provider: string, name: string): Promise<string> {
  const norm = (t: string) => t.replace(/\s+/g, "").toLowerCase();
  const bytes = new TextEncoder().encode(`${norm(provider)}|${norm(name)}`);
  const hash = await crypto.subtle.digest("SHA-256", bytes);
  return [...new Uint8Array(hash)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

/**
 * 원본 한 줄 → 저장할 장학금 한 줄. 필수 칸(운영기관명, 상품명)이 없으면 이유와 함께 null.
 * 모집 시작일이 종료일보다 늦으면 두 날짜를 비운다 (DB 제약을 어기지 않게).
 */
export async function normalize(row: Row, sourceFile: string, now: string):
  Promise<{ ok: Scholarship } | { error: string }> {
  const provider = clean(row["운영기관명"], 200);
  const name = clean(row["상품명"], 300);
  if (!provider) return { error: "운영기관명 없음" };
  if (!name) return { error: "상품명 없음" };
  let start = parseDate(row["모집시작일"]);
  let end = parseDate(row["모집종료일"]);
  if (start && end && start > end) start = end = null;
  return {
    ok: {
      source_key: await sourceKey(provider, name),
      provider, name,
      provider_type: clean(row["운영기관구분"], 100),
      product_type: clean(row["상품구분"], 100),
      aid_type: clean(row["학자금유형구분"], 100),
      univ_type: clean(row["대학구분"], 200),
      grade_type: clean(row["학년구분"], 200),
      major_type: clean(row["학과구분"], 200),
      grade_criteria: clean(row["성적기준 상세내용"]),
      income_criteria: clean(row["소득기준 상세내용"]),
      support_detail: clean(row["지원내역 상세내용"]),
      special_qualification: clean(row["특정자격 상세내용"]),
      residency: clean(row["지역거주여부 상세내용"]),
      selection_method: clean(row["선발방법 상세내용"]),
      selection_count: clean(row["선발인원 상세내용"]),
      restriction: clean(row["자격제한 상세내용"]),
      recommendation: clean(row["추천필요여부 상세내용"]),
      documents: clean(row["제출서류 상세내용"]),
      homepage: cleanUrl(row["홈페이지 주소"]),
      apply_start: start, apply_end: end,
      source_file: sourceFile,
      raw: row,
      collected_at: now,
    },
  };
}

/** 같은 파일 안에 같은 장학금(고유 키)이 두 번 있으면 마지막 것만 남긴다 (upsert 한 번에 같은 키가 둘이면 오류) */
export function dedupe(items: Scholarship[]): Scholarship[] {
  const byKey = new Map<string, Scholarship>();
  for (const it of items) byKey.set(it.source_key, it);
  return [...byKey.values()];
}

/** 다시 시도할 만한 오류인지: 시간 초과·연결 오류·429·5xx만. 401/403(인증키 문제)은 다시 해도 같다 */
export function retryable(status: number | null): boolean {
  return status === null || status === 429 || status >= 500;
}

/** 오류 메시지에서 인증키를 지운다 (로그 표에 비밀 값이 남지 않게) */
export function scrub(message: string, secrets: (string | undefined)[]): string {
  let out = message;
  for (const s of secrets) {
    if (s) {
      out = out.split(s).join("[가림]");
      out = out.split(encodeURIComponent(s)).join("[가림]");
    }
  }
  return out.replace(/serviceKey=[^&\s"]+/gi, "serviceKey=[가림]").slice(0, 1000);
}
