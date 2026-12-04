# Slack Image Collector

Slack 채널에 올라온 이미지를 모두 다운로드하고 각 이미지가 첨부된 **원본 메시지의 텍스트·날짜·작성자·permalink**를 `metadata.csv` / `metadata.jsonl`로 저장합니다.

## 1. Slack App 준비 (최초 1회)

1. https://api.slack.com/apps → **Create an App** → *From scratch* 아래의 **Paste a manifest** 선택 → **Continue**
2. workspace를 고르고 [slack_app_manifest.yaml](slack_app_manifest.yaml)의 내용을 붙여넣은 뒤 앱 생성 (아래 scope가 한 번에 설정됨)

   | Scope | 용도 |
   |---|---|
   | `channels:history` | public 채널 메시지 읽기 |
   | `groups:history` | private 채널 메시지 읽기 (필요 시) |
   | `channels:read`, `groups:read` | 채널 이름 → ID 변환 |
   | `files:read` | 이미지 파일 다운로드 (**없으면 HTML 로그인 페이지가 받아짐**) |
   | `users:read` | user ID → 이름 변환 |

   모두 읽기 전용 scope입니다. 메시지 작성·수정·삭제나 파일 업로드 권한은 없습니다.

3. **Install App** → **Install to Workspace** → **OAuth & Permissions**에서 `xoxb-...` Bot User OAuth Token 복사
4. 대상 채널에서 `/invite @Image Collector` (Bot Token은 채널 멤버여야 읽을 수 있음)

> 앱 생성 직후 **"Image Collector is ready!"** 창이 뜨면서 토큰이 바로 표시되는 경우, **Your app credentials**의 토큰(`xoxb-...` 또는 `xoxp-...`)을 복사하면 3번은 끝입니다. 같은 창의 *Install Slack CLI → `slack login` → `slack create` → `slack run`* 안내는 Bolt 앱 개발용이므로 이 스크립트에는 필요 없습니다. 함께 표시되는 App token(`xapp-...`)도 쓰지 않습니다.
>
> Bot 초대가 번거로우면 2번에서 [slack_app_manifest_user.yaml](slack_app_manifest_user.yaml)을 대신 붙여넣고, 설치 후 `xoxp-...` User OAuth Token을 쓰면 됩니다. 이 경우 4번 없이 본인이 속한 채널을 바로 읽을 수 있습니다. 대신 토큰이 본인이 볼 수 있는 **모든** 채널을 읽을 수 있으므로 유출에 더 주의하세요.
>
> scope를 나중에 바꾸려면 앱 설정의 **OAuth & Permissions → Scopes**에서 수정하고 앱을 재설치하세요.

## 2. 환경 세팅 (최초 1회)

```bash
# 가상환경 생성 + 활성화
python3 -m venv .venv
source .venv/bin/activate    # Windows: .venv\Scripts\activate

pip install -r requirements.txt
cp .env.example .env    # .env 를 열어 SLACK_TOKEN=xoxb-... 입력
```

패키지는 `.venv/` 안에만 설치됩니다 (`.gitignore`에 포함).

토큰은 스크립트와 같은 폴더의 `.env`에서 읽습니다 (`.gitignore`에 포함되어 커밋되지 않음). 셸에서 `export SLACK_TOKEN=...` 하거나 `--token`으로 넘기면 그 값이 우선합니다.

## 3. 실행

```bash
source .venv/bin/activate    # 새 터미널을 열 때마다. 끝나면 deactivate

# 채널 전체
python slack_image_collector.py --channel C0123456789

# 채널 이름 + 기간 + thread 댓글까지
python slack_image_collector.py --channel general --since 2026-01-01 --until 2026-12-01 --threads

# 다운로드 없이 목록만 확인
python slack_image_collector.py --channel general --dry-run
```

| 옵션 | 설명 |
|---|---|
| `--channel` | 채널 ID(`C...`) 또는 이름 |
| `--since` / `--until` | `YYYY-MM-DD`, `--tz` 기준 (until은 미포함) |
| `--threads` | thread reply에 달린 이미지도 수집 |
| `--tz` | 날짜 표기 timezone (기본 `Asia/Seoul`) |
| `--no-names` | `users.info` 조회 생략 (빠름, 이름 대신 user ID) |
| `--dry-run` | 메타데이터만 기록 |
| `--out` | 출력 폴더 (기본 `slack_export`) |

## 4. 출력 구조

```
slack_export/<channel>/
├── images/
│   └── 20261203_141502_F0ABC123_result_plot.png   # {날짜_시간}_{file_id}_{원본이름}
├── metadata.csv     # Excel에서 바로 열림 (UTF-8 BOM)
└── metadata.jsonl
```

`metadata` 주요 컬럼: `datetime`, `date`, `user_name`, `text`(Slack 원문), `text_resolved`(`<@U..>` 멘션·링크를 읽기 쉬운 형태로 변환), `is_thread_reply`, `permalink`, `file_name`, `local_path`, `status`

- 한 메시지에 이미지가 여러 장이면 이미지마다 한 행씩 기록되고 텍스트는 공통입니다.
- 이미 받은 파일은 `skipped_exists`로 건너뛰므로, 주기적으로 다시 돌리면 새 이미지만 추가됩니다.
- Rate limit(429)은 `Retry-After`에 맞춰 자동 재시도합니다.

## 문제 해결

| 증상 | 원인 / 해결 |
|---|---|
| `not_in_channel` | 채널에 `/invite @앱이름` |
| `missing_scope` | 에러에 표시된 scope 추가 후 앱 재설치 |
| status가 `http_200_html` | `files:read` scope 없음 |
| 무료 플랜에서 오래된 메시지 누락 | Slack 무료 플랜은 최근 90일만 API로 조회 가능 |
