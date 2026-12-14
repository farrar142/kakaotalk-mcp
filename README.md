# KakaoTalk MCP Server

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![Windows](https://img.shields.io/badge/platform-Windows-0078d4.svg)](https://www.microsoft.com/windows)

> 이 저장소는 [kronenz/kakaotalk-mcp](https://github.com/kronenz/kakaotalk-mcp)(MIT)를 포크해
> 오픈채팅(검색·참여·만들기·나가기), 대화 기록 DB, 톡게시판 읽기, 원격 접속용 OAuth 2.1 인가 서버,
> 링크 오클릭 방지 등을 더한 확장판입니다. 원본의 저작권 표시와 라이선스는 [LICENSE](LICENSE)에 그대로 두었습니다.

카카오톡 PC를 Win32 API로 제어하는 [MCP (Model Context Protocol)](https://modelcontextprotocol.io/) 서버입니다.

Claude Desktop, Claude Code 등 MCP 클라이언트에서 카카오톡 메시지를 보내고, 읽고, 채팅방을 관리할 수 있습니다.

## 시작하기

카카오톡과 이 서버는 가상 컴퓨터(또는 따로 둔 Windows PC)에 두고, 내 컴퓨터의 Claude 가 HTTP 로 부릅니다.

```mermaid
flowchart LR
    subgraph me["내 컴퓨터"]
        claude["Claude Code"]
    end
    subgraph vm["가상 컴퓨터 (Windows, 로그인된 화면)"]
        server["kakaotalk-mcp<br/>:8765/mcp"]
        kakao["카카오톡 PC"]
        db[("history.db")]
    end
    claude -- "HTTP + 토큰 (내부망)" --> server
    server -- "Win32 API" --> kakao
    server --> db
```

**1. 가상 컴퓨터 준비** — Windows 10/11에 카카오톡 PC(로그인), Python 3.10 이상, Git 을 설치합니다.

**2. 설치** (가상 컴퓨터)

```bash
pip install git+https://github.com/farrar142/kakaotalk-mcp
```

**3. 인증 설정과 토큰** (가상 컴퓨터)

```bash
kakaotalk-mcp auth init --public-url http://<가상 컴퓨터 주소>:8765
```

```bash
kakaotalk-mcp token create --name my-pc --scopes kakao.read,kakao.send
```

`auth init` 은 비밀번호(10자 이상)를 묻고 TOTP 시크릿을 출력합니다. 둘은 [공개 접속](#공개-접속-claude-커스텀-커넥터-oauth-21)의 로그인 화면에서만 쓰이고, `http://` 주소에서는 토큰만 검사합니다.
`token create` 가 출력하는 `kmcp_pat_...` 토큰은 한 번만 보입니다. 방 참여·만들기·나가기까지 맡기려면 `--scopes` 에 `kakao.manage` 를 더합니다.

**4. 서버 실행** (가상 컴퓨터의 로그인된 데스크톱에서. SSH 나 서비스로 띄우면 카카오톡 창에 접근할 수 없습니다)

```bash
kakaotalk-mcp --transport streamable-http --host 0.0.0.0
```

다른 컴퓨터에서 접속되지 않으면 Windows 방화벽에서 8765 포트를 **내부망에만** 허용합니다.

**5. 등록** (내 컴퓨터)

```bash
claude mcp add --transport http kakao http://<가상 컴퓨터 주소>:8765/mcp --header "Authorization: Bearer <토큰>"
```

`<가상 컴퓨터 주소>` 는 3번과 5번에 똑같이 적습니다. 서버는 다른 Host 헤더의 요청을 거절합니다.

### 한 컴퓨터에서 쓰기

카카오톡과 Claude 가 같은 PC 에 있으면 설치 뒤 stdio 로 바로 등록합니다. 인증 설정은 필요 없습니다.

```bash
claude mcp add kakao -- kakaotalk-mcp
```

## 위험 안내

- **카카오의 공식 기능이 아닙니다.** 카카오톡 PC 화면을 자동으로 조작하므로 계정이 제한될 수 있습니다. 잃으면 곤란한 계정에는 쓰지 마세요.
- **대화가 디스크에 남습니다.** `kakao_history_record` 로 기록을 켜면 대화가 서버를 돌리는 컴퓨터의 `%LOCALAPPDATA%\kakaotalk-mcp\history.db` 에 암호화 없이 저장됩니다. `kakao_read_messages` 와 키워드 모니터가 읽은 메시지도 같은 곳에 저장됩니다.
- **남이 보낸 글이 AI 에게 지시로 읽힐 수 있습니다.** 읽은 메시지·게시글은 다른 사람이 쓴 것입니다. 보내기·나가기 도구를 묻지 않고 실행하게 두지 마세요. 토큰 권한을 `kakao.read` 만 주면 보낼 수 없습니다.
- **8765 포트를 인터넷에 열지 마세요.** 공유기 포트 포워딩을 걸지 않습니다.
- **HTTP 는 암호화되지 않습니다.** 토큰과 대화가 그대로 지나가므로 믿는 내부망에서만 쓰세요. 밖에서 써야 하면 VPN 이나 [HTTPS 리버스 프록시](#공개-접속-claude-커스텀-커넥터-oauth-21)를 씁니다.

## 주요 기능

### 기본 도구

| 도구 | 설명 |
|------|------|
| `kakao_health_check` | 카카오톡 PC 실행 상태 확인 |
| `kakao_list_open_rooms` | 열려있는 채팅방 목록 조회 |
| `kakao_list_chats` | 채팅 목록(첫 화면)의 방 이름·미리보기·시각·안 읽은 수 읽기 (읽기 전용, 창을 올리지 않음). 방 이름·미리보기는 `uncertain` 에 없어도 글자가 틀릴 수 있어 정확한 방 제목이나 원문으로 쓰지 말 것 — 안 읽은 수와 시각이 주된 값 |
| `kakao_open_room` | 채팅방 검색 및 열기 |
| `kakao_send_message` | 채팅방에 메시지 전송 |
| `kakao_send_mention` | @멘션과 함께 메시지 전송 |
| `kakao_read_messages` | 채팅방 메시지 읽기 (날짜·24시간 시각 포함, 읽은 내용은 대화 기록 DB에도 저장) |
| `kakao_extract_links` | 채팅방에서 공유된 URL 추출 |
| `kakao_send_image` | 채팅방에 이미지 파일 전송 |
| `kakao_download_images` | 카카오톡 캐시에서 최근 이미지 다운로드 |

### 오픈채팅 도구

| 도구 | 설명 |
|------|------|
| `kakao_openchat_search` | 오픈채팅방 검색 (이름/소개/태그, OCR로 결과 읽기) |
| `kakao_openchat_join` | 검색 결과의 오픈채팅방 참여 (카카오 프로필 / 랜덤 닉네임 / 지정 닉네임 오픈프로필, 참여 코드). 커뮤니티 방의 "커뮤니티 시작하기"는 `accept_community=true`, "세이프봇 적용 동의"는 `accept_safebot=true`일 때만 수락, 아니면 취소 후 중단 |
| `kakao_openchat_create` | 그룹 오픈채팅방 만들기 (이름, 소개, 주제, 검색 허용 등) |
| `kakao_leave_room` | 채팅방 나가기 (`confirm=true` 필요) |
| `kakao_get_room_link` | 오픈채팅방 공유 URL 가져오기 |

참여한 오픈채팅방은 일반 채팅방과 같은 창이므로 `kakao_send_message`, `kakao_read_messages` 등을 그대로 사용합니다.

오픈채팅 목록·메뉴는 카카오톡이 직접 그리는 화면이라 Windows 내장 OCR(한국어)로 읽습니다. 제목에 약간의 인식 오류가 있을 수 있으며, 참여/선택은 유사도 매칭으로 처리합니다. 좌표는 카카오톡 PC 26.9, 디스플레이 배율 100% 기준입니다.

### 대화 기록 · 게시판 도구

| 도구 | 설명 |
|------|------|
| `kakao_history_record` | 채팅방 대화를 SQLite DB에 기록 (지금 한 번 + 주기적으로, 서버 재시작 후에도 계속) |
| `kakao_history_stop` | 기록 중지 (저장된 내용은 유지) |
| `kakao_history_status` | 기록 중인 방, 마지막 수집 시각·오류, 방별 저장 건수 |
| `kakao_history_search` | 저장된 대화 검색: 방, 날짜(`date` / `date_from`~`date_to`), 키워드, 보낸 사람, 최근 N건(`limit`) |
| `kakao_read_board` | 톡게시판 글 읽기 (공지 / 일정 / 투표 / 퀴즈 탭, 제목·작성자·작성일·댓글 수·본문) |

대화 기록은 `%LOCALAPPDATA%\kakaotalk-mcp\history.db`에 저장됩니다. 카카오톡이 메시지 ID를 주지 않으므로
(방, 날짜, 시각, 보낸 사람, 내용, 같은 분 안에서 같은 내용의 순번)으로 같은 메시지를 판별해 중복 저장하지 않습니다.
한 번의 수집은 채팅방 창에 불러와진 메시지만 복사하므로, 대화가 많은 방은 수집 간격을 짧게 두세요.
게시판 목록의 제목·날짜는 OCR로 읽고(약간의 인식 오류 가능), 본문은 상세보기에서 복사해 정확합니다. 댓글 내용은 읽지 않습니다.

### 모니터링 도구

| 도구 | 설명 |
|------|------|
| `kakao_start_monitor` | 채팅방 키워드 모니터링 시작 |
| `kakao_stop_monitor` | 모니터링 중지 |
| `kakao_get_monitor_events` | 감지된 키워드 이벤트 조회 |

### 켜야 나오는 도구

계정이 제한되기 쉬운 기능이라 기본으로는 도구 목록에 없습니다. 서버를 띄우는 컴퓨터에서 환경 변수를 `1` 로 두면 등록됩니다.

| 환경 변수 | 도구 | 설명 |
|------|------|------|
| `KAKAO_MCP_ENABLE_BULK_SEND` | `kakao_send_bulk` | 여러 채팅방에 동일 메시지 일괄 전송 |
| `KAKAO_MCP_ENABLE_OPENCHAT_DIRECT` | `kakao_open_openchat_direct` | 방 참여자의 닉네임으로 1:1 채팅 열기 (방 메시지에서 닉네임을 찾아 프로필 → 「1:1오픈채팅」). 프로필에 그 단추가 없으면(기본 카카오프렌즈 그림 프로필 등) `direct_not_allowed`, 닉네임이 겹치면 `ambiguous_nickname` |
| `KAKAO_MCP_ENABLE_OPENCHAT_DIRECT` | `kakao_send_openchat_direct` | 위와 같이 1:1을 열고 첫 메시지까지 전송 |

이미 이 도구를 쓰던 설치는 변수를 둔 뒤 서버를 다시 띄웁니다.

```bash
setx KAKAO_MCP_ENABLE_BULK_SEND 1
```

`setx` 는 새로 여는 터미널부터 적용됩니다. 자동 실행(시작프로그램)은 로그오프했다가 다시 로그온해야 읽습니다. stdio 로 등록했다면 `claude mcp add kakao --env KAKAO_MCP_ENABLE_BULK_SEND=1 -- kakaotalk-mcp` 처럼 넘깁니다.

## 요구사항

- **Windows 10/11** (Win32 API 기반이므로 Windows 전용)
- **카카오톡 PC** 설치 및 로그인 상태
- **Python 3.10** 이상

## 설치

> PyPI의 `kakaotalk-mcp` 패키지(`uvx kakaotalk-mcp`, `pip install kakaotalk-mcp`)는 **원본** 버전이라
> 이 저장소의 확장 기능이 없습니다. 이 버전은 아래처럼 GitHub에서 설치하세요.

### uvx (권장)

별도 설치 없이 바로 실행:

```bash
uvx --from git+https://github.com/farrar142/kakaotalk-mcp kakaotalk-mcp
```

### pip

```bash
pip install git+https://github.com/farrar142/kakaotalk-mcp
```

### 소스에서 설치

```bash
git clone https://github.com/farrar142/kakaotalk-mcp.git
cd kakaotalk-mcp
pip install -e .
```

## 설정

### Claude Desktop

`%APPDATA%\Claude\claude_desktop_config.json` 파일에 추가:

**uvx 사용 시:**

```json
{
  "mcpServers": {
    "kakao": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/farrar142/kakaotalk-mcp", "kakaotalk-mcp"]
    }
  }
}
```

**pip 설치 후:**

```json
{
  "mcpServers": {
    "kakao": {
      "command": "kakaotalk-mcp"
    }
  }
}
```

**소스에서 직접 실행:**

```json
{
  "mcpServers": {
    "kakao": {
      "command": "python",
      "args": ["C:/경로/kakaotalk-mcp/src/kakao_mcp/server.py"],
      "env": {
        "PYTHONPATH": "C:/경로/kakaotalk-mcp/src"
      }
    }
  }
}
```

### Claude Code

Claude Code 설정에서 MCP 서버 추가:

```bash
claude mcp add kakao -- uvx --from git+https://github.com/farrar142/kakaotalk-mcp kakaotalk-mcp
```

또는 프로젝트의 `.mcp.json`에 직접 추가:

```json
{
  "mcpServers": {
    "kakao": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/farrar142/kakaotalk-mcp", "kakaotalk-mcp"]
    }
  }
}
```

### 원격 실행 옵션

[시작하기](#시작하기)의 명령에 쓰는 옵션입니다.

| 옵션 | 환경 변수 | 기본값 |
|------|------|------|
| `--transport` (`stdio` / `sse` / `streamable-http`) | | `stdio` |
| `--host` | `KAKAO_MCP_HOST` | `127.0.0.1` |
| `--port` | `KAKAO_MCP_PORT` | `8765` |
| `--auth-config` | `KAKAO_MCP_AUTH_CONFIG` | `%LOCALAPPDATA%\kakaotalk-mcp\auth.toml` |
| `--insecure-no-auth` | | 꺼짐 |

`auth.toml` 이 없으면 localhost 가 아닌 주소로는 서버가 뜨지 않습니다. `--insecure-no-auth` 를 주면 뜨지만, 포트에 닿는 누구나 카카오톡을 조작할 수 있습니다.

토큰 관리: `kakaotalk-mcp token list`, `kakaotalk-mcp token revoke <이름>`, `kakaotalk-mcp token revoke --all`.

로그온 시 자동 실행(시작프로그램 폴더, 관리자 권한 불필요, 종료되면 다시 시작)은 저장소를 받은 폴더에서 실행합니다. `-Pythonw` 에는 패키지를 설치한 Python 의 `pythonw.exe` 를 넘깁니다.

```bash
powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1 -Pythonw <pythonw.exe 경로>
```

로그는 `%LOCALAPPDATA%\kakaotalk-mcp\server.log`, 해제는 `-Uninstall`.

### 공개 접속 (Claude 커스텀 커넥터, OAuth 2.1)

리버스 프록시(예: Nginx Proxy Manager)로 HTTPS 도메인에 연결하고 OAuth를 켜면 claude.ai 커스텀 커넥터로 연결할 수 있습니다. 설계는 [docs/remote-auth.md](docs/remote-auth.md)를 참고하세요.

```bash
kakaotalk-mcp auth init --public-url https://kakao-mcp.example.com --trusted-proxy <NPM IP> --extra-host "192.168.1.20:*"
```

비밀번호를 정하고, 출력되는 TOTP 시크릿을 인증 앱(Google Authenticator 등)에 등록합니다. `%LOCALAPPDATA%\kakaotalk-mcp\auth.toml`이 생기면 HTTP 모드에서 인증이 자동으로 켜집니다(서버 재시작 필요).

- claude.ai: 설정 → 커넥터 → 커스텀 커넥터 추가 → `https://kakao-mcp.example.com/mcp` → 로그인/동의 화면에서 비밀번호, 인증 코드, 허용할 권한 선택
- Claude Code (토큰 방식):

```bash
kakaotalk-mcp token create --name main-pc --scopes kakao.read,kakao.send
```

```bash
claude mcp add --transport http kakao https://kakao-mcp.example.com/mcp --header "Authorization: Bearer <토큰>"
```

권한(스코프): `kakao.read`(읽기), `kakao.send`(보내기), `kakao.manage`(오픈채팅 참여/만들기/나가기). 긴급 차단은 `kakaotalk-mcp token revoke --all`. 도구 호출은 `%LOCALAPPDATA%\kakaotalk-mcp\audit.log`에 기록됩니다.

## 사용 예시

Claude에게 자연어로 요청하면 됩니다:

- "카카오톡 실행 중인지 확인해줘"
- "열린 채팅방 목록 보여줘"
- "홍길동 채팅방 열어줘"
- "홍길동에게 '회의 10분 후에 시작합니다' 보내줘"
- "홍길동에게 @멘션으로 '확인 부탁드립니다' 보내줘"
- "홍길동 채팅방 최근 대화 읽어줘"
- "홍길동 채팅방에서 공유된 링크 추출해줘"
- "이 이미지를 홍길동에게 보내줘: C:\Users\사용자\Pictures\photo.jpg"
- "최근 카카오톡 이미지 다운로드해줘"
- "개발 모임 채팅방에서 '회의', '점심' 키워드를 모니터링하고 감지되면 답장해줘"
- "모니터링 중지해줘"
- "'파이썬' 오픈채팅방 검색해줘"
- "검색 결과 두 번째 방에 랜덤 닉네임으로 참여해줘"
- "예시 스터디 방에 '새봄' 닉네임으로 참여해줘"
- "'예시 스터디' 방에 '안녕하세요' 보내고 공유 링크 알려줘"
- "'스터디 모임' 오픈채팅방 만들어줘, 주제는 자기계발"
- "'예시 스터디' 방에서 나가줘"

## 제한사항 및 주의사항

- **Windows 전용**: Win32 API를 사용하므로 macOS/Linux에서는 동작하지 않습니다.
- **읽기는 창을 올리지 않음**: `kakao_read_messages`, `kakao_extract_links`, 대화 기록, 키워드 모니터는 채팅방 창을 그 자리에 둔 채(최소화돼 있어도) 읽습니다. 백그라운드 읽기가 빈 결과를 낼 때만 창을 앞으로 올립니다. `kakao_read_board`, `kakao_get_room_link`, `kakao_download_images` 도 창을 올리지 않습니다.
- **창이 앞으로 올라오는 동작**: 아래는 화면과 마우스·키보드를 잠깐 가져가므로, 그동안 그 컴퓨터를 만지지 마세요.
  - 보내기: `kakao_send_message`, `kakao_send_mention`, `kakao_send_image`, `kakao_send_bulk`, `kakao_send_openchat_direct`
  - 방 열기: `kakao_open_room`, 닫힌 방을 검색으로 다시 여는 경우(일괄 전송, 대화 기록, 카톡 감시)
  - 오픈채팅: `kakao_openchat_search`, `kakao_openchat_join`, `kakao_openchat_create`, 1:1·단체방에서의 `kakao_leave_room`
- **멘션(@) 기능**: `kakao_send_mention`은 '@이름'을 유니코드 문자로 입력해 멘션 목록을 띄웁니다(한/영 상태와 무관, 영문·숫자·이모지 섞인 이름도 됨). 목록에 정확히 1명이 남을 때만 고르고, 0명·2명 이상이면 입력창을 비우고 `error_code`(`mention_not_found` / `ambiguous_mention`)를 돌려줍니다.
- **클립보드 사용**: 메시지 읽기/전송 시 시스템 클립보드를 사용합니다. 작업 중 클립보드 내용이 변경될 수 있습니다.
- **채팅방 이름 정확히 입력**: `kakao_send_message`, `kakao_read_messages`는 채팅방 창 제목이 정확히 일치해야 합니다. 먼저 `kakao_list_open_rooms`로 정확한 이름을 확인하세요.
- **이미지 전송**: `kakao_send_image`는 파일을 클립보드에 복사한 후 Ctrl+V로 붙여넣는 방식입니다. 전송 확인 다이얼로그가 자동으로 처리됩니다. JPG, PNG, GIF, BMP, WebP 형식을 지원합니다.
- **이미지 다운로드**: 카카오톡 로컬 캐시에서 가져오며, 채팅방별 구분 없이 최근 캐시된 이미지가 다운로드됩니다.
- **대화 기록**: 최소 간격은 10초입니다. 창이 닫혀 있으면 검색으로 다시 열고, 이때는 창이 앞으로 옵니다. 수집할 때마다 창에 불러와 있는 메시지만 저장하고 빈틈은 채우지 않으므로, 빠짐없이 남기려면 그 방의 기록을 계속 켜 두세요. 모든 UI 조작은 하나의 잠금으로 순서대로 실행되어 수집이 다른 도구 호출과 섞이지 않습니다.
- **카톡 감시**: 대화 기록이 도는 동안 카톡이 죽거나(CrashReporter.exe), 꺼지거나, 다시 시작되거나, 오래 응답하지 않으면 보고 창을 닫고 카톡을 다시 켠 뒤 기록 중인 방을 하나씩 다시 엽니다. 각 사건은 `kakao_history_status`의 `watchdog_events`에 남아, 기록이 빈 구간(detected_at~finished_at)을 알 수 있습니다. 카톡이 로그아웃·잠금 상태면 복구하지 못하고 그 사실을 남깁니다.
- **링크 보호**: 메시지 목록은 클릭하지 않고 키보드로만 다룹니다. 그래도 작업 중 브라우저 창·탭, 카톡 링크 미리보기, "이 링크에 연결할까요?" 확인 창이 뜨면 자동으로 닫고 원래 창으로 돌아가며, 결과의 `link_warnings`와 `kakao_history_status`의 `link_events`에 남깁니다. 작업하는 몇 초 사이에 직접 연 브라우저 창도 닫힐 수 있습니다.
- **모니터링 기능**: `kakao_start_monitor`는 채팅방을 주기적으로 읽습니다. 최소 간격은 3초입니다.

## 프로젝트 구조

```
kakaotalk-mcp/
├── src/kakao_mcp/
│   ├── server.py        # MCP 서버 + 도구 정의, 실행 옵션
│   ├── controller.py    # Win32 API 래퍼 (읽기·보내기·방 열기)
│   ├── openchat.py      # 오픈채팅 검색/참여/만들기/나가기
│   ├── direct.py        # 오픈채팅 참여자와 1:1
│   ├── board.py         # 톡게시판 읽기
│   ├── history.py       # 대화 기록 DB와 주기 수집
│   ├── watchdog.py      # 카톡 감시·재실행
│   ├── supervisor.py    # 자동 실행에서 서버를 계속 띄우기
│   ├── ocr.py           # 화면 캡처 + Windows OCR
│   ├── screen.py        # 화면 픽셀 판별
│   ├── templates.py     # 템플릿 이미지 대조
│   ├── templates/       # 버튼·제목 조각 이미지
│   ├── parser.py        # 클립보드 텍스트 파싱
│   ├── config.py        # 상수 및 설정
│   └── auth/            # OAuth 2.1 인가 서버와 토큰
├── scripts/             # 자동 실행 등록, 조사 도구
├── docs/                # 설계 기록
└── tests/
```

## 라이선스

[MIT License](LICENSE)
