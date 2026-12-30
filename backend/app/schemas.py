"""화면과 서버가 주고받는 JSON 모양 (응답). FastAPI /docs 문서도 이 정의로 만들어진다.

요청 모양(AskIn 등)은 main.py에 있다. 필드를 바꾸면 frontend/index.html의 renderAnswer와 README 'API'도 함께 고친다.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class SourceOut(BaseModel):
    document_id: str
    file: str = Field(description="근거 파일명")
    page: int = Field(description="근거 쪽 번호 (1부터)")
    excerpt: str = Field(description="원문 일부")
    url: str | None = Field(None, description="외부 공개 자료(수집한 장학금)일 때만: 누르면 열 기관 홈페이지. "
                                              "이 값이 있으면 PDF가 아니므로 /api/documents/{id}/file을 부르지 않는다")


class AiErrorOut(BaseModel):
    code: Literal["ai_timeout", "ai_busy", "ai_unavailable", "ai_config", "ai_blocked", "ai_bad_response"]
    message: str = Field(description="화면에 그대로 보여 줄 안내 문장")
    retryable: bool = Field(description="true면 화면에 '다시 시도' 버튼을 보여 준다")


class AskOut(BaseModel):
    answer: str
    sources: list[SourceOut] = Field(default_factory=list)
    found: bool = Field(description="학교 자료나 내 자료를 근거로 답했는지")
    mode: Literal["grounded", "general", "not_found", "error", "crisis", "moderated"]
    school: str | None = Field(None, description="이번 질문에 적용한 학교. 없으면 전체")
    lang: Literal["ko", "en"] = "ko"
    log_id: int
    latency_ms: int
    prompt_version: str
    understood: str = Field("", description="AI가 이해한 질문. 없으면 빈 문자열")
    followups: list[str] = Field(default_factory=list, description="이어서 물어볼 질문 (최대 3개)")
    masked: list[str] = Field(default_factory=list,
                              description="외부 AI에 보내기 전에 가린 개인정보 종류. 값은 담지 않는다 (예: ['학번'])")
    error: AiErrorOut | None = Field(None, description="mode가 error일 때만 있음")


class ErrorOut(BaseModel):
    """4xx·5xx 공통 오류."""
    detail: str = Field(description="화면에 그대로 보여 줄 안내 문장")
    code: str = Field(description="오류 종류 (예: invalid_input, rate_limited)")
    retryable: bool = Field(description="잠시 뒤 그대로 다시 보내면 될 수 있는지")
