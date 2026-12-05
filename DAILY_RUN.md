# 매일 아침 리포트 실행 절차

예약 작업이 매일 06:17(한국 시간)에 새 세션을 열어 이 절차를 따른다. 목표는 07:30까지 리포트 갱신.
사용자는 한국어로 소통한다. 종목 추천·매매 권유는 쓰지 않는다. 판단 재료만.

## 0. 준비
- 작업 브랜치는 항상 `claude/daily-reports`. 원격에 있으면 받아서 `origin/main`을 병합하고, 없으면 `origin/main`에서 만든다.
  (전날 DB가 이 브랜치에 쌓이므로 main만 보고 시작하면 같은 영상을 또 분석하게 된다.)
- `GEMINI_API_KEY`, `YOUTUBE_API_KEY`가 없으면 추측하거나 대체하지 말고, 없다고 보고하고 멈춘다.
- `python -m unittest discover -s tests`가 실패하면 진행하지 말고 보고한다.

## 1. 새 영상 감지
`python scripts/detect_videos.py`

## 2. Gemini 분석 (무료 한도: 공개 영상만, 하루 영상 8시간)
`python scripts/analyze_videos.py` — 순번제와 한도 처리는 스크립트가 한다. 429가 나면 그날은 멈추고 남은 영상은 다음 날로.

## 3. 팩트체크
- 직전 리포트 이후 분석분과 이월분 중 `factcheck_status='not_checked' AND factcheck_note='확인 필요'`인 주장을 본다.
- 시장 영향이 큰 것(지수·종목 수치, 정책·공시, 거시 지표, 큰 사건)부터 웹 검색으로 확인한다. 하루 30~40개 정도, 시간이 모자라면 나머지는 다음 날.
- 판정: `true`, `mostly_true`, `mixed`, `false`, `unverifiable`. 메모는 무엇이 맞고 무엇을 확인 못 했는지 한두 문장, 출처 URL 첨부.
- `data/factchecks/<날짜>.json`에 쓰고 `python scripts/apply_factchecks.py data/factchecks/<날짜>.json`.

## 4. 편집 원고 (리포트 본문)
`reports/editorial/<날짜>.md`에 쓴다. 형식은 `reports/editorial/2026-12-05.md`를 따른다. 영상별 정리는 쓰지 않고, 여러 영상을 비교한 최종 정리만 짧게.
- `## 한 줄 결론`: 지수 방향, 가장 많이 거론된 섹터, 조심하자는 섹터를 두세 문장으로.
- `## 지수 전망`: 현재 수치, 단기·중기 방향에 대한 채널 의견 분포(편 수), 방향을 가를 변수(일정), 녹화 시점 차이.
- `## 섹터별 정리`: 표(섹터 | 채널 분위기(편 수) | 근거 | 위험). 팩트체크로 확인된 근거는 (확인) 표시.
- `## 섹터별로 채널들이 꼽은 종목`: 영상에서 긍정적으로 언급된 종목을 섹터별로, 같은 방향 2편 이상을 앞에. 조심하라고 한 종목도 따로. 이것은 채널 의견 모음이지 추천이 아님을 한 줄로 밝힌다(사용자 지침, 2026-12-05).

## 5. 리포트 생성
`python scripts/build_report.py --date <한국 날짜>` → `reports/<날짜>.md`, `.html`, `reports` 테이블 기록.
새로 분석된 영상이 없으면 리포트를 만들지 않고 그렇게 보고한다.

## 6. 발행
- 웹 페이지 갱신: artifact slug `dad8ea0c-60cd-4f71-a0c9-d39b7219b15c`에 `reports/<날짜>.html`을 `index.html`로 새 버전 발행(라벨은 날짜). 링크는 그대로 https://claude.ai/artifact/U2QQkoX1f8UBsnp5RBacPm
  발행 도구가 없으면 그렇게 보고하고, 저장소의 html 경로를 대신 알린다.
- 커밋해서 `claude/daily-reports`에 푸시. 열린 PR(→ main)이 없으면 새로 연다. 머지는 사용자가 한다.

## 7. 마무리 보고 (휴대폰 알림으로 감)
세 줄 이내: 분석 영상 수와 사용 한도, 팩트체크 수와 '사실 아님'·'일부 사실' 개수, 오늘의 핵심 한 줄, 리포트 링크. 실패한 단계가 있으면 맨 앞에.
