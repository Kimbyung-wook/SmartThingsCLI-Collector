# 구조

- 범위: 지금 코드의 동작
- 왜 이렇게 정했는지와 앞으로의 단계: [PLAN](../PLAN.md)
- 코드를 직접 읽어 작성. RPi에서 시험하지 못한 내용은 "RPi 미확인"으로 표시

## 전체 흐름

```mermaid
flowchart LR
    st["SmartThings 서버"]
    cli["SmartThings CLI 실행 파일<br/>backend = cli (현재 기준)"]
    cliclient["cli_client.py"]
    oauthclient["client.py<br/>backend = oauth"]
    collector["collector.py<br/>stcollector.service"]
    db[("SQLite")]
    rollup["rollup.py (매시 2분)<br/>stcollector-rollup.timer"]
    web["web/server.py, api.py<br/>stcollector-web.service"]
    browser["집 안 브라우저"]

    cli -->|"HTTPS, RPi에서 나가는 연결만"| st
    oauthclient -->|"HTTPS, RPi에서 나가는 연결만"| st
    cliclient -->|"읽기 명령 + --json"| cli
    collector --> cliclient
    collector -.->|"oauth일 때"| oauthclient
    collector -->|"측정값 저장"| db
    rollup <-->|"원본 읽기, 집계 쓰기"| db
    db -->|"읽기 전용"| web
    web --> browser
```

- 수집, 집계, 웹은 서로 직접 호출하지 않고 DB로만 연결
- 하나가 멈춰도 나머지는 계속 동작
- 그림에 없는 `stcollector-sysmon`: RPi 상태만 기록, 수집 DB와 분리된 `sysmon.db` 사용
  - CPU 사용률: `/proc/stat` 첫 줄(cpu 합계)의 직전 표본과의 차이. 쉰 시간은 idle + iowait. `minutes.cpu_avg`(1분 평균)와 현재값 파일의 `cpu_pct`(순간), `cpu_pct_1m`(최근 60초 평균)에 기록
  - 코어별 CPU 사용률: `/proc/stat`의 `cpuN` 줄마다 같은 방식으로 계산. `minutes.cpu_cores`에 코어 번호를 키로 한 JSON 텍스트(`{"0":12.3,"1":4.5}`)로 1분 평균을 저장. 코어 수가 기기마다 다르고, 오프라인 코어는 줄이 없어 번호가 비므로 위치 배열 대신 번호 키를 씀. 없던 코어가 켜지면 직전 값이 없어 한 표본 뒤부터 나옴
  - `cpu_avg`, `cpu_cores` 열이 없는 이전 DB는 모니터가 시작할 때 `ALTER TABLE`로 열을 더함. 웹은 읽기 전용이라 열이 없으면 `NULL`로 읽음
  - `/api/system`: `series.cpu`(구간별 전체 평균), `series.cpu_cores`(`{"0": [구간별 평균 또는 null, ...]}`, 코어 번호 순), `current.cpu_pct`, `cpu_pct_1m`, `cpu_cores`. 대시보드 상태 탭은 코어별 사용률을 한 차트에 겹쳐 그림. `/hub/status`와 드라이버는 전체 사용률만 씀
