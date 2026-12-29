// deno test supabase/functions/collect-scholarships/lib_test.ts
import { deepStrictEqual as assertEquals } from "node:assert";
import { clean, cleanUrl, dedupe, normalize, parseDate, pickLatestPath, retryable, scrub } from "./lib.ts";

Deno.test("최신 (대학생) 파일 주소를 고른다", () => {
  const spec = {
    paths: {
      "/15028252/v1/uddi:old": { get: { summary: "한국장학재단_학자금지원정보(대학생)_20261014" } },
      "/15028252/v1/uddi:new": { get: { summary: "한국장학재단_학자금지원정보(대학생)_20261110" } },
      "/15028252/v1/uddi:other": { get: { summary: "한국장학재단_학자금지원정보_20991231" } },
    },
  };
  assertEquals(pickLatestPath(spec), { path: "/15028252/v1/uddi:new", file: "20261110" });
  assertEquals(pickLatestPath({}), null);
});

Deno.test("날짜 형식을 맞추고 없는 날짜는 버린다", () => {
  assertEquals(parseDate("2026-11-01"), "2026-11-01");
  assertEquals(parseDate("2026.1.5"), "2026-01-05");
  assertEquals(parseDate("20261231"), "2026-12-31");
  assertEquals(parseDate("2026-02-30"), null);
  assertEquals(parseDate("상시"), null);
  assertEquals(parseDate(null), null);
});

Deno.test("빈 값·'-'는 null, 공백 정리", () => {
  assertEquals(clean("  성적  우수 "), "성적 우수");
  assertEquals(clean("-"), null);
  assertEquals(clean(""), null);
  assertEquals(clean("가".repeat(10), 3), "가가가");
});

Deno.test("홈페이지는 http/https만", () => {
  assertEquals(cleanUrl("www.kosaf.go.kr"), "https://www.kosaf.go.kr/");
  assertEquals(cleanUrl("javascript:alert(1)"), null);
  assertEquals(cleanUrl("없음"), null);
});

Deno.test("필수 칸이 없으면 버리고, 시작일이 종료일보다 늦으면 날짜를 비운다", async () => {
  assertEquals(await normalize({ 상품명: "x" }, "20261110", "t"), { error: "운영기관명 없음" });
  const out = await normalize(
    { 운영기관명: "대구시", 상품명: "대구 청년 장학금", 모집시작일: "2026-12-10", 모집종료일: "2026-12-01" },
    "20261110", "t");
  if (!("ok" in out)) throw new Error("검증 실패");
  assertEquals([out.ok.apply_start, out.ok.apply_end], [null, null]);
  assertEquals(out.ok.source_key.length, 64);
});

Deno.test("같은 장학금(띄어쓰기만 다름)은 고유 키가 같아 하나로 합친다", async () => {
  const a = await normalize({ 운영기관명: "대구시", 상품명: "대구 청년 장학금", 지원내역: "1" }, "f", "t");
  const b = await normalize({ 운영기관명: "대구시 ", 상품명: "대구청년장학금", 지원내역: "2" }, "f", "t");
  if (!("ok" in a) || !("ok" in b)) throw new Error("검증 실패");
  assertEquals(a.ok.source_key, b.ok.source_key);
  assertEquals(dedupe([a.ok, b.ok]).length, 1);
});

Deno.test("재시도는 연결 오류·429·5xx만", () => {
  assertEquals([null, 429, 500, 503, 401, 403, 404].map(retryable), [true, true, true, true, false, false, false]);
});

Deno.test("오류 메시지에서 인증키를 지운다", () => {
  const key = "abc+/=123";
  const msg = `GET https://api.odcloud.kr/x?serviceKey=${encodeURIComponent(key)}&page=1 실패 ${key}`;
  const out = scrub(msg, [key]);
  assertEquals(out.includes(key) || out.includes(encodeURIComponent(key)), false);
});
