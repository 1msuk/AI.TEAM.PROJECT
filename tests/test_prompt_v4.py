"""프롬프트 v4: 기간을 답할 때 마감 시각 같은 조건을 빠뜨리지 않는다 (12-28 복학 답변에서 "16:00까지"가 빠진 사례)."""

from __future__ import annotations

from app.llm import load_prompt, parse_model_answer
from app.service import unsupported_numbers

SOURCE = ("2027학년도 1학기 1차 복학 신청 기간은 2027. 1. 4.(월) ~ 1. 26.(화)이다. "
          "각 차수 복학 신청 마지막 날은 16:00까지 접수한다.")


def test_v4_keeps_every_v3_rule_and_adds_conditions(settings):
    v3 = load_prompt(settings.prompts_dir, "v3").splitlines()
    v4 = load_prompt(settings.prompts_dir, "v4").splitlines()
    assert [line for line in v3 if line.strip() and line not in v4] == []   # v3에서 빠진 규칙이 없다
    added = "\n".join(line for line in v4 if line not in v3)
    for word in ("마감 시각", "방문 접수", "제출 서류", "자료에 없는 조건은 만들지 않는다"):
        assert word in added


def test_answer_with_deadline_time_passes_number_check():
    text = ("• 1차는 2027. 1. 4.부터 1. 26.까지입니다. [1]\n• 마지막 날은 16:00까지만 접수합니다. [1]\n"
            "[질문] 복학 신청 기간\n[추천] 어디서 해? | 승인은 얼마나 걸려?")
    out = parse_model_answer(text, 1)
    assert out.found and "16:00까지만" in out.text and len(out.followups) == 2
    assert unsupported_numbers(out.text, [SOURCE], "복학 신청 언제야?") == set()


def test_rewritten_time_would_be_rejected():
    """"16:00"을 "오후 4시"로 바꾸면 근거에 없는 숫자로 보고 답을 버릴 수 있어, v4가 표기를 그대로 쓰게 한다."""
    source = "복학 신청 마지막 날은 16:00까지 접수한다."
    assert unsupported_numbers("마지막 날은 오후 4시까지입니다.", [source], "복학 마감 언제야?")