- 그림에 없는 `stcollector-netmon`: 집 공유기의 인터넷 송수신량만 기록, 분리된 `netmon.db` 사용 (아래 [인터넷 사용량](#인터넷-사용량-netmonpy))

## 수집

- 클라이언트 선택: `__main__.py`의 `_build()`가 설정의 `backend`로 결정
- 설정 파일에서 이 줄을 지울 때: 코드 기본값 `"oauth"`로 동작

### 위치 선택 (`Collector.resolve_location()`, 0.2.0.r3)

| 상황 | 동작 |
|---|---|
| 설정에 `location_id` 있음 | 그 위치 사용, `meta.location_id`에 기록 |
| 설정이 비어 있고 `meta.location_id`(지난번 위치)가 계정에 있음 | 지난번 위치를 이어서 사용. 계정 위치가 2개 이상이면 경고 로그만 남기고 수집은 계속 |
| 설정이 비어 있고 지난번 위치가 계정에서 사라짐 | 다른 위치로 바꾸지 않고 `ConfigError`로 멈춤. 다른 집 데이터가 섞이지 않게 하기 위함 |
| 설정이 비어 있고 지난번 위치도 없음 (처음 실행) | 계정 위치가 1개면 자동 선택해 기록, 아니면 `ConfigError` |

- `ConfigError`가 나면 수집 서비스는 종료 코드 2로 끝나고 systemd가 30초마다 재시작

### CLI 클라이언트 (`cli_client.py`)

- 실행 범위: `ALLOWED_COMMANDS`에 있는 읽기 명령만 실행
  - `locations`, `locations:rooms`, `locations:history`, `devices`, `devices:status`, `devices:history`
  - 제어 명령 추가 금지
- 실행 방식: 셸 없이 인자 배열로 실행, 위치 인자와 옵션 값은 정규식으로 검사
- 환경 변수: `HOME`(`cli_home`), `PATH`, `LANG`, `NO_COLOR`만 전달
- `PATH`: 로그인용 `login-bin`이 없어 수집 중에는 `xdg-open` 대체 스크립트 미사용
- 로그인 정보 파일이 없을 때: CLI를 실행하지 않고 `ReauthRequired` 발생. 실행하면 브라우저 로그인을 기다리다 시간 초과되기 때문
- 로그인 만료 감지: 출력에서 만료로 보이는 문구를 찾아 `ReauthRequired`로 변환. 실제 만료 때의 출력은 RPi 미확인
- 오류 문구: `sanitize()`로 토큰처럼 보이는 값을 가린 뒤 로그에 기록
- 재시도: HTTP 429나 5xx로 보이는 실패는 30초 뒤 1회
- 이력 페이징
  - `--after`를 앞으로 옮겨 과거에서 최신 방향으로 읽음. 페이지 크기 상한 100건
  - `--after` 없는 기기별 조회: `--before`를 옮겨 최신에서 과거 방향으로 읽음
  - 실제 CLI 출력과 대조해 반영

### OAuth 클라이언트 (`client.py`, `auth.py`, `transport.py`)

- 위치: 선택지로 남겨 둔 HTTP 방식
- `transport.py`: HTTPS만 허용, 리다이렉트 차단
- `client.py`: 다른 호스트로 토큰 전송 차단
- 토큰 저장: `token.json`(600)

### 수집 루프 (`collector.py`)

| 단계 | 동작 |
|---|---|
| 기기 목록 | 시작할 때와 `device_refresh_s`(기본 하루)마다 `devices` 테이블 갱신. 수집 대상 capability가 없는 기기 제외 |
| 방식 결정 | `mode = "auto"`면 이력 조회 시험. HTTP 400, 403, 404면 `status`, 성공하면 `history`로 정하고 `meta.mode`에 기록 |
| 이력 방식 (CLI) | `history_interval_s`(기본 300초)마다 `locations:history` 위치 단위 조회 |
| 이력 방식 (OAuth) | 기기마다 이력 조회 |
| 상태 방식 (CLI) | `devices --status` 1회로 전 기기 조회, `history_interval_s`보다 자주 읽지 않음 |
| 상태 방식 (OAuth) | 기기별로 `status_interval_s` 주기에 맞춰 조회 |
| 배터리 (이력 방식) | 위치 이력에 battery 이벤트가 남지 않아(RPi 실측 2026-12-02: 값이 바뀌어도 0건) 이력 주기 끝에 상태로 따로 읽음. 주기는 `status_interval_s.battery`(기본 21600초, 6시간), 수집 서비스 시작 직후 1회. CLI는 `devices --status` 1회로 전 기기, OAuth는 battery 기기만 기기별 조회. battery 값만 `source='status'`로 저장하고 시각은 상태의 `timestamp`라 값이 그대로면 기본 키로 버림. 끝나면 `meta.status_sweep_ms` 기록. 실패하면 경고 로그만 남기고 1시간 뒤 재시도(이력 수집은 성공으로 둠) |
| 저장 | `INSERT OR IGNORE`로 삽입, `readings` 기본 키가 같으면 버림. 그 전에 공기질 기기의 중복·설정값을 버림 (아래 [공기질 항목](#공기질-항목-airpy)) |

#### 수집 한 주기

```mermaid
flowchart TD
    due{"기기 목록 갱신 시점인가"}
    refresh["devices 갱신"]
    detect["mode가 auto면 방식 결정"]
    mode{"수집 방식"}
    history["이력 조회"]
    status["상태 조회"]
    save["readings에 INSERT OR IGNORE"]
    ok["last_ok_ms, auth_state = ok 기록"]
    wait["다음 주기까지 대기"]
    fail{"실패 종류"}
    reauth["auth_state = reauth_required<br/>5분 뒤 재시도, 서비스는 active"]
    config["종료 코드 2로 종료<br/>systemd가 30초마다 재시작"]
    other["last_error 기록<br/>30초부터 최대 수집 주기(300초) 대기 후 재시도"]

    due -->|"예"| refresh --> detect --> mode
    due -->|"아니오"| mode
    mode -->|"history"| history --> save
    mode -->|"status"| status --> save
    save --> ok --> wait --> due
    refresh -.->|"실패"| fail
    history -.->|"실패"| fail
    status -.->|"실패"| fail
    fail -->|"ReauthRequired"| reauth --> due
    fail -->|"ConfigError"| config
    fail -->|"그 밖의 오류"| other --> due
```

#### CLI 이력의 진행 위치와 빈틈 메우기

- 시작점: `meta`의 `history_cursor:<위치>` 하나. 처음이면 `backfill_days`(기본 7일) 전부터 조회
- 겹침 조회: 매번 10분을 겹쳐 늦게 도착한 이벤트 수신, 중복은 DB가 제거
- 커서 이동: 페이지마다 저장. 실패, 종료, 페이지 한도 뒤에는 그 지점부터 다음 주기에 이어서 조회
- 페이지 한도: 첫 조회는 `history_backfill_max_pages`(기본 100페이지), 이후 주기는 `history_max_pages`(기본 20페이지)
- 새로 추가된 기기: `devices:history`로 따로 채움

#### 오류 처리

| 오류 | 동작 |
|---|---|
| `ReauthRequired` | `meta.auth_state = reauth_required` 기록, 5분 뒤 재시도. **프로세스가 끝나지 않아 서비스는 active로 표시** |
| `ConfigError` | 프로세스가 종료 코드 2로 종료, systemd가 30초마다 재시작 |
| 이력 조회 실패 (HTTP 500 등) | 아래 오류와 같이 재시도. `meta.history_fail_since_ms`, `history_failures` 기록. 2회 연속 실패부터 수집 주기마다 `devices --status`로 현재값만 임시 저장(`status_fallback_ms`). 위치 커서는 그대로라 회복 뒤 밀린 이력을 다시 받음. 10분 넘게 이어지면 대시보드 경고 |
| 그 밖의 오류 | `meta.last_error`에 기록, 30초부터 최대 수집 주기(`history_interval_s`, 기본 300초)까지 대기를 늘려 재시도. 서버·CLI 오류는 스택 없이 한 줄로 로그 |

- 성공할 때마다 기록: `meta.last_ok_ms`, `auth_state = ok`

#### 대시보드 요청 (`control.py`)

대시보드 상태 탭의 "기기 목록 새로고침", "측정값 지금 가져오기" 버튼은 수집기에 요청만 남긴다. CLI는 계속 수집 서비스만 실행한다.

```mermaid
sequenceDiagram
    participant B as 브라우저
    participant W as 웹 (stcollector-web)
    participant F as control/ 폴더
    participant C as 수집기 (stcollector)
    B->>W: POST /api/collect-now/request {"kind"}
    W->>W: 로그인·Origin·JSON 검사, 진행 중·최소 간격 확인
    W->>F: request.json (임시 파일 → os.replace)
    C->>F: 대기 중 5초마다 request.json 있는지 확인
    C->>F: request.json 지우고 result.json에 "진행 중"
    C->>C: 기기 목록 새로고침(+방식 결정) → 이력 조회 1회
    C->>F: result.json에 성공·실패, 새 기기, 저장 건수
    B->>W: GET /api/collect-now (진행 중이면 3초마다)
    W->>F: result.json 읽기
```

| 항목 | 값 |
|---|---|
| 종류 | `devices`: `refresh_devices()`, `mode = "auto"`면 `detect_mode()`, 이어서 이력 조회 1회. 새 기기는 평소처럼 기기별 백필(`needs_backfill`)을 탐 |
| | `readings`: 다음 주기(최대 `history_interval_s`)를 기다리지 않고 이력 조회 1회 (상태 방식이면 전 기기 현재값 조회) |
| 최소 간격 | `devices` 10분, `readings` 1분. 종류마다 마지막 시작 시각 기준. 웹이 거절(429)하고, 수집기도 다시 확인해 너무 잦은 요청은 버림 |
| 중복 | 기다리거나 진행 중인 요청이 있으면 종류와 관계없이 새 요청 거절(409) |
| 확인 간격 | 수집기가 쉬는 동안 5초(`POLL_S`)마다 파일 존재만 확인 |
| 오래된 요청 | 10분(`STALE_S`) 넘게 처리되지 않은 요청과 "진행 중"은 버려진 것으로 봄 (수집기 정지 등). 수집기는 그런 요청을 실행하지 않음 |
| 결과 | 종류마다 마지막 1건: 요청·시작·완료 시각, 성공·실패, 수집 대상 기기 수, 새로 찾은 기기 이름(20개까지), 저장한 측정값 수, 실패 사유(200자) |
| 처리 시간 표시 | 지난 성공 실행 시간 + 5초. 기록이 없으면 `devices` 약 35초, `readings` 약 12초 |

- 기기를 제어하지 않음: 요청 종류는 두 가지뿐이고, 실행하는 명령은 평소 수집과 같은 읽기 명령(`ALLOWED_COMMANDS`)
- 요청은 평소 주기와 같은 루프 안에서 처리하므로, CLI가 동시에 두 번 실행되지 않음

### 공기질 항목 (`air.py`)

- 항목 정의는 `stcollector/air.py`에만 둠. 기준 기기는 PV28-CW (Edge 드라이버, component `main`)
- 다른 공기질 기기도 받도록 SmartThings 표준 capability를 범용으로 둠. 사용자 정의 capability는 `AIR_CAPABILITIES`와 `AIR_METRICS`에 줄을 더함
- 코드 기본 수집 대상(`DEFAULT_ATTRIBUTES`)에 측정값과 등급을 포함. 상태 방식 조회 주기 기본 300초

| capability | 속성 | 항목 | 비고 |
|---|---|---|---|
| `carbonDioxideMeasurement` | `carbonDioxide` | CO2 | |
| `fineDustSensor` | `fineDustLevel` | PM2.5 | |
| `dustSensor` | `dustLevel`, `fineDustLevel` | PM10, PM2.5 | PM10은 추정값 |
| `veryFineDustSensor` | `veryFineDustLevel` | PM1.0 | |
| `formaldehydeMeasurement` | `formaldehydeLevel` | HCHO | 추정값 |
| `tvocMeasurement` | `tvocLevel` | TVOC | 추정값 |
| `carbonMonoxideMeasurement` | `carbonMonoxideLevel` | CO | PV28-CW에는 없음 |
| `airQualitySensor` | `airQuality` | 공기질 지수 | PV28-CW 드라이버는 보내지 않음 |
| `*HealthConcern` 8종 | capability와 같은 이름 | 기기가 주는 등급(좋음~위험) | 집계하지 않고 최신값만 표시. PV28-CW는 보내지 않음 |

- 추정값 근거: PV28-CW 센서 구성(반도체식 가스 센서, PM10은 PM2.5에서 환산)
- 수집 때 버리는 값 (`keep_reading`, 수집 건수 줄이기)
  - PM2.5 중복: `fineDustSensor`가 있는 기기의 `dustSensor.fineDustLevel`. PV28-CW는 같은 값을 둘 다 보냄
  - 공기질 기기의 `main`이 아닌 component의 `switch`: 기기 설정(PV28-CW의 경보음)이라 플러그 탭에 섞이지 않게 버림. `main`의 `switch`(예: 공기청정기 전원)는 받음
  - 공기질 기기 판정: 공기질 측정값 capability가 하나라도 있는 기기 (`is_air_device`)
- 단위: 이벤트의 `unit`을 그대로 저장. 화면에서만 다듬음(`display_unit`: `μg/m^3`, `ug/m3` → `μg/m³`, `mg/m^3` → `mg/m³`). 값은 그대로
- 표시 자릿수: TVOC·HCHO가 ppm·mg/m³면 소수 셋째 자리, CO는 첫째 자리, 그 밖은 정수


## 인터넷 사용량 (`netmon.py`)

- 출처: 집 공유기(192.168.0.1)의 UPnP IGD `WANCommonInterfaceConfig:1` 서비스. 로그인 없이 읽히는 누적 바이트
- 범위: 공유기 WAN 쪽 합계만. 기기별 사용량과 집 안끼리의 통신은 알 수 없음
- 쓰는 액션: `ALLOWED_ACTIONS` 허용 목록의 읽기 3개만
  - `GetTotalBytesReceived`, `GetTotalBytesSent`, `GetCommonLinkProperties`
  - 목록 밖 액션(포트 매핑 추가·삭제 등)은 `soap_request()`가 `PermissionError`를 내 HTTP 요청 자체를 만들지 않음. 시험(`tests/test_netmon.py`)이 목록과 차단을 확인
  - 공유기 관리자 로그인, SNMP는 쓰지 않음
- 주소 찾기
  - SSDP M-SEARCH(`ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1`)를 239.255.255.250:1900으로 보냄. 응답 주소와 `LOCATION` 호스트가 둘 다 `[netmon] router`일 때만 받아들임 (UPnP 포트가 공유기 재시작 때 바뀔 수 있어서)
  - SSDP가 응답이 없으면 설정 `location`(장치 설명 URL)을 씀. SSDP 재시도는 10분에 한 번
  - 장치 설명 XML에서 서비스의 `controlURL`을 찾고 그 주소로 SOAP POST
- HTTP 제한: 공유기 주소만, 프록시 무시, 리디렉션 따르지 않음, 응답 64KB 상한, `DOCTYPE`·`ENTITY`가 든 XML 거부
- 읽기 주기: `interval_s`(기본 60초). 링크 속도와 상태는 10분마다
- 증가량 계산 (`counter_delta()`)
  - 카운터는 32비트(4GB에서 0으로 돌아감)로 보고, 새 값이 작으면 2^32를 더함
  - 그 결과가 링크 속도(없으면 `max_mbps`)의 1.1배로도 불가능한 양이면 공유기 재시작으로 보고 그 구간을 버림
  - 직전 읽기와 `3 × interval_s`보다 벌어지면 그 구간을 버림 (긴 공백에서는 돌아감 횟수를 알 수 없음)
  - 버린 구간과 읽기 실패는 결측. 다음 읽기부터 다시 이어 셈
- 저장: `netmon.db`
  - `minutes`: 구간 끝 시각(`ts_ms`), 구간 길이, 받은·보낸 바이트. `flush_s`(기본 600초)마다 모아 씀 (microSD 쓰기 절약). `minute_retention_days`(기본 14일)가 지나면 지움
  - `hours`: 끝난 시(KST 정시 경계, 구간 끝 시각 기준)의 바이트 합, 덮은 시간(`covered_ms`), 1분 최대 속도(bps), 표본 수. 저장할 때마다 끝난 시를 만들고 `meta.hours_done`에 기록. 지우지 않음
- 현재값 파일 `/run/stcollector-netmon/current.json`: 마지막 1분 속도, 링크 속도·상태, 오류와 시작 시각, 아직 저장하지 않은 1분 기록(`pending`)
- 다른 서비스와의 관계: 수집 DB, `sysmon.db`를 쓰지 않음. 공유기 오류는 이 서비스 안의 결측으로 끝남
- `/api/network?period=24h|month|year&end=`
  - 단위: 시간별(24시간), 일별(1개월), 주별(1년). 경계는 KST, 계산은 정수 ms
  - `hours`(끝난 시) + `minutes`와 `pending`(아직 시로 묶지 않은 구간)을 합쳐 만듦. 집계 타이머(`rollup`)와 무관
  - `volume`: 구간별 받기·보내기 GB. `speed`: 구간 평균 Mbps(선)와 1분 최대 Mbps(띠 위쪽)
  - `current`: 지금 속도, 오늘(KST) 받은·보낸 양, 링크, 오류. 현재값 파일이 `3 × interval_s` 넘게 갱신되지 않으면 `stale`
  - 끌어서 과거 보기: 다른 추세 API와 같은 조각 크기(3일, 90일, 3년)와 `has_older`

## 집계 (`rollup.py`)

- 규칙의 이유: [PLAN §7](../PLAN.md#7-저장--집계)

### 처리 순서

```mermaid
flowchart LR
    readings["readings 삽입"]
    dirty["rollup_dirty<br/>바뀐 시간대"]
    claimed["rollup_claimed<br/>처리 중인 끝난 시간"]
    hour["시간 단위 테이블<br/>rollup_hour, lux_hist_hour,<br/>occupancy_hour, lux_occ_hour"]
    derived["rollup_day, rollup_week<br/>KST 경계"]
    retention["보관 기간 지난 readings 삭제<br/>하루 한 번"]

    readings -->|"트리거"| dirty
    dirty -->|"끝난 시간만 이동"| claimed
    claimed -->|"영향 범위만 재계산"| hour
    hour -->|"파생"| derived
    derived --> retention
```

1. `readings` 삽입 트리거가 바뀐 시간대를 `rollup_dirty`에 표시
2. 끝난 시간의 표시를 `rollup_claimed`로 옮겨 처리. 처리 중 도착한 값은 `rollup_dirty`에 새로 누적
3. 항목별 영향 시간 범위 계산. 이전 값이 다음 시간까지 유지될 수 있어 `max_hold_s`만큼 뒤쪽 범위까지 확장
4. `rollup_hour`, `lux_hist_hour`, `occupancy_hour`, `lux_occ_hour`를 그 범위만 지우고 다시 기록
5. `rollup_day`, `rollup_week`를 시간 집계에서 파생. 경계는 KST, 주는 월요일 시작. 값이 그대로면 기록하지 않아 microSD 쓰기 절감
6. 하루 한 번 보관 기간이 지난 `readings` 삭제(`retention_days`, 기본 365일). 항목별 최신 보고 1건 유지, 집계 테이블은 삭제 안 함

### 전체 재계산

- 조건: 처음 실행이거나 `--full`
- 범위: 남아 있는 원본 전체
- 같은 구간을 다시 계산해도 결과 동일

### 집계 대상

- `ROLLUP_ATTRIBUTES`: 온도, 습도, 조도, 전력, 전력량, 스위치와 공기질 측정값 8개(`AIR_METRICS`). 공기질 등급(`*HealthConcern`)은 집계하지 않음
- 같은 (기기, 속성)이 여러 component·capability로 오면 계열 하나만 고름 (`_primary_series`)
  - 순서: `main` component, `air.capability_rank`(`fineDustSensor` 0, `dustSensor` 1, 그 밖 9), capability 이름
  - PM2.5는 `fineDustSensor`를 먼저 고름. 수집 단계 이전에 저장된 `dustSensor` 기록이 있어도 섞이지 않음
  - 웹 `api.py`도 같은 순서로 고름
- 공기질 `max_hold_s`: 측정값 모두 7200초(2시간)
  - 근거: PV28-CW 드라이버는 30초마다 읽어 바뀐 값만 보냄. CO2는 거의 매번 바뀌므로 2시간 넘게 이벤트가 없으면 끊긴 것으로 봄
  - 깨끗한 공기에서 PM·HCHO·TVOC가 2시간 넘게 그대로라 빈 구간이 생기면 그 항목만 21600초(6시간)로 늘림

### 방 이력과 재실↔조도 짝 (`RoomHistory`, `lux_pairs`)

- 집계 표(`rollup_*`, `lux_hist_hour`, `occupancy_hour`)는 기기 기준 그대로. 방 이력([기기 방 이력](#기기-방-이력-device_rooms))은 웹이 읽을 때 기간으로 자름. 방을 옮기거나 이력을 고쳐도 재집계 불필요
- `RoomHistory`: `device_rooms`를 기기별 기간 `(시작, 끝, 장소, 방 있음)`으로 읽음. 웹과 집계가 같이 씀
  - 경계 규칙: 시간 칸은 칸 시작 시각의 방에 속함. 이동 시각을 다음 정시로 올려 기간을 나눔 (14:30 이동 → 14시 칸은 이전 방, 15시 칸부터 새 방). 한 시간 안의 여러 이동은 마지막 것만
  - 장소 이름: `room_id`의 지금 이름(`devices`, 없으면 이력의 마지막 이름). 방 이름을 바꿔도 한 방으로 이어짐. 방이 없는 기기는 기기 이름
  - 표가 없거나 그 기기 행이 없으면 `devices`의 현재 방을 처음부터의 방으로 봄. 수집기·웹 배포 순서와 무관
- 재실 중 조도(`lux_occ_hour`) 짝: 재실 센서마다 같은 기기의 조도를 먼저(전 기간), 없으면 그 시점에 같은 방에 있던 조도 센서(기기 ID 순 첫째)와 기간별로 짝지음. 경계는 위와 같은 정시
  - 다시 계산하는 범위: 재실 센서나 짝 조도 센서가 바뀐 시간. 그 범위의 그 재실 센서 행을 짝과 무관하게 지우고 기간별로 다시 씀
  - 지난 이동을 나중에 넣거나 고치면 그 전 시간의 짝 행은 그대로 남음. 바로잡으려면 `stcollector rollup --full` (원본이 남은 기간만)

## 웹 (`web/`)

- `server.py`
  - `ThreadingHTTPServer` 기반
  - 정적 파일은 시작할 때 메모리에 적재, 요청 경로는 그 표에서만 조회
  - 시작 때 스키마 적용 후 요청마다 읽기 전용(`mode=ro`) DB 연결 사용
  - 쓰는 곳은 식물 설정 `plants/plants.db`와 수집기 요청 파일 `control/request.json`뿐. 수집 DB에는 쓰지 않음
- `api.py`
  - JSON API
  - 차트는 집계 테이블에서만 조회
  - `readings`는 최신값과 아직 집계되지 않은 오늘 구간의 최대·최소에만 사용
  - 측정 항목 목록 두 가지 (`Context`)
    - `index`: `rollup_series` 기준. 차트처럼 집계 테이블을 읽는 화면(추세, 조도 분포, 재실, 플러그, 공기질 차트, 식물)
    - `live_index`: `index` + 첫 집계 전 항목. 현재값 화면(요약 방 카드, 공기질 현재값, 상태 탭 센서 목록·배터리)과 방 목록·색 순서
    - 첫 집계 전 항목: `rollup_dirty`·`rollup_claimed`에 있고 `rollup_series`에 없는 (기기, 컴포넌트, capability, 속성). 두 표는 집계 전 시간대만 담아 작음. 단위는 그 항목의 최신 측정값 1건(기본 키 조회)
    - 고르는 규칙은 같음: (기기, 속성)마다 `_series_rank`(main 컴포넌트, capability 순위, PM2.5는 `fineDustSensor` 우선), 공기질 기기 온습도 제외. 집계는 `rollup_claimed`의 항목을 모두 `rollup_series`에 등록하므로, 다음 집계 뒤 `index`가 지금의 `live_index`와 같음
    - 방 이름·기기 이름: 두 목록 모두 `devices` 표를 그때그때 읽음. 앱에서 방을 옮긴 뒤 기기 목록을 새로고침하면 집계를 기다리지 않고 바뀜
    - 화면: 상태 탭 센서 목록에 "첫 집계 전" 표시. 추세·공기질 차트에 "첫 집계 뒤 차트에 나옵니다" 안내(`/api/series`의 `pending`)
  - 방 단위 화면은 값을 그 시점의 방으로 나눔. 아래 [방 단위 화면과 방 이력](#방-단위-화면과-방-이력)
  - `/hub/status`: SmartThings 허브용 요약 (아래 [허브 상태 경로](#허브-상태-경로-hubstatus))
  - `/api/air`: 공기질 탭의 틀. 데이터가 있는 항목(단위별), 데이터가 없는 자리(`reserved`), 방별 현재값·등급. 차트는 `/api/series`로 받음
  - `/api/series`: 공기질 항목도 받고 계열마다 단위와 자릿수를 실음
  - `/api/network`: 인터넷 탭. `netmon.db`와 현재값 파일만 읽음 ([인터넷 사용량](#인터넷-사용량-netmonpy))
  - `/api/plants`, `/api/plant-dli`: 식물 탭. 식물 목록·프리셋·계수, 식물 하나의 일별 DLI. 계산 방법은 [PLANTS](PLANTS.md)
  - `POST /api/plants/save`, `POST /api/plants/delete`: 식물 설정 쓰기. 로그인, `Origin` 필수, JSON만 ([PLANTS: 쓰기 API의 보호](PLANTS.md#쓰기-api의-보호))
  - `GET /api/collect-now`, `POST /api/collect-now/request`: 수집기 요청 상태와 요청. 쓰기 보호는 식물 설정과 같음 ([대시보드 요청](#대시보드-요청-controlpy))
- `session.py`
  - scrypt 비밀번호 검증과 서명된 세션 쿠키
  - 세션 키는 비밀번호 해시에서 유도해 재시작해도 유지
  - 비밀번호를 바꾸면 기존 세션 모두 무효
- `static/`
  - 화면 코드와 자체 SVG 차트(`charts.js`)
  - 외부 자원 불러오지 않음

### 화면

- 탭: 요약, 추세, 공기질, 조도 분포, 식물, 재실, 플러그, 인터넷, 상태. 스마트폰 폭에 들어가게 맞추고, 아주 좁으면 탭 줄만 옆으로 밂
- 요약 탭: 방별 현재값 띠(온도 크게, 습도·조도·재실), 최근 24시간 온도 큰 차트 1개, 습도·조도 작은 차트 2개, 방별 상태 표
  - 공기질 데이터가 있는 방만 띠에 PM2.5·CO2 현재값을 더함. 기기가 등급을 주면 괄호 안에 표시
- 공기질 탭
  - 기간: 24시간(시간별), 1개월(일별), 1년(주별)
  - 항목 자리: `air.AIR_SLOTS` 순서(PM2.5, CO2, PM1.0, PM4.0, PM10, TVOC, HCHO, CO, VOC 지수, NOx 지수)로 늘 둠. 데이터가 없으면 표는 "—", 차트 자리는 "측정기 없음". 공기질 기기가 하나도 없으면 자리 없이 안내만 표시
    - PM4.0, VOC 지수, NOx 지수는 예비 자리 (DIY 측정기 SEN68용). SmartThings capability가 정해지면 키를 실제 속성 이름으로 바꾸고 `AIR_CAPABILITIES`·`AIR_METRICS`에 더함
  - 방별 현재값 표: 기기가 등급을 주면 괄호 안에 표시
  - 차트: 항목마다 하나, 같은 항목이라도 기기마다 단위가 다르면 단위별로 나눔. 방별 평균선과 최소~최대 띠, 표 보기
  - 과거 보기: 차트를 옆으로 끌거나 이전·다음·최신 버튼
  - PM10·TVOC·HCHO 차트 부제: "추정값(추세용)"
  - 단위 표시: 서버가 다듬은 단위(μg/m³ 등). 다듬지 않은 단위가 와도 `^3`은 위 첨자로 표시
  - 온습도는 넣지 않음. 다른 탭에서 봄
  - 데이터 없음: "공기질 센서 없음" 안내와 함께, 측정기를 연결하면 첫 집계(매시 2분) 뒤 방별 추세가 나온다고 표시
- 공기질 기기의 온습도: 설정 `[dashboard] air_quality_temp_in_rooms`(기본 `false`)
  - `false`: 방별 온습도(요약·추세·이슬점)에 섞지 않아 대시보드에 보이지 않음. PV28-CW 온도는 정수 °C에 사용자 보정값이 들어가기 때문
  - `true`: 방별 온습도에 섞음
- 조도 화면의 색: 전구색 계열
- 인터넷 탭
  - 기간: 24시간(시간별), 1개월(일별), 1년(주별)
  - 현재값: 지금 받기·보내기 Mbps, 오늘 받은·보낸 양, 공유기 링크 속도. 읽기 오류가 이어지면 그 시작 시각을 표시
  - 차트: 받은·보낸 양(GB), 속도(평균 Mbps 선, 1분 최대까지 띠). 표 보기
  - 과거 보기: 차트를 옆으로 끌거나 이전·다음·최신 버튼. 두 차트가 함께 움직임
  - 꺼져 있거나(`enabled = false`) 기록이 없으면 안내만 표시
- 식물 탭
  - 식물 고르기, 기간 14·30·90일, 식물 추가·고치기(이름, 종류, 생육 단계, 목표 범위, 조도 센서, 주 조명 종류, 참고용 와트·개수)
  - 환산: 주 조명 종류의 lux→PPFD 계수 하나를 하루 전체에 씀
  - 현재값: 오늘 지금까지와 예상치, 최근 7일 평균과 판정(충분·부족·과다)
  - 차트: 일별 DLI 막대, 목표 범위 띠, 데이터가 80% 미만인 날은 흐리게, 오늘 예상치는 점선. 표 보기
- 상태 탭
  - 지금 수집: "기기 목록 새로고침", "측정값 지금 가져오기" 버튼. 걸리는 시간 추정과 다음 가능 시각, 마지막 결과 표시 ([대시보드 요청](#대시보드-요청-controlpy))
  - 기간: 1시간(1분별), 24시간(5분별, 14일보다 전은 1시간 평균)
  - RPi 현재값: CPU 온도, CPU 클럭, CPU Load(1분, %), 여유 메모리, 디스크 여유, 가동 시간
  - 차트: CPU 온도, CPU 클럭, CPU Load, 코어별 CPU 사용률
  - 비교 온도: 설정 창에서 RPi가 놓인 방의 온도 센서를 고르면 CPU 온도 차트에 함께 그리고, 현재값과 표에 `CPU (방)` 형식으로 표시. 선택은 브라우저별로 저장(`localStorage`), 고른 센서가 없어지면 비교하지 않음
  - 그 밖: 이벤트 로그, 수집 상태, 센서별 마지막 보고

### 방 단위 화면과 방 이력

- 기기가 방을 옮기면 옮기기 전 값은 이전 방, 뒤 값은 새 방에 보임. 한 방에 기기가 바뀌어 들어오면 방 기준으로 이어짐
- 기간과 경계 규칙은 집계와 같음 ([방 이력과 재실↔조도 짝](#방-이력과-재실조도-짝-roomhistory-lux_pairs)). `Context.room_history`로 요청마다 한 번 읽음
- 방 단위 (장소 이름으로 묶음)
  - `/api/series`(요약 차트, 추세, 공기질 차트, 과거 끌기 포함): 계열 `id`가 장소 이름. 기기마다 칸 값을 그 칸의 방으로 나눈 뒤 방별로 합침
    - 시간 칸: 칸 시작 시각의 방
    - 일·주 칸 안에 경계가 있으면 그 칸만 `rollup_hour`에서 방별로 다시 계산. coverage는 칸 전체(진행 중이면 지난 시간) 대비라서 두 방의 조각을 더하면 원래 칸과 같음
    - 같은 때 한 방에 기기가 여럿이면 coverage 가중 평균, 최소의 최소, 최대의 최대, coverage 합(최대 1)
    - 이슬점: 같은 때 같은 방의 온도와 습도로 계산 (기기가 달라도)
    - `other_rooms`: 그 묶음에는 값이 없지만 그 기기들이 있던 방(예전 방 등). 범례와 방 선택에 미리 싣고, 과거로 끌면 나옴
  - `/api/lux-dist?room=`: 조도 센서가 그 방에 있던 기간의 시간 칸만. 평균·최소·최대도 시간 집계에서. 재실 중만은 그 방에 있던 재실 센서의 `lux_occ_hour`. 고를 수 있는 방은 `/api/meta`의 `lux_rooms`(조도 센서가 지금 있거나 예전에 있던 방)
  - `/api/occupancy`: 방별. 재실 센서가 그 방에 있던 기간만. `lux_room`은 그 방에 조도 센서가 있었을 때 재실 중 조도를 보여 줄 방
  - 같은 때 한 방에 조도·재실 센서가 여럿이면 목록 앞쪽 센서만 씀 (겹쳐 세지 않게)
  - 요약 방 카드: 지금 방만. 오늘 최저·최고는 오늘 그 방으로 옮겨 왔으면 옮긴 뒤(칸 시작 기준)만
- 기기 단위 (그대로): 상태 탭 센서 목록·마지막 보고·배터리, 시스템 탭 비교 온도, 식물 조도 센서, 플러그. 방은 지금 방만 표시
- 색: 방 목록(`Context.rooms()`)이 지금 방에 더해 그 기기들의 예전 방도 담아 이름순으로 색을 정함. 과거에만 있던 방도 화면마다 같은 색
- 한계: 이동한 시간 칸 하나는 통째로 이전 방에 들어가므로, 그 칸의 최소~최대에 새 방 값이 섞일 수 있음

### API 캐시

| API | 캐시 기준 |
|---|---|
| `/api/series`, `/api/lux-dist`, `/api/occupancy`, `/api/plugs` | 집계 완료 시각과 현재 시 |
| `/api/summary`, `/api/status`, `/api/meta`, `/api/system`, `/api/air`, `/api/network` | 15초 |
| `/api/plants`, `/api/plant-dli` | 15초. 식물 설정을 쓰면 바로 무효 |
| `/api/collect-now` | 요청·결과 파일이 바뀔 때까지 |

### 화면 상단 경고

- 생성 위치: `api.alerts()`

| 경고 | 조건 |
|---|---|
| 재인증 필요 | `auth_state = reauth_required` |
| 수집 중단 | 마지막 성공 후 30분 초과 |
| 집계 지연 | 마지막 집계 후 2시간 10분 초과 |
| 디스크 부족 | 여유 공간 1GB 미만 |
| 배터리 부족 | 20% 미만 |
| 전압 부족, 스로틀링, 과열 | 모니터 현재값이 30초 안에 갱신됐고 해당 상태가 진행 중 |

### 허브 상태 경로 (`/hub/status`)

- 용도: SmartThings Hub V3의 Edge 드라이버([edge-driver/](../edge-driver/README.md))가 60초마다 읽어 SmartThings 앱 기기로 표시
- 접근: 로그인 없음. `[web] hub_status_allow`에 적힌 IP 주소만 200, 그 밖과 목록이 빈 경우 404. `allowed_networks` 검사보다 먼저 판정
- 방식: GET·HEAD만, 캐시 없음(`Cache-Control: no-store`). 새로 측정하지 않고 수집 DB `meta`, 모니터 현재값 파일, `shutil.disk_usage`만 읽음
- 응답에 넣지 않는 것: 기기·방 이름, 위치 ID, 오류 문구(`last_error`), 비밀값
- 생성 위치: `api.hub_status()`, 판정은 `api.collect_health()`

```json
{"now_ms":1763010300000,"collect_ok":true,"collect_state":"ok","collect_text":"정상",
 "last_ok_ms":1763010000000,"last_ok_text":"11-13 14:00","cpu_temp_c":52.6,"cpu_mhz":900.0,
 "cpu_pct":12.4,"disk_used_pct":76.2,"sysmon_fresh":true}
```

| 필드 | 출처 |
|---|---|
| `collect_ok`, `collect_state`, `collect_text` | 아래 판정 |
| `last_ok_ms`, `last_ok_text` | `meta.last_ok_ms`, 글자는 KST `월-일 시:분` |
| `cpu_temp_c`, `cpu_mhz`, `cpu_pct` | 모니터 값. 현재값 파일이 30초 넘게 갱신되지 않았으면 `null`, `sysmon_fresh = false` |
| `cpu_temp_c` | CPU 온도 °C, 가장 최근 끝난 1분의 평균(`minutes.temp_avg`, DB에 아직 없으면 현재값 파일의 `pending`). 그 분이 3분보다 오래됐으면 5초 순간값 |
| `cpu_pct` | CPU 사용률 %, 끝난 1분 요약 최근 5개의 `cpu_avg` 평균 (빈 값은 뺌). 없으면 최근 60초 평균(`cpu_pct_1m`), 그것도 없으면 순간값 |
| `cpu_mhz` | CPU 클럭, 5초 순간값 |
| `disk_used_pct` | DB가 있는 파일 시스템의 사용률 |

수집 판정 (위에서부터 먼저 맞는 것)

| `collect_state` | 조건 | `collect_ok` |
|---|---|---|
| `reauth` | `auth_state = reauth_required` | false |
| `unknown` | `last_ok_ms` 없음 | false |
| `stopped` | 마지막 수집 성공 후 30분 초과 | false |
| `history` | 이력 조회 연속 실패가 10분 초과 | 60분 이하 true, 초과 false |
| `ok` | 그 밖 | true |

- 30분, 10분은 화면 상단 경고와 같은 기준. 이력 실패 중에도 현재값은 임시 수집되므로 1시간까지는 이상으로 보지 않음
- 앱의 `contactSensor`는 `collect_ok = false`이면 열림. 허브가 3회 연속 못 읽어도 열림(드라이버 판정)

## DB 테이블

- 정의의 원본: `stcollector/schema.sql`
- 시각: 모두 UTC epoch 밀리초로 저장, 화면에서만 KST로 변환
- 저널 방식: WAL
- 웹: 시작 때 스키마 적용을 제외하면 읽기만 수행
- 식물 설정은 별도 파일 `plants/plants.db`의 `plants` 테이블. 웹만 씀 ([PLANTS](PLANTS.md#식물-설정-저장))

| 테이블 | 역할 | 쓰는 쪽 |
|---|---|---|
| `meta` | 키-값 상태. `mode`, `auth_state`, `last_ok_ms`, `last_error`, `last_error_ms`, `location_id`, `history_cursor:<위치>`, `rollup_closed_until_ms`, `rollup_finished_ms`, `rollup_retention_ms`, `schema_version` | 수집, 집계 |
| `devices` | 기기, 현재 방, 위치, capability 목록 | 수집 |
| `device_rooms` | 기기 방 이력. 한 행은 `from_ms`부터 같은 기기의 다음 행 `from_ms` 전까지. 아래 [기기 방 이력](#기기-방-이력-device_rooms) | 수집, `stcollector rooms` |
| `readings` | 원본 측정값. 기본 키는 (기기, 컴포넌트, capability, 속성, 보고 시각) | 수집 (삭제는 집계) |
| `cursors` | 기기별 마지막 수신 시각 | 수집 |
| `rollup_dirty` | 새 측정값이 들어온 시간대. 트리거가 채움 | 트리거, 집계 |
| `rollup_claimed` | 집계가 처리 중인 시간대 | 집계 |
| `rollup_series` | 집계가 아는 측정 항목 목록. `readings`를 훑지 않기 위해 둠 | 집계 |
| `rollup_hour`, `rollup_day`, `rollup_week` | 시간 가중 평균, 최소, 최대, 마지막 값, 건수, coverage | 집계 |
| `lux_hist_hour` | 조도 구간별 체류 시간(초) | 집계 |
| `occupancy_hour` | 재실 시간과 재실 여부를 알고 있던 시간 | 집계 |
| `lux_occ_hour` | 재실 중 조도 분포 | 집계 |

### 기기 방 이력 (`device_rooms`)

- 목적: SmartThings에서 기기의 방을 바꿔도 지난 데이터는 그때의 방에 남기기. `devices.room_id`·`room_name`은 현재 방
- 칸: `device_id`, `from_ms`(이 방에 있기 시작한 시각, UTC ms), `room_id`, `room_name`, `source`. 기본 키 (`device_id`, `from_ms`)
- `source`
  - `initial`: 처음 본 방. `from_ms = 0`. 표가 생기기 전 DB는 DB를 열 때 현재 방으로 한 행씩 채움 (지금까지의 데이터는 현재 방으로 봄)
  - `refresh`: 기기 목록 갱신(`Database.upsert_devices`, 하루 1회와 대시보드 새로고침 버튼)에서 `room_id`가 그 기기 최신 행과 다르면 `from_ms = 갱신 시각`으로 추가. 실제 이동은 그 전 갱신과 이번 갱신 사이 어느 때일 수 있음. 이미 읽는 기기·방 목록으로 비교하므로 CLI 호출은 늘지 않음
  - `manual`: `stcollector rooms move`로 사람이 넣은 이동 ([OPERATIONS: 기기 방 이력](OPERATIONS.md#기기-방-이력))
- 방 이름만 바뀐 경우(`room_id` 같음): 새 행 없이 그 `room_id`의 모든 행 이름을 새 이름으로 고침 (방 하나에 이름 하나)
- 정리: 사람이 고친 뒤 앞 행과 `room_id`가 같은 행(처음 행 제외)은 이동이 아니므로 지움
- 읽는 쪽: 방 단위 화면([방 단위 화면과 방 이력](#방-단위-화면과-방-이력))과 재실↔조도 짝([방 이력과 재실↔조도 짝](#방-이력과-재실조도-짝-roomhistory-lux_pairs))

## 서비스와 타이머

```mermaid
flowchart TB
    timer["stcollector-rollup.timer<br/>매시 2분, Persistent"]
    rollup["stcollector-rollup.service<br/>oneshot"]
    collector["stcollector.service<br/>상시 실행"]
    web["stcollector-web.service<br/>상시 실행"]
    db[("/var/lib/stcollector/sensors.db")]

    timer -->|"시작"| rollup
    collector -->|"쓰기"| db
    rollup -->|"읽기와 쓰기"| db
    web -->|"읽기"| db
```

- 타이머만 집계 서비스를 시작하고, 서비스끼리는 DB로만 연결
- 그림에 없는 `stcollector-sysmon.service`: 수집 DB를 쓰지 않는 상시 모니터
- 그림에 없는 `stcollector-netmon.service`: 수집 DB를 쓰지 않는 상시 인터넷 사용량 기록
  - 모니터(`sysmon`)에 넣지 않은 이유: 모니터는 `PrivateNetwork=true`라 네트워크가 아예 없음. 공유기를 읽으려고 모니터의 제한을 풀지 않고 서비스를 나눔

| 유닛 | 형태 | 실행 | 주요 제한 |
|---|---|---|---|
| `stcollector.service` | 상시, 실패 시 30초 뒤 재시작 | `run` | 나가는 네트워크 허용. CLI의 V8 JIT 때문에 `MemoryDenyWriteExecute=false` |
| `stcollector-web.service` | 상시, 실패 시 재시작. 종료 코드 2는 재시작 안 함 | `web` | `MemoryMax=128M`, 집 안 대역과 루프백만 통신 |
| `stcollector-rollup.service` | 1회 실행 (`oneshot`) | `rollup` | `MemoryMax=256M`, `Nice=10`, IO idle, `PrivateNetwork=true` |
| `stcollector-rollup.timer` | 매시 2분, 꺼져 있던 동안 놓치면 켜진 뒤 1회 | 위 서비스를 시작 | |
| `stcollector-sysmon.service` | 상시, 실패 시 30초 뒤 재시작. 종료 코드 2는 재시작 안 함 | `sysmon` | `MemoryMax=48M`, `Nice=5`, IO idle, `PrivateNetwork=true`, 자격증명 경로 접근 차단 |
| `stcollector-netmon.service` | 상시, 실패 시 30초 뒤 재시작. 종료 코드 2는 재시작 안 함 | `netmon` | `MemoryMax=48M`, `Nice=5`, IO idle, `IPAddressAllow=192.168.0.0/24 239.255.255.250/32`(그 밖 거부), `AF_INET`·`AF_UNIX`만, `MemoryDenyWriteExecute=true`, 자격증명 경로 접근 차단 |

- `install.sh`: 유닛 복사와 `daemon-reload`만 수행
- 활성화(`enable`): 사람이 직접 수행. 현재 RPi는 수집, 웹, 모니터, 집계 타이머 모두 활성화, 부팅 시 자동 시작. 인터넷 사용량은 배포 뒤 따로 활성화
- 설치 시 재시작 대상: 이미 실행 중인 수집, 웹, 모니터, 인터넷 사용량만
- 유닛 사이의 `After=`, `Requires=` 의존 관계: 없음
- 중복 실행 방지: 수집기, 집계, 모니터, 인터넷 사용량이 각각 잠금 파일(`sensors.db.lock`, `sensors.db.rollup.lock`, `sysmon/sysmon.db.lock`, `netmon/netmon.db.lock`) 사용
- 실행 계정: 수집, 웹, 집계, 모니터, 인터넷 사용량 모두 `stcollector`
- 공통 보안 옵션: `ProtectSystem=strict`, `ProtectHome=true`, `NoNewPrivileges=true` 등
- 쓰기 가능 위치: `StateDirectory`인 `/var/lib/stcollector`만. 웹은 이 안에서 코드상 `plants/`와 `control/request.json`에만 씀 (유닛으로는 더 좁히지 않음). 모니터는 `/var/lib/stcollector/sysmon`과 `/run/stcollector-sysmon`만, 인터넷 사용량은 `/var/lib/stcollector/netmon`과 `/run/stcollector-netmon`만

## 파일 위치

| 경로 | 내용 | 소유, 권한 |
|---|---|---|
| `/opt/stcollector` | 코드 | root, 읽기만 |
| `/opt/stcollector-cli/smartthings` | CLI 실행 파일 | root:stcollector, 750 |
| `/opt/stcollector-cli/login-bin/xdg-open` | 헤드리스 로그인용 스크립트 | root:stcollector, 750 |
| `/usr/local/bin/stcollector` | 명령행 래퍼. `stcollector` 계정으로 전환해 실행 | root, 755 |
| `/etc/stcollector/config.toml` | 설정, 대시보드 비밀번호 해시 | root:stcollector, 640 |
| `/var/lib/stcollector/sensors.db` (`-wal`, `-shm`) | 데이터 | stcollector, 폴더 700 |
| `/var/lib/stcollector/cli/.local/share/@smartthings/cli/credentials.json` | CLI 자격증명 | stcollector, 파일 600, 폴더 700 |
| `/var/lib/stcollector/cli/.local/state/@smartthings/cli/smartthings.log` | CLI 자체 로그 | stcollector |
| `/var/lib/stcollector/token.json` | OAuth 토큰 (OAuth 방식일 때만) | stcollector, 600 |
| `/var/lib/stcollector/sysmon/sysmon.db` | RPi 상태 1분 요약과 이벤트 | stcollector, 폴더 700 |
| `/run/stcollector-sysmon/current.json` | RPi 상태 현재값 (tmpfs) | stcollector, 폴더 700 |
| `/var/lib/stcollector/netmon/netmon.db` | 인터넷 송수신 1분 기록과 시간별 합 | stcollector, 폴더 700 |
| `/run/stcollector-netmon/current.json` | 인터넷 사용량 현재값 (tmpfs) | stcollector, 폴더 700 |
| `/var/lib/stcollector/plants/plants.db` | 식물 설정 (대시보드에서 입력) | stcollector, 폴더 700 |
| `/var/lib/stcollector/control/request.json`, `result.json` | 대시보드 → 수집기 요청과 결과 | stcollector, 폴더 700, 파일 600 |

## 보안 경계

```mermaid
flowchart LR
    subgraph internet["인터넷"]
        outsider["외부 접속"]
        st["SmartThings 서버"]
    end
    subgraph lan["집 안 네트워크"]
        browser["브라우저"]
        pc["PC의 SSH"]
        hub["SmartThings 허브"]
        router["집 공유기<br/>192.168.0.1"]
    end
    subgraph rpi["Raspberry Pi"]
        fw["ufw 기본 거부<br/>집 안 대역의 22, 8080, 8090(에브리봇)<br/>공유기의 UPnP 응답"]
        homecam["homecam 계정<br/>홈캠 서버 (별도 프로젝트, 쉬는 중)"]
        everybot["homesensor 계정<br/>에브리봇 이미지 서버 (별도 프로젝트)"]
        subgraph account["stcollector 계정, systemd 보안 옵션"]
            web["웹<br/>allowed_networks, IPAddressAllow, 비밀번호"]
            collector["수집기<br/>ALLOWED_COMMANDS 읽기 명령만"]
            rollup["집계<br/>PrivateNetwork"]
            netmon["인터넷 사용량<br/>ALLOWED_ACTIONS 읽기 액션만"]
            cred[("CLI 자격증명<br/>파일 600, 폴더 700")]
            db[("SQLite")]
        end
    end

    outsider -.->|"포트포워딩 없음, 웹훅 없음"| fw
    browser --> fw
    pc --> fw
    hub -->|"GET /hub/status만"| fw
    fw --> web
    fw -.->|"8443, 8081 (쉬는 동안 닫음)"| homecam
    fw -->|"8090"| everybot
    web -->|"읽기 전용"| db
    collector --> db
    rollup --> db
    collector --> cred
    collector -->|"나가는 HTTPS, IP 제한 없음"| st
    netmon -->|"UPnP 읽기, 집 안 대역만"| router
```

| 경계 | 막는 수단 | 한계 |
|---|---|---|
| 인터넷 → RPi | 포트포워딩 없음, 웹훅 없음, `ufw` 기본 거부 | 운영 설정에 의존, 코드가 강제하지 않음 |
| 집 안 네트워크 → 홈캠 (8443, 8081) | `ufw` 집 안 대역만. 그 밖의 보호는 홈캠 프로젝트가 맡음 | 센서 쪽 코드 밖. 같은 RPi의 CPU·메모리·전원을 나눠 씀 ([OPERATIONS: 같은 RPi의 홈캠](OPERATIONS.md#같은-rpi의-홈캠)) |
| 집 안 네트워크 → 에브리봇 이미지 서버 (8090) | `ufw` 집 안 대역만, 그림과 상태만 주는 읽기 전용 GET, systemd `ProtectHome=read-only` | 로그인 없음. sudo 가능한 `homesensor` 계정으로 동작 ([OPERATIONS](OPERATIONS.md#같은-rpi의-에브리봇-이미지-서버)) |
| 집 안 네트워크 → 대시보드 | `ufw`, 앱의 `allowed_networks`, 웹 서비스의 `IPAddressAllow`, 비밀번호 | HTTP라서 비밀번호와 쿠키가 집 안 네트워크에서 암호화되지 않음. 쿠키에 `Secure` 적용 불가 |
| SmartThings 허브 → `/hub/status` | `hub_status_allow`에 적은 IP만, 읽기 전용 GET, 이름·오류 문구·비밀값 없는 요약 | 로그인 없음. 허브 IP를 다른 기기가 쓰면 같은 요약을 볼 수 있음 (공유기에서 허브 IP 고정) |
| 대시보드 → 수집기 요청 | 식물 설정 쓰기와 같은 검사, 요청 종류 두 가지만, 진행 중 거절, 최소 간격(웹과 수집기 양쪽) | 로그인한 사용자는 10분에 한 번 CLI 약 5회를 일으킬 수 있음 |
| 대시보드 → 식물 설정 쓰기 | 로그인, `Origin` 필수·일치, `Sec-Fetch-Site`, JSON만, 4KB, 값 허용 목록 검사, 별도 파일 `plants.db`에만 씀 | 같은 계정이라 OS 권한으로는 웹도 `sensors.db`에 쓸 수 있음. 막는 것은 코드(읽기 전용 연결) |
| 대시보드 로그인 | scrypt, IP별 5회 실패 시 5분 차단, `HttpOnly`·`SameSite=Lax` 쿠키, POST `Origin` 검사, 자체 출처만 허용하는 CSP | 로그인 전 접근 가능 범위는 로그인 화면, CSS, manifest, 아이콘 |
| 수집기 → 기기 제어 | `ALLOWED_COMMANDS` 허용 목록 | 수집기 안의 제한. 자격증명 파일 유출 시 차단 불가 |
| 인터넷 사용량 → 공유기 | `ALLOWED_ACTIONS` 읽기 액션 허용 목록, 공유기 주소만, 서비스의 `IPAddressAllow` | 공유기 UPnP는 로그인 없이 쓰기 액션도 받으므로, 막는 것은 이 코드의 허용 목록뿐 |
| CLI 자격증명 파일 | `stcollector` 계정 전용 (파일 600, 폴더 700) | 권한은 `controller:stCli`로 제어까지 가능. 웹과 집계도 같은 계정으로 동작, sudo 사용자는 읽기 가능 |
| 프로세스 격리 | systemd 보안 옵션 | 수집 서비스는 나가는 IP 제한 없음 |
| 로그 | CLI 오류 문구 가림, 웹 접속 로그 없음 | CLI 자체 로그의 내용은 미확인 |

- DB 사본도 외부 업로드 금지: 기기 이름, 방 이름, 위치 ID 포함
