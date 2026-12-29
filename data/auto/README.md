# 학사정보 자동 수집

매일 04:17(한국 시간)에 GitHub Actions가 6개 대학 홈페이지를 확인합니다. 코드는 [`tools/auto_collect.py`](../../tools/auto_collect.py), 실행 설정은 [`auto-collect.yml`](../../.github/workflows/auto-collect.yml)입니다.

| 대상 | 반영 방식 | 사람이 할 일 |
|---|---|---|
| 학사일정 | 검사를 모두 통과하면 바로 반영 | 걸린 학교는 이슈로 알림. 학교 홈페이지와 비교 후 `accept`로 실행 |
| 학사공지·장학공지 | PR | 확인하고 병합. 빼고 싶은 글은 원문 파일에서 지우고 병합 |
| 지금 쓰는 출처 페이지 | 바뀌면 PR로 알림 | 기존 자료를 직접 고침 |

**학사일정을 막는 경우:** 요일이 날짜와 다름, 10개 미만, 개강 없음, 사람이 확인해 둔 자료와 날짜가 다름, 남은 일정이 한꺼번에 바뀜, 개강·중간·기말이 지난번과 다름.

**지키는 것:** `robots.txt`가 막은 주소는 수집하지 않습니다(대구대 `/article/` 공지 포함). 규칙을 확인할 수 없으면 수집하지 않습니다. 요청 사이 2초 간격, 학교 주소 밖으로 나가지 않음, 명단·합격자 글은 본문을 열지 않음, 휴대전화·학번 모양 숫자는 가림.

| 파일 | 내용 |
|---|---|
| `sources.json` | 학교별 주소. 공지 주소가 `null`이면 아직 확인 전이라 수집하지 않음 |
| `state.json` | 이미 본 공지와 페이지 지문 (자동 생성) |

**처음 한 번 설정:** ① Settings → Actions → General → *Allow GitHub Actions to create and approve pull requests* 켜기 ② Render의 Deploy Hook 주소를 저장소 Secret `RENDER_DEPLOY_HOOK`에 넣기 (주소가 곧 비밀번호이므로 코드나 채팅에 적지 않기)
