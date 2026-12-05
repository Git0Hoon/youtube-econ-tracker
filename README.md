# youtube-econ-tracker

지정한 유튜브 경제 채널의 새 영상을 수집하고 Gemini로 분석해 SQLite에 쌓은 뒤,
요약·주장 평가·팩트체크·언급 종목·채널 간 비교·과거 전망 적중률을 리포트로 만든다.

> 종목 추천이나 매수/매도 권유는 하지 않는다. 판단 재료만 제공한다.

## 흐름
1. 새 영상 감지 (YouTube Data API, 채널 업로드 재생목록)
2. Gemini API로 영상 분석 (공개 영상만, 무료 등급 하루 영상 8시간 한도)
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
| `data/tracker.db` | SQLite DB (저장소에 함께 커밋) |

## 테이블
- `channels` 채널, 성향 메모, 제목 필터 여부와 키워드
- `videos` 영상, 길이, 공개 여부, 분석 상태
- `analyses` Gemini 원본 응답, 요약, 모델/프롬프트 버전
- `claims` 주장, 근거 평가, 팩트체크
- `tickers`, `video_tickers` 언급 종목과 언급 맥락
- `predictions` 전망 (대상, 지표, 방향, 목표값, **기한·판정 기준 필수**)
- `outcomes` 판정 (적중/빗나감/판정불가)
- `gemini_usage` 일일 영상 처리 시간
- `channel_hit_rate` (뷰) 채널별 적중률

## 사용
```bash
export YOUTUBE_API_KEY=...   # 커밋 금지
export GEMINI_API_KEY=...
python scripts/init_db.py
python scripts/verify_channels.py
python -m unittest discover -s tests -t .
```
외부 패키지 없이 Python 3.10+ 표준 라이브러리만 사용한다.
