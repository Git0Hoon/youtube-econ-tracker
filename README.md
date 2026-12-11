# youtube-econ-tracker

지정한 유튜브 경제 채널의 새 영상을 수집하고 Gemini로 분석해 SQLite에 쌓은 뒤,
요약·주장 평가·팩트체크·언급 종목·채널 간 비교·과거 전망 적중률을 리포트로 만든다.

> 종목 추천이나 매수/매도 권유는 하지 않는다. 판단 재료만 제공한다.

## 흐름
1. 새 영상 감지 (YouTube Data API, 채널 업로드 재생목록)
2. Gemini API로 영상 분석 (공개 영상만, 무료 등급 키로 하루 영상 8시간)
3. `data/tracker.db`에 저장
4. Claude가 분석 리포트 작성
5. 기한이 지난 전망을 판정해 채널별 적중률 집계

## 구성
| 경로 | 내용 |
|---|---|
| `tracker/schema.sql` | DB 스키마 |
| `tracker/db.py` | 연결, 스키마 적용, 채널 등록, 제목 필터 |
| `config/channels.json` | 추적 채널과 경제 키워드 |
| `scripts/init_db.py` | DB 생성·채널 등록 |
| `scripts/verify_channels.py` | 핸들↔채널ID를 API로 재확인 |
| `tracker/detect.py`, `scripts/detect_videos.py` | 새 영상 감지 (2단계) |
| `tracker/analyze.py`, `scripts/analyze_videos.py` | Gemini 영상 분석 (3단계) |
| `data/tracker.db` | SQLite DB (저장소에 함께 커밋) |

## 테이블
- `channels` 채널, 성향 메모, 제목 필터 여부와 키워드
- `videos` 영상, 길이, 공개 여부, 분석 상태
- `analyses` Gemini 원본 응답, 요약, 모델/프롬프트 버전
- `claims` 주장, 근거 평가, 팩트체크
- `tickers`, `video_tickers` 언급 종목과 언급 맥락
- `predictions` 전망 (대상, 지표, 방향, 목표값, **기한·판정 기준 필수**)
- `outcomes` 판정 (적중/빗나감/판정불가)
- `gemini_usage` 일일 영상 처리 시간과 추정 비용(`cost_usd`)
- `channel_hit_rate` (뷰) 채널별 적중률

## 새 영상 감지 규칙
채널 업로드 재생목록(`UU…`)을 최신순으로 읽어 DB에 없는 영상만 `videos`에 넣는다. 아는 영상이 나오면 멈춘다.
설정은 `config/channels.json`의 `detection`.

| 경우 | 처리 |
|---|---|
| 라이브 예정·진행 중, 처리 중(길이 없음) | 넣지 않음. 끝나면 다음 실행에 잡힘 |
| 쇼츠: 180초 이하이면서 세로 화면 또는 `#shorts` | `skipped_filter` / `shorts` |
| SBS 두 채널 제목에 경제 키워드 없음 | `skipped_filter` / `title_filter` |
| 3시간 초과 (12시간 라이브 다시보기 등) | `skipped_filter` / `too_long` |
| 비공개·일부공개 | `skipped_private` |
| 그 외 | `pending` (Gemini 분석 대상) |

첫 실행은 채널마다 최근 분석 대상 3개(`initial_per_channel`)까지만 채운다.
API 쿼터는 채널당 실행 1회에 보통 1~2 units (하루 한도 10,000).

## Gemini 분석 규칙 (3단계)
대기(`pending`, `deferred_quota`) 공개 영상을 유튜브 URL로 Gemini에 보내 JSON 형식(`RESPONSE_SCHEMA`)으로 받는다.
설정은 `config/channels.json`의 `analysis` (기본 `gemini-3.8-flash`, 503이면 `gemini-3.6-flash`, 저해상도).

- **순서(묶음 안)**: 채널별 순번제. 가장 오래전에 분석된 채널부터 돌며 각 채널의 최신 영상을 하나씩.
- **순서**: `channel_priority` 묶음 순서(작을수록 먼저). 지금은 SBS 외 5채널 → SBS Biz → SBS 뉴스(2026-12-11 결정).
- **새 영상만(2026-12-11 결정)**: `max_age_hours`(36)보다 오래 전에 올라온 대기 영상은 분석하지 않고
  `skipped_filter`(`status_note='stale'`)로. 그날 8시간에 못 든 영상은 쌓이지 않고 버려진다.
- **키와 한도(2026-12-11 결정)**: 일일 실행은 결제가 연결되지 않은 프로젝트의 무료 키 `GEMINI_FREE_API_KEY`로
  하루 영상 8시간(`daily_video_seconds`, 태평양 시간 자정 리셋). 키가 없으면 멈추고, 유료 키로 대신 돌리지 않는다.
  결제 연결된 유료 키 `GEMINI_API_KEY`는 사용자가 정한 일괄 처리에만:
  `python scripts/analyze_videos.py --paid --budget 8 --only-deferred` (시간 한도 없이 이번 실행 8달러까지).
  유료 키 사용량은 `gemini_usage`에 `날짜/GEMINI_API_KEY` 행으로 따로 센다.
- **비용**: 응답 `usageMetadata` 토큰 × `prices` 단가표(날짜별)로 `gemini_usage.cost_usd`에 기록(무료 키도 같은 식으로 추정만).
  `daily_budget_usd`를 숫자로 두면 비용 상한도 건다. 단가 출처: https://ai.google.dev/gemini-api/docs/pricing
  (3.8/3.6 Flash: 2026-12-31까지 입력 $0.75·출력 $3.75, 2027-01-01부터 $1.50·$7.50 / 100만 토큰).
- **429**: 분당 한도일 수 있어 30·60·120초 기다려 다시 시도하고, 그래도 429면 그날은 중단.
- **저장**: 요약·원본 응답·모델 버전 → `analyses`, 주장과 근거 평가 → `claims`
  (팩트체크는 리포트 단계, 확인 가능한 주장은 `factcheck_note='확인 필요'`),
  전망 → `predictions` (기한·판정 기준 필수, 스키마 제약을 어기면 버림. 조건부 전망은 전제를 `condition_text`에 따로 두고, 기한까지 조건이 안 맞으면 판정 불가), 종목 → `tickers`/`video_tickers` (맥락과 어조만).
- 기한을 말하지 않은 전망은 단기 표현이면 게시일+30일, 그 밖에는 +90일로 정하고 `deadline_inferred=1`.

## 사용
```bash
export YOUTUBE_API_KEY=...   # 커밋 금지
export GEMINI_API_KEY=...
python scripts/init_db.py
python scripts/verify_channels.py
python scripts/detect_videos.py --dry-run   # 확인만
python scripts/detect_videos.py             # DB에 추가
python scripts/analyze_videos.py --dry-run  # 분석 순서·한도 확인
python scripts/analyze_videos.py --limit 3  # 3개만 분석
python -m unittest discover -s tests -t .
```
외부 패키지 없이 Python 3.10+ 표준 라이브러리만 사용한다.
