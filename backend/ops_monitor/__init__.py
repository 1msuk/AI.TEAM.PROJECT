"""운영 모니터링 (별도 모듈). 기존 app 패키지는 읽기만 하고 수정하지 않는다.

    checks.py     점검 항목 3개: 기준값, 판정, 원인과 개선 방법
    server.py     기존 서버에 모니터링 주소 2개를 더한 실행 파일
    monitor.html  관리자 화면 (/monitor)
    demo.py       정상·비정상 상황을 가짜 데이터로 보여 주는 시연용 서버

실행: uvicorn ops_monitor.server:app --app-dir backend
설명: docs/ops-monitoring.md
"""
