"""실제 대학 학사 자료 PDF 생성 스크립트.

data/schools/src/*.txt (사람이 고치는 원문)를 읽어 data/schools/*.pdf 로 만든다.
원문은 각 대학 공식 홈페이지에서 확인한 사실만 담으며, 첫 쪽 머리에 출처와 확인일을 넣는다.

원문 형식:
    # 문서 제목
    출처: ...
    확인일: YYYY-MM-DD
    주의: ... (선택)
    ===쪽===
    ## 소제목
    문장 한 줄 = 문단 하나

사용법:
    python tools/make_school_pdfs.py            # 전체 생성
    python tools/make_school_pdfs.py --check    # 원문 형식만 검사 (LibreOffice 불필요)
    python tools/make_school_pdfs.py --only 이름 # 그 원문만 생성 (확장자 없이, 여러 개 가능)
"""

from __future__ import annotations

import argparse
import html
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "data" / "schools" / "src"
OUT_DIR = ROOT / "data" / "schools"
PAGE_MARK = "===쪽==="
META_KEYS = ("출처", "확인일", "주의")


@dataclass
class SourceDoc:
    """원문 파일 하나를 파싱한 결과."""

    name: str
    title: str
    meta: dict[str, str]
    pages: list[list[str]] = field(default_factory=list)


def parse(path: Path) -> SourceDoc:
    """원문을 읽어 제목·메타·쪽 목록으로 나눈다. 형식 오류는 ValueError로 알린다."""
    lines = [ln.rstrip() for ln in path.read_text(encoding="utf-8").splitlines()]
    if not lines or not lines[0].startswith("# "):
        raise ValueError(f"{path.name}: 첫 줄은 '# 제목' 이어야 합니다.")
    title = lines[0][2:].strip()
    meta: dict[str, str] = {}
    pages: list[list[str]] = []
    current: list[str] | None = None
    for ln in lines[1:]:
        if ln.strip() == PAGE_MARK:
            current = []
            pages.append(current)
            continue
        if current is None:
            key, sep, value = ln.partition(":")
            if sep and key.strip() in META_KEYS:
                meta[key.strip()] = value.strip()
            continue
        if ln.strip():
            current.append(ln.strip())
    for key in ("출처", "확인일"):
        if key not in meta:
            raise ValueError(f"{path.name}: '{key}:' 줄이 없습니다.")
    if not pages or not all(pages):
        raise ValueError(f"{path.name}: 비어 있는 쪽이 있습니다.")
    return SourceDoc(path.stem, title, meta, pages)


def page_html(doc: SourceDoc, no: int) -> str:
    """한 쪽 분량의 HTML. 첫 쪽에는 제목과 출처 상자를 넣고, 모든 쪽 끝에 출처 줄을 넣는다."""
    parts: list[str] = []
    if no == 1:
        # 제목은 "문서:" 머리말을 붙여 검색에는 쓰이고 답변 문장으로는 뽑히지 않게 한다.
        parts.append(f"<h1>문서: {html.escape(doc.title)}</h1>")
        box = "".join(
            f"<p><b>{k}</b>: {html.escape(doc.meta[k])}</p>" for k in META_KEYS if k in doc.meta
        )
        parts.append(f'<div class="meta">{box}</div>')
    for ln in doc.pages[no - 1]:
        if ln.startswith("## "):
            parts.append(f"<h2>{html.escape(ln[3:])}</h2>")
        else:
            parts.append(f"<p>{html.escape(ln)}</p>")
    style = (
        'body{font-family:"Noto Sans CJK KR","NanumGothic",sans-serif;font-size:11pt;line-height:1.55}'
        "h1{font-size:17pt}h2{font-size:13pt;margin-top:14pt}"
        ".meta{border:1px solid #999;padding:4pt 8pt;font-size:9.5pt}"
        ".foot{margin-top:18pt;font-size:8.5pt;color:#555}"
    )
    return f'<html><head><meta charset="utf-8"><style>{style}</style></head><body>{"".join(parts)}</body></html>'


def build(src_dir: Path = SRC_DIR, out_dir: Path = OUT_DIR, only: set[str] | None = None) -> list[Path]:
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        sys.exit("LibreOffice(soffice)가 필요합니다. 설치 후 다시 실행하세요.")
    from pypdf import PdfReader, PdfWriter  # 쪽 단위 PDF를 합칠 때만 필요

    out_dir.mkdir(parents=True, exist_ok=True)
    made: list[Path] = []
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        for src in sorted(src_dir.glob("*.txt")):
            if only is not None and src.stem not in only:
                continue
            doc = parse(src)
            writer = PdfWriter()
            # HTML 쪽 나눔은 변환기마다 다르게 처리되므로 쪽마다 PDF를 만든 뒤 합친다.
            for no in range(1, len(doc.pages) + 1):
                page_src = tmp_path / f"p{len(made)}_{no}.html"
                page_src.write_text(page_html(doc, no), encoding="utf-8")
                subprocess.run(
                    [soffice, "--headless", "--convert-to", "pdf:writer_web_pdf_Export",
                     "--outdir", str(tmp_path), str(page_src)],
                    check=True, capture_output=True, timeout=120,
                )
                for page in PdfReader(page_src.with_suffix(".pdf")).pages:
                    writer.add_page(page)
            writer.add_metadata({"/Title": doc.title, "/Subject": f"출처: {doc.meta['출처']}"})
            target = out_dir / f"{doc.name}.pdf"
            with target.open("wb") as fh:
                writer.write(fh)
            made.append(target)
    return made


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="원문 형식만 검사")
    parser.add_argument("--only", nargs="+", help="만들 원문 이름 (확장자 없이)")
    args = parser.parse_args()
    if args.check:
        for src in sorted(SRC_DIR.glob("*.txt")):
            doc = parse(src)
            print(f"OK  {src.name}  ({len(doc.pages)}쪽)")
        return
    for path in build(only=set(args.only) if args.only else None):
        print("생성:", path.relative_to(ROOT))


if __name__ == "__main__":
    main()
