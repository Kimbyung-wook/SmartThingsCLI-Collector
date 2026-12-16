# 운영

- 설치: [README](../README.md)
- 구조: [ARCHITECTURE](ARCHITECTURE.md)
- 명령 실행 위치: 모두 RPi의 SSH 창

## 일상 점검

- 먼저 볼 곳: 대시보드의 상태 탭과 상단 경고
- 경고 항목: 수집 중단, 재인증 필요, 집계 지연, 디스크 부족, 배터리 부족, 전압 부족, 스로틀링, 과열
- 경고 조건: [ARCHITECTURE](ARCHITECTURE.md#웹-web)

### 서비스

```bash
systemctl status stcollector stcollector-web stcollector-sysmon stcollector-netmon --no-pager
```

```bash
systemctl list-timers stcollector-rollup.timer --no-pager
```

- **수집 서비스가 active여도 수집이 멈췄을 수 있음**
- 로그인이 만료돼도 프로세스는 끝나지 않고 5분마다 재시도하므로 아래 수집 상태까지 확인

### 로그

```bash
journalctl -u stcollector -n 50 --no-pager
```

```bash
journalctl -u stcollector-web -n 20 --no-pager
```

```bash
journalctl -u stcollector-rollup -n 20 --no-pager
```

```bash
journalctl -u stcollector-sysmon -n 20 --no-pager
```

```bash
journalctl -u stcollector-netmon -n 20 --no-pager
```

### 수집 상태

```bash
sudo -u stcollector sqlite3 /var/lib/stcollector/sensors.db "select key, value from meta where key in ('mode','auth_state','last_ok_ms','last_error','rollup_finished_ms','status_sweep_ms')"
```

- `auth_state` 정상값: `ok`
- 시각 값: UTC epoch 밀리초
- `status_sweep_ms`: 배터리를 마지막으로 읽은 시각. 위치 이력에 battery가 남지 않아 수집 서비스 시작 직후와 이후 6시간(`[collect.status_interval_s] battery`)마다 `devices --status` 1회로 따로 읽음. 실패하면 수집 로그에 "배터리 상태 조회 실패" 경고, 1시간 뒤 재시도
- 배터리 저장 확인: `sudo -u stcollector sqlite3 /var/lib/stcollector/sensors.db "select count(*), max(ts_ms) from readings where attribute='battery'"`

### 전압

```bash
vcgencmd get_throttled
```

| 값 | 뜻 |
|---|---|
| `throttled=0x0` | 부팅 후 전압 부족과 스로틀링 기록 없음 |
| 비트 0 (`0x1`) | 지금 전압 부족 |
| 비트 2 (`0x4`) | 지금 스로틀링 |
| 비트 16 (`0x10000`) | 부팅 후 전압 부족이 있었음 |
| 비트 18 (`0x40000`) | 부팅 후 스로틀링이 있었음 |

- 0이 아닐 때: [POWER_TEST](POWER_TEST.md) 참고
- 운영 설정: 5V 2.4A 어댑터(2026-11-22부터), BT·Wi-Fi 끔, 1200MHz(2026-12-04부터), 1코어
- 시험 범위: 어댑터별 단계별 부하 시험 약 12분. 5V 2.4A 어댑터는 1코어로 900·1200·1400MHz 시험
- 장시간 운영: 900MHz로 약 11.5일(2026-11-22 점검), 1200MHz로 약 36시간(2026-12-06 점검) 뒤에도 `0x0`
- 지난 기록: 상태 탭의 이벤트 로그에 전압 부족 시작 시각과 직전 60초의 프로세스 표시
- `nproc`이 `1`: 1코어 설정 적용 상태

### 디스크

```bash
df -h /
```

```bash
sudo du -sh /var/lib/stcollector /var/lib/stcollector/cli/.local/state
```

- 뒤쪽 경로: CLI 자체 로그 위치
- 회전 여부와 쓰기량: RPi 미확인. 처음 며칠은 크기 증가 속도 확인

### 집계 수동 실행

| 목적 | 명령 |
|---|---|
| 끝난 시간까지 집계 | `stcollector rollup` |
| 타이머와 같은 샌드박스, 같은 메모리 제한으로 실행 | `sudo systemctl start stcollector-rollup.service` |
| 원본 전체를 다시 계산 | `stcollector rollup --full` |

- `--full` 사용 시점: 처음 한 번이나 집계 규칙을 바꾼 뒤에만
- `--full` 부담: 원본이 쌓일수록 오래 걸리고 microSD 쓰기 증가

### 명령 목록

| 명령 | 용도 |
|---|---|
| `stcollector check` | 기기 목록과 이벤트 이력 점검 |
| `stcollector run` | 수집 루프. systemd 서비스용 |
| `stcollector rollup` | 집계 |
| `stcollector web` | 대시보드 서버. systemd 서비스용 |
| `stcollector sysmon` | RPi 상태 모니터. systemd 서비스용 |
| `stcollector netmon` | 공유기 인터넷 사용량 기록. systemd 서비스용 |
| `stcollector intervals` | 센서별 보고 간격 리포트 |
| `stcollector rooms list \| move \| remove` | 기기 방 이력 보기·지난 이동 넣기·잘못 넣은 행 지우기 ([기기 방 이력](#기기-방-이력)) |
| `stcollector hash-password` | 대시보드 비밀번호 해시 생성 |
| `stcollector auth` | OAuth 방식 승인. CLI 방식에서는 안내문만 출력 |

### 기기 방 이력

- 기기의 방을 SmartThings에서 바꾸면 다음 기기 목록 갱신(하루 1회, 또는 상태 탭 **기기 목록 새로고침**) 때 그 시각부터 새 방으로 기록됨. 그 전 데이터는 이전 방에 남음
- 실제로 옮긴 시각이 갱신보다 이르거나, 방 이력이 생기기 전(이 기능 배포 전)의 이동은 사람이 넣음
- 기기 이름과 방 이름이 화면에 나오므로 RPi에서만 실행. 시각은 KST `YYYY-MM-DD HH:MM`

```bash
stcollector rooms list                      # 기기별 방 이력과 DB가 아는 방 ID
stcollector rooms list <기기> --smartthings  # 그 기기만, SmartThings 위치의 방 전체도 (CLI 읽기 1회)
stcollector rooms move <기기> --from "YYYY-MM-DD HH:MM" --previous-room-id <이전 방 ID>
stcollector rooms move <기기> --from "YYYY-MM-DD HH:MM" --room-id <옮긴 방 ID>
stcollector rooms remove <기기> --from "YYYY-MM-DD HH:MM"
```

- `<기기>`: 기기 ID 또는 대시보드에 보이는 라벨 (같은 라벨이 여럿이면 ID)
- `move --from T`: T부터 그 방에 있었다고 기록 (`source = manual`)
  - `--room-id`를 빼면 T 시점에 기록된 방(대개 현재 방)
  - `--previous-room-id`: T 바로 앞 구간(처음 행 포함)의 방을 이 방으로 고침. "그 전에는 이 방에 있었다"
  - 지금 다른 기기가 없는 방은 DB가 모르므로, ID는 `list --smartthings`로 찾고 이름은 `move`가 SmartThings에서 1회 읽어 채움
- `remove --from T`: T에 시작하는 행 하나를 지움. 처음 행(`처음부터`)은 지울 수 없음
- 같은 명령을 두 번 실행해도 결과는 같음. 앞 행과 방이 같아진 행은 이동이 아니므로 자동으로 지움
- 대시보드의 방별 화면(추세, 조도 분포, 재실)은 바로 반영 (집계 표를 기간으로 잘라 읽음). 재실 중 조도의 지난 짝은 그대로라서, 바로잡으려면 한가할 때 `stcollector rollup --full`

### 수집 위치

- 계정에 위치가 여러 개면 설정 `[smartthings]`의 `location_id`에 수집할 위치를 지정
- 비워 두면 지난번에 수집한 위치를 이어 쓰고, 위치가 2개 이상인 동안 주기마다 경고 로그를 남김
- 공유받은 위치가 계정에 생기는 것처럼 저장소 밖의 변화로도 위치 수가 바뀜
- 규칙 전체: [ARCHITECTURE: 위치 선택](ARCHITECTURE.md#위치-선택-collectorresolve_location-020r3)

### 새 기기를 바로 반영하기

- 수집기는 기기 목록을 하루에 한 번(`device_refresh_s`) 다시 읽음. 새 기기는 그때까지 이력에서 건너뜀
- 바로 반영: 대시보드 상태 탭 "지금 수집"의 **기기 목록 새로고침**
  - 수집기가 5초 안에 알아채 기기 목록을 다시 읽고 이력을 한 번 조회. 새 기기는 백필 범위(`backfill_days`)만큼 지난 값도 받음
  - 약 30~40초 걸림. 10분에 한 번만 가능
  - 결과에 새로 찾은 기기 이름과 저장한 측정값 수가 나옴
  - 새 기기는 바로 요약 방 카드, 공기질 현재값, 상태 탭 센서 목록에 나옴(상태 탭에 "첫 집계 전" 표시). 추세·공기질 차트는 첫 집계(매시 2분) 뒤에 나옴
  - 새 기기가 없으면 SmartThings 앱에서 기기가 이 위치에 있는지, 수집 대상 capability(온습도, 조도, 재실, 스위치·전력, 공기질)가 있는지 확인
- **측정값 지금 가져오기**: 다음 주기(최대 5분)를 기다리지 않고 이력을 한 번 조회. 1분에 한 번만 가능. 배터리는 6시간 주기 그대로(다시 읽으려면 서비스 재시작)
- 둘 다 진행 중이면 다른 요청을 받지 않음. 수집 서비스가 멈춰 있으면 "기다리는 중"에 머물고 10분 뒤 버려짐
- 서비스 재시작(`sudo systemctl restart stcollector`)도 같은 효과지만 버튼을 쓰면 sudo가 필요 없음
- 동작: [ARCHITECTURE: 대시보드 요청](ARCHITECTURE.md#대시보드-요청-controlpy)

### 공기질 측정기

- 기준 기기: PV28-CW (SmartThings Edge 드라이버, 허브가 LAN으로 폴링)
  - 측정 항목: CO2, PM1.0, PM2.5, PM10, HCHO, TVOC. CO와 공기질 지수는 없음
  - HCHO, TVOC, PM10은 추정값. 대시보드 차트 부제에 "추정값(추세용)"으로 표시
  - 같은 PM2.5를 두 capability로 보내지만 수집할 때 하나만 남김
  - 경보음 설정용 스위치는 수집하지 않아 플러그 탭에 섞이지 않음
  - 온습도는 기본으로 대시보드에 보이지 않음 (공기질 탭에도 넣지 않음)
- 실제 이력에 이벤트가 남는지: RPi 미확인 (배포 뒤 확인)
- 기존 설치에서 공기질을 받으려면 `/etc/stcollector/config.toml`을 고침 (방법은 [설정 바꾸기](#설정-바꾸기))
  - `[collect.attributes]`: 설정에 이 절이 있으면 코드 기본값 대신 이 절만 씀. `config.example.toml`의 공기질 줄(측정값과 등급)을 더함
  - `[collect.status_interval_s]`, `[rollup.max_hold_s]`: 코드 기본값과 합쳐 읽으므로 공기질 줄이 없어도 300초, 7200초(2시간)가 적용됨. 값을 바꿀 때만 줄을 더함
  - 깨끗한 공기에서 PM·HCHO·TVOC 차트에 빈 구간이 생기면: `[rollup.max_hold_s]`에서 그 항목만 21600(6시간)으로 늘리고 `stcollector rollup --full`
  - `[dashboard] air_quality_temp_in_rooms`: 공기질 기기의 온습도를 방별 온습도에 섞으려면 `true`. 기본 `false`라 이 절이 없어도 됨
  - 고친 뒤 수집·웹 서비스 재시작
- 항목 정의와 규칙: [ARCHITECTURE: 공기질 항목](ARCHITECTURE.md#공기질-항목-airpy)

### 인터넷 사용량

- 출처: 집 공유기(192.168.0.1)의 UPnP 읽기 액션. 공유기 전체 합계만, 기기별은 없음
- 켜기 (배포 뒤 처음 한 번)
  - `install.sh`가 설정에 `[netmon]` 절이 없으면 예시 파일의 절을 덧붙임
  - 서비스는 사람이 켬

```bash
sudo systemctl enable --now stcollector-netmon
```

- 끄기: `[netmon] enabled = false`로 두고 서비스 재시작, 또는 `sudo systemctl disable --now stcollector-netmon`. 꺼져 있으면 대시보드 인터넷 탭에 안내만 나옴
- 확인
  - 대시보드 인터넷 탭의 "지금" 값이 1분 안에 바뀌는지
  - 저장은 10분(`flush_s`)마다라서 DB에는 늦게 보임

```bash
sudo -u stcollector cat /run/stcollector-netmon/current.json
```

- 공유기를 못 찾을 때 (로그에 "공유기 송수신량을 읽지 못했습니다")
  - 공유기 설정에서 UPnP가 켜져 있는지 확인
  - UPnP 포트는 공유기 재시작 때 바뀔 수 있음. 먼저 SSDP로 찾고, 실패하면 `[netmon] location`을 씀. 주소가 바뀌었으면 `location`을 고치고 재시작
- 빈 구간이 생기는 경우: 공유기 재시작(카운터가 0으로), 3분 넘는 읽기 공백, 읽기 실패. 그 구간은 0이 아니라 결측
- 이 서비스가 멈추거나 오류가 나도 수집, 모니터, 웹은 영향 없음

### 식물 탭

- 식물은 대시보드 식물 탭에서 추가·수정·삭제. 저장 위치는 `/var/lib/stcollector/plants/plants.db`
- 설정 파일에 넣을 것은 없음
- 계산 방법, 주 조명 종류별 계수, 목표 범위의 근거: [PLANTS](PLANTS.md)

### 방화벽

- 2026-12-04부터 켬. 그 전에는 처음 설정 때 `ufw enable`이 적용되지 않아 꺼져 있었음
- 기본 정책: 들어오는 연결 거부, 나가는 연결 허용
- 허용 규칙

| 포트 | 출발지 | 용도 |
|---|---|---|
| 22/tcp | 집 안 대역 | SSH |
| 8080/tcp | 집 안 대역 | 대시보드, 허브의 `/hub/status` |
| 8090/tcp | 집 안 대역 | 에브리봇 지도 이미지 서버 (2026-12-15 추가) |
| 출발 포트 1900/udp | 공유기 | 인터넷 사용량의 SSDP 응답 |

```bash
sudo ufw status verbose
```

- 홈캠 규칙(8443·8081 등)은 홈캠을 쉬게 하면서 2026-12-15에 지움. 다시 켤 때 다시 추가
- 규칙 변경은 이 프로젝트가 맡음 (홈캠 쪽은 규칙을 바꾸지 않기로 함). `ufw reset`, `disable`, 기본 정책 변경 금지
- 커널 로그의 `UFW BLOCK` 중 공유기의 IGMP 질의(`PROTO=2`)는 정상

### 같은 RPi의 홈캠

- 2026-12-04 사용자 결정으로 홈캠 서버(별도 프로젝트 `iot_smartphone`)를 같은 RPi에 설치
- **2026-12-15부터 쉬는 중**(사용자 결정, 홈캠 쪽에서 적용): `homecam.service` 멈춤·자동 시작 끔, ufw 규칙 지움. 설치본과 설정은 남아 있음. 아래는 켜져 있을 때 기준
- 홈캠이 쓰는 것: 계정 `homecam`, `/opt/homecam`, `/etc/homecam`, `homecam.service`(메모리 상한 96M), 포트 8443·8081
- 2026-12-06 21:48 홈캠 쪽에서 SSH root 로그인을 끔(사용자 결정). `/etc/ssh/sshd_config.d/00-no-root-login.conf`의 `PermitRootLogin no`. 이 프로젝트는 `homesensor` 키 로그인과 sudo만 써서 영향 없음
- 홈캠 로그는 별도 네임스페이스(메모리 16MB). 전역 `journald.conf.d/size.conf`는 이 프로젝트 것 그대로

```bash
journalctl --namespace=homecam -n 50 --no-pager
```

- 수집이 밀리는지 보는 기준 (하나라도 해당하면 홈캠 쪽과 조정)
  - CLI 1회 15초 초과 (평소 약 6초)
  - 측정값 저장 간격 10분 초과 (평소 5분)
  - 전압 부족 1회 이상 (`vcgencmd get_throttled`, 상태 탭 이벤트)
  - `free -m`의 available 150MB 미만
- 코어 수·클럭을 올리는 결정, 부팅 설정 변경, 전원 시험은 이 프로젝트가 맡음. 절차와 근거: [POWER_TEST](POWER_TEST.md)

### 같은 RPi의 에브리봇 이미지 서버

- 2026-12-15 사용자 동의로 설치(별도 프로젝트 `everybot_with_smartthings`). SmartThings 앱에 보일 로봇청소기 지도 PNG를 줌
- 쓰는 것: 계정 `homesensor`, `~/everybot`, `everybot-image-server.service`(부팅 시 자동 시작), 포트 8090, apt 패키지 `python3-pil`·`fonts-dejavu-core`·`fonts-noto-cjk`
- 주소: `http://<RPi IP>:8090/map.png`, 상태는 `/status`. 로그인 없음, 읽기 전용
- 2026-12-15 22:25부터 방 지도 그림 17장(`~/everybot/tools/room_map/out`)을 `?view=이름`으로 골라 줌. 이름이 틀리면 `idle.png`, 그것도 없으면 시각이 찍힌 시험 그림
- 방 지도는 실제 집 평면도라 이 저장소, 백업, 보고서에 넣지 않음(폴더 700, 파일 600). 집 안 네트워크의 기기는 누구나 볼 수 있음
- 이전 코드와 유닛: `~/everybot/backup-20261215-roommap` (`installed.service`가 설치돼 있던 유닛)
- 2026-12-15 23:22에 그림 17장을 세로형(1080x1560)으로 교체(사용자 요청, 에브리봇 PM 경유). 이전 가로형: `~/everybot/backup-20261215-roommap-wide`
- 로봇과 통신하는 `p2p_map`은 파일만 있고 실행하지 않음. 키 파일도 없음. 실행하려면 사용자 동의를 따로 받음

```bash
journalctl -u everybot-image-server -n 50 --no-pager
sudo systemctl disable --now everybot-image-server   # 끄기
```

### 설정 바꾸기

```bash
sudo nano /etc/stcollector/config.toml
```

- 수집, 웹, 모니터, 인터넷 사용량: 시작할 때 설정을 읽으므로 재시작 필요
- 집계: 실행할 때마다 설정을 읽음

```bash
sudo systemctl restart stcollector stcollector-web stcollector-sysmon stcollector-netmon
```

- SmartThings 앱에서 RPi 상태 보기: `[web] hub_status_allow`에 허브 IP를 넣고 웹 재시작. 드라이버 설치는 [edge-driver/README.md](../edge-driver/README.md)
- `max_hold_s` 조정: `stcollector intervals --days 7`로 센서별 보고 간격을 측정한 뒤 `[rollup.max_hold_s]` 변경
- 과거 구간에도 적용: `stcollector rollup --full`
- 코드 갱신: [README: 코드 갱신](../README.md#1-코드-갱신) 절차. 설정, DB, 자격증명은 유지

## 장애 대응

- CLI 재로그인 절차: [README: CLI 로그인과 재로그인](../README.md#cli-로그인과-재로그인)

### 수집

| 증상 | 조치 |
|---|---|
| 경고나 로그에 `재인증 필요`, `auth_state = reauth_required` | CLI 재로그인 절차 진행. 경고 문구와 로그는 `stcollector auth`를 안내하지만 CLI 방식에서 이 명령은 안내문만 출력. OAuth 방식이면 `stcollector auth` 실행 |
| `SmartThings CLI 로그인 정보가 없습니다` | 자격증명 파일 없음. CLI 로그인 절차나 `deploy/migrate-cli-credentials.sh` 실행 |
| CLI를 실행하지 못함 | `sudo ./deploy/install.sh` 재실행, 설정의 `cli_path`가 `/opt/stcollector-cli/smartthings`인지 확인. 이 파일은 `stcollector` 계정으로만 실행 가능 |
| `stcollector check`는 되는데 서비스에서만 CLI가 실패 | 샌드박스 문제. check는 systemd 밖에서 동작. 현재 배포에서는 발생하지 않음. 먼저 `RestrictAddressFamilies`에 `AF_NETLINK`가 없는 점을 의심. 아래 절 참고 |
| CLI 호출 시간 초과 | 네트워크 확인, `cli_timeout_s`(기본 120초) 증가. 900MHz 1코어에서 1회 호출은 약 6초 |
| `위치 이력 N페이지 한도에 도달` | 오래 멈춘 뒤 밀린 이벤트가 많은 경우. 나머지는 다음 주기에 이어서 수신. 더 빨리 받으려면 `history_max_pages` 증가 |
| 이벤트 이력 API 403/404 | `mode = "auto"`면 상태 조회 방식으로 자동 전환. CLI 방식의 상태 조회는 `history_interval_s`보다 자주 읽지 않음 |
| `위치가 N개입니다` | 처음 실행인데 계정에 위치가 여러 개인 경우. `stcollector check` 출력에 나온 ID를 설정의 `location_id`에 입력. 이 오류가 나면 수집 서비스는 30초마다 재시작 |
| `위치가 N개라 지난번에 수집한 위치를 이어서 씁니다` (경고) | 계정에 위치가 늘었지만 수집은 계속됨. 설정에 `location_id`를 지정하면 경고가 사라짐 |
| `지난번에 수집한 위치(...)가 계정에 없습니다` | 수집하던 위치가 계정에서 사라져 멈춤. 다른 위치로 자동으로 바꾸지 않음. 수집할 위치를 확인해 `location_id` 지정 |
| `다른 수집기가 이미 실행 중입니다` | 수집기를 직접 실행했는데 서비스가 돌고 있거나, 수동 집계가 타이머와 겹친 경우. 집계에서도 같은 문구 출력. 잠시 뒤 재실행 |
| `stcollector check`의 종료 코드 | 2는 설정 오류, 3은 인증 필요, 4는 API 오류 |

### 샌드박스 안에서 CLI가 실패할 때

- 현재 배포: 샌드박스 안 CLI 정상 동작 확인. 아래는 CLI 교체 뒤 다시 실패할 때의 절차
- 아래 재정의 절차: RPi 미확인
- 원인 후보: `stcollector.service`의 `RestrictAddressFamilies`에 `AF_NETLINK` 없음. CLI가 네트워크 인터페이스를 조회하면 실패 가능

1. 시험용 재정의 파일 생성

   ```bash
   sudo systemctl edit stcollector
   ```

2. 다음 두 줄을 넣고 저장한 뒤 `sudo systemctl restart stcollector` 실행

   ```ini
   [Service]
   RestrictAddressFamilies=AF_NETLINK
   ```

3. 해결되면 같은 내용을 `deploy/systemd/stcollector.service`에 반영
4. 그래도 실패하면 재정의를 지우고 로그 확인

- 다른 서비스의 보안 설정 완화 금지

### 집계

| 증상 | 조치 |
|---|---|
| 차트가 비어 있음 | `systemctl list-timers stcollector-rollup.timer`로 타이머 활성 여부 확인. 수집 시작 후 첫 정시 2분 뒤부터 표시 |
| `집계 작업이 2시간 넘게 실행되지 않았습니다` | `journalctl -u stcollector-rollup -n 20 --no-pager` 확인. 메모리 제한(`MemoryMax=256M`)에 걸리면 수동으로 `stcollector rollup`을 1회 실행해 밀린 구간 처리 |

### 대시보드

| 증상 | 조치 |
|---|---|
| 웹서버가 시작되지 않음 | `journalctl -u stcollector-web -n 20 --no-pager` 확인. `비밀번호가 설정되지 않아`가 보이면 [대시보드 비밀번호](../README.md#3-대시보드-비밀번호) 단계 진행. 설정 오류는 자동 재시작되지 않으므로 수정 후 `sudo systemctl restart stcollector-web` 실행 |
| 접속이 안 됨 | `sudo ufw status`로 8080 허용 확인, 접속 기기가 같은 공유기에 연결돼 있는지 확인 |
| `허용되지 않은 네트워크입니다` | 접속 기기의 대역이 `allowed_networks`에 있어야 함 |
| 공유기 대역이 `192.168.0.x`에서 바뀜 | `ufw` 규칙, `config.toml`의 `allowed_networks`, `stcollector-web.service`의 `IPAddressAllow`를 함께 변경 |
| SmartThings 앱의 `RPi 상태`가 열림 | 앱의 `SmartThings 수집` 값 확인. `RPi 응답 없음`이면 RPi·웹 서비스·허브 IP 허용 확인, 그 밖이면 대시보드 상태 탭의 경고대로 조치. 판정 기준: [ARCHITECTURE: 허브 상태 경로](ARCHITECTURE.md#허브-상태-경로-hubstatus) |
| 허브 드라이버 로그에 `HTTP 404` | `config.toml`의 `[web] hub_status_allow`에 허브 IP가 있는지 확인 후 `sudo systemctl restart stcollector-web`. 허브 IP가 바뀌었으면 공유기 DHCP 예약부터 확인 |
| `실패가 많아 5분간 로그인이 막혔습니다` | 5분 뒤 재시도. 비밀번호를 잊었으면 `stcollector hash-password`로 해시를 새로 넣고 웹 재시작 |

### 하드웨어와 저장장치

| 증상 | 조치 |
|---|---|
| 전압 부족 경고 | `vcgencmd get_throttled` 확인, [POWER_TEST](POWER_TEST.md) 참고 |
| 디스크 부족 | 위 [디스크](#디스크) 명령으로 원인 확인. `sudo journalctl --vacuum-size=64M`로 로그 축소 또는 `retention_days` 축소 |
| DB 손상, microSD 고장, 보드 고장 | [MIGRATION](MIGRATION.md) 참고 |

### 자격증명 유출이 의심될 때

| 방식 | 조치 |
|---|---|
| CLI | `controller:stCli` 권한이라 **기기 제어까지 가능.** `sudo systemctl stop stcollector`로 수집 중지 후 SmartThings 계정 비밀번호 변경. `smartthings logout`이나 비밀번호 변경이 서버 쪽 토큰을 폐기하는지는 미확인이므로 이후 SmartThings 앱에서 기기 동작 이력 점검 |
| OAuth | `smartthings smartapps:delete`로 앱 삭제. 읽기 권한만 있었으므로 기기 제어는 불가능 |

## RPi 미확인 항목

- 기준: 2026-11-22 12:30 KST 읽기 점검: 0.2.0.r3, 서비스 4개 active, 수집 서비스는 2026-11-15 20:38 시작 뒤 재시작 0회, 보드는 2026-11-10 22:16부터 약 11.5일 연속 가동
- 확인된 항목
  - `install.sh`, `migrate-cli-credentials.sh` 실제 실행
  - 서비스 샌드박스 안 CLI 동작 (기기 25개, 수집 방식 `history`)
  - PC에서 `http://<RPi IP>:8080` 응답
  - 앱 기록 줄이기(R1) 재측정: 하루 약 1,700건에서 253건으로 감소 (2026-11-15, CLI 읽기로 셈)
  - CLI 토큰 자동 갱신 동작 확인(간접: 로그와 연속 수집). 액세스 토큰 만료(2026-11-11 00:06 KST) 뒤에도 2026-11-22까지 5분마다 측정값 저장, 2026-11-11 이후 수집 로그에 인증 오류 없음, RPi 재로그인 없음
  - 장시간 전압: `vcgencmd get_throttled` = `0x0` (900MHz, 1코어로 약 11.5일 운영, 부팅 뒤 전압 부족 기록 없음. 점검 순간 CPU 온도 56.9°C, 클럭 900MHz)
  - 디스크: 루트 29G 중 3.3G 사용(12%)

| 항목 | 확인 방법 |
|---|---|
| 리프레시 토큰 유효기간 (액세스 토큰 자동 갱신은 간접 확인) | [README 확인 절차](../README.md#확인되지-않은-사항-cli-토큰-자동-갱신) |
| 만료 시 재인증 출력 | 만료 뒤 `auth_state`와 `journalctl -u stcollector` |
| 스마트폰 로그인 | 같은 공유기에 연결된 스마트폰에서 `http://<RPi IP>:8080` 접속 |
| `smartthings logout` 동작 | 재로그인 때 확인 |
| SmartThings 앱의 수집 이상 열림 알림 | 수집 이상이 생겼을 때 앱 알림 확인 |
| 공기질 측정기(PV28-CW)의 이벤트가 실제 이력에 남는지, 공기질 탭 표시 | 공기질 기능 배포 뒤 대시보드 공기질 탭과 수집 로그 |
| 배터리 저장 (위치 이력에 없어 상태로 읽는 방식, 배포 전) | 배포 뒤 몇 분 안에 위 [수집 상태](#수집-상태)의 배터리 저장 확인 명령, 상태 탭 배터리 칸과 배터리 부족 경고 |
| CLI 자체 로그의 크기와 microSD 쓰기량 | 위 [디스크](#디스크) 명령 |
| 실제 데이터로 본 대시보드와 첫 집계, RPi 응답 속도 | M2~M4 완료 기준 ([PLAN §11](../PLAN.md#11-단계별-진행)) |
| DB 전체 건수 | 서비스 계정 권한이 필요해 2026-11-22 점검에서 읽지 못함. `sudo -u stcollector sqlite3`로 조회 |
| [MIGRATION](MIGRATION.md)의 복구 절차 | 복구 또는 M5 복원 시험 때 확인 |
