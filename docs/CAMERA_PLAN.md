# 집 안 홈캠 설계 (카메라 RPi)

- 작성: 2026-12-03. 상태: 설계만 있음, 코드 없음
- 범위: 새 Raspberry Pi 한 대(RPi 5로 가정)에 카메라 1대와 USB 마이크를 달아, 기존 대시보드의 "카메라" 탭에서 집 안에서만 영상과 소리를 본다
- 용어
  - **수집 RPi**: 지금 운영 중인 RPi 3 B+ (`192.168.0.17`, stcollector)
  - **카메라 RPi**: 새로 추가할 RPi 5
- 이 문서의 수치 중 "예상"은 실측 전 값이다. 구현 단계에서 카메라 RPi로 잰다

## 1. 사용자 결정 사항 (2026-12-03)

| 항목 | 결정 | 설계에 주는 영향 |
|---|---|---|
| 카메라 수 | **1대.** RPi 5의 MIPI 포트 2개 중 하나만 쓰고 하나는 비워 둠 | 스트림 하나, 인코딩 부하 절반. 두 번째 카메라는 [§9](#9-나중에-정할-것)에서 다룸 |
| 쓰임 | **반려동물·아이 보기.** 실내 한 공간을 넓게 봄 | 광각 렌즈, 밤에도 보려면 적외선(NoIR + IR 조명) 검토. 아이 영상이므로 저장·공유를 더 엄격하게 |
| 소리 | **필요.** USB 마이크를 따로 단다 | 영상과 소리를 함께 보내야 하므로 WebRTC 단계가 필요 ([§2](#2-영상-전달-방식-비교와-권장안)) |
| 녹화 | **움직임이 있을 때만** | 움직임 감지, 앞뒤 몇 초 포함한 클립, 보관 기간과 용량 한도, 저장 장치 |
| SmartThings 연동 | **안 함.** 움직임·소리 감지를 SmartThings 센서로 보내지 않음 | 카메라 RPi는 SmartThings와 아무 연결이 없음. Edge 드라이버 추가 없음 |
| 외부 공개 | 포트포워딩·클라우드·외부 중계 없음 (기존 원칙 유지) | 볼 수 있는 곳은 집 LAN뿐. 집 밖은 기존 원칙대로 필요할 때 공유기 VPN만 |

SmartThings 앱이나 Edge 드라이버로 영상을 보는 방식은 공식 지원이 없고 외부 공개 원칙과 부딪혀 제외했다.

## 2. 영상 전달 방식 비교와 권장안

### 2.1 비교

| 방식 | 지연 (LAN, 예상) | 소리 | 카메라 RPi 부하 | 브라우저 쪽 | 추가 소프트웨어 | 판단 |
|---|---|---|---|---|---|---|
| 정지 사진 자동 갱신 (1~5초마다 JPEG) | 1~5초 | 없음 | 가장 낮음 | `<img>` 갱신만 | 없음 | 움직임이 끊겨 보여 아이·반려동물 보기로는 부족. 대체 수단으로만 둠 |
| **MJPEG** (`multipart/x-mixed-replace`) | 0.2~0.5초 | 없음 | 낮음~중간 (JPEG 소프트웨어 인코딩) | `<img src>` 하나 | 없음 (picamera2만) | **1단계 권장.** 가장 단순하고 지연이 짧음. 대역폭은 크지만 LAN이면 충분 |
| HLS (H.264 조각 파일) | 6~20초 (LL-HLS 1~3초) | 있음 | 중간 (H.264 인코딩) | `<video>`, Safari 외에는 MSE 재생 코드 필요 | ffmpeg 등 | 지연이 길어 실시간 보기에 맞지 않음. 제외 |
| **WebRTC** (MediaMTX, go2rtc) | 0.3~1초 | 있음, 영상과 맞춤 | 중간 (H.264 + Opus 인코딩) | `RTCPeerConnection` 몇십 줄 | 중계 서버 실행 파일 1개 | **3단계 권장.** 소리를 영상과 함께 낮은 지연으로 보내는 현실적인 방법 |

### 2.2 H.264가 느리다는 말에 대하여

- 느린 것은 H.264 자체가 아니라 **HLS 전달 방식**이다
  - HLS는 2~6초짜리 조각 파일을 만들고, 플레이어는 조각을 2~3개 먼저 받아 둔다. 그래서 6~20초가 늦다
  - 키프레임 간격(GOP)만큼 첫 화면을 기다린다. 간격 2초면 최대 2초
  - B프레임과 인코더 미리 보기 버퍼는 프레임을 모았다가 내보낸다
- 같은 H.264라도 WebRTC는 조각을 만들지 않고 실시간으로 보내므로 1초 안쪽이다
- RPi 5에는 **H.264 하드웨어 인코더가 없다** (RPi 4까지는 있었음). CPU로 인코딩하므로 저지연 설정(B프레임 없음, `zerolatency`, 짧은 GOP)과 낮은 해상도가 필요하다

### 2.3 권장안

- **영상 기본: MJPEG**
  - 카메라 RPi가 JPEG를 한 번 만들어 보는 사람 모두에게 나눠 줌
  - 대시보드는 `<img src="http://<카메라 RPi>:8081/stream.mjpg?t=<토큰>">` 하나로 표시
  - 해상도 예: 1280×720, 10~15fps. 프레임당 약 60~100KB로 보는 사람 1명당 5~10Mbps (예상)
- **소리: WebRTC "소리 켜고 보기" (3단계)**
  - 소리를 들을 때만 WebRTC로 영상(H.264)과 소리(Opus)를 함께 받음. 맞춤(립싱크)이 보장됨
  - 평소에는 MJPEG만 써서 H.264 인코딩 부하가 없음. 누군가 소리를 켤 때만 인코딩 시작(MediaMTX `runOnDemand`)
  - MJPEG 영상 + 별도 소리 스트림(`<audio>`)은 둘이 맞지 않고 브라우저 버퍼로 1~3초 늦어 채택하지 않음
- **중계 서버는 MediaMTX를 1순위로 검토**
  - 단일 실행 파일, WHEP(HTTP 한 번으로 WebRTC 시작) 지원, 외부 인증 훅(`authMethod: http`)으로 우리 토큰 검사를 맡길 수 있음
  - go2rtc도 기능은 충분하지만 인증을 우리 토큰과 묶는 방법이 MediaMTX보다 덜 직접적
  - 어느 쪽이든 RTSP·RTMP·HLS·SRT·관리 API 같은 안 쓰는 기능은 끔

## 3. 대시보드 "카메라" 탭 구조

### 3.1 원칙

- 영상과 소리는 **브라우저가 카메라 RPi에서 직접** 받는다
- 수집 RPi는 영상을 **중계하지 않는다.** 900MHz·1코어라 MJPEG 한 줄기 중계도 부담이고, 전압 여유도 작다 ([POWER_TEST](POWER_TEST.md))
- 수집 RPi와 카메라 RPi는 **네트워크로 서로 통신하지 않는다.** 로그인 공유는 공유 비밀키로 만든 서명만으로 한다 (아래)

```mermaid
sequenceDiagram
    participant B as 브라우저 (집 LAN)
    participant S as 수집 RPi :8080
    participant C as 카메라 RPi :8081, :8889
    B->>S: 로그인 (기존 세션 쿠키)
    B->>S: GET /api/camera/token
    S-->>B: 짧은 토큰 (60초, HMAC 서명)
    B->>C: GET /stream.mjpg?t=토큰 (MJPEG, 계속 받음)
    B->>C: POST /cam/whep?t=토큰 (소리 켤 때만, WebRTC)
    Note over S,C: 두 RPi 사이 연결 없음. 같은 비밀키 파일만 공유
```

### 3.2 로그인 공유 방안 비교

| 방안 | 내용 | 판단 |
|---|---|---|
| **A. 서명 토큰 (권장)** | 수집 RPi가 로그인한 사용자에게 짧은 토큰을 발급, 카메라 RPi는 같은 비밀키로 서명과 만료만 검사 | 로그인 한 번, 두 RPi 사이 통신 없음, 표준 라이브러리 `hmac`로 구현 가능 |
| B. 카메라 RPi에 따로 로그인 | 같은 비밀번호 해시를 카메라 RPi에도 둠 | 로그인 두 번, 쿠키가 주소별이라 화면 안에서 매끄럽지 않음 |
| C. 쿠키 공유 | 두 RPi를 같은 호스트 이름 아래에 둠 | 쿠키는 포트를 구분하지 않고 호스트만 구분하므로 IP가 다르면 공유 불가. 역방향 프록시가 필요해 수집 RPi가 중계하게 됨. 제외 |

### 3.3 토큰 (방안 A)

- 형식: `base64url(내용).base64url(HMAC-SHA256(비밀키, 내용))`
  - 내용: 만료 시각(정수 초), 용도(`view` 또는 `audio`), 임의값 16바이트
- 유효 시간: **60초.** 연결을 시작할 때만 검사하고, 이미 열린 MJPEG 스트림은 끊지 않음
- 스트림 최대 길이: 30분. 넘으면 카메라 RPi가 끊고, 화면이 새 토큰을 받아 다시 연결 (탭을 열어 두고 잊는 경우 대비)
- 시각 차이 허용: ±30초. 두 RPi 모두 NTP 동기화 필요
- 비밀키
  - 32바이트 임의값 파일 하나. 카메라 RPi 설치 스크립트가 만들고, 사용자가 터미널에서 수집 RPi의 `/etc/stcollector/`로 복사 (Claude는 내용을 읽지 않음)
  - 권한: 각 RPi에서 `root:<서비스 계정>`, 640
  - 바꾸면 발급된 토큰이 모두 무효. 대시보드 비밀번호와는 별개
- 토큰이 URL에 들어가므로
  - 카메라 RPi 웹은 접속 로그를 남기지 않음 (수집 RPi 웹과 같음)
  - 60초 뒤 쓸모없음. 탈취돼도 같은 LAN 대역과 60초 안이라는 조건이 겹쳐야 함
- 수집 RPi 쪽 추가 API: `GET /api/camera/token?use=view|audio`
  - 로그인 필수, `Sec-Fetch-Site: same-origin` 검사, `Cache-Control: no-store`
  - 설정 `[camera]`가 없으면 404, 탭도 숨김

### 3.4 수집 RPi 웹에서 바꿀 것

- 설정 `[camera]`: `base_url`(예: `http://192.168.0.18:8081`), `whep_url`, `secret_file`
- CSP: 지금은 `img-src 'self'; connect-src 'self'`. **설정한 카메라 주소 하나만** 더함
  - `img-src 'self' http://<카메라>:8081` (MJPEG)
  - `connect-src 'self' http://<카메라>:8081 http://<카메라>:8889` (상태 JSON, WHEP)
  - 인터넷 주소, CDN은 계속 금지
- `Referrer-Policy: same-origin` 유지. 카메라로 가는 요청에 대시보드 경로가 실리지 않음
- 카메라 탭 화면
  - 영상 1개, "소리 켜기" 버튼, 해상도 작게/크게, 카메라 RPi 상태(온도, 녹화 중 여부, 디스크), 최근 녹화 목록
  - 탭을 떠나거나 화면이 숨겨지면(`visibilitychange`) 스트림을 닫음. 모바일 데이터·배터리와 카메라 RPi 부하 절약
  - 카메라 RPi가 꺼져 있으면 "카메라에 연결할 수 없음"만 표시. 수집 RPi는 카메라 상태를 따로 확인하지 않음
- 수집 RPi의 `ufw`, `IPAddressAllow`는 바꾸지 않음. 수집 RPi는 카메라 RPi로 나가는 연결도 만들지 않음

### 3.5 카메라 RPi가 받는 요청

| 포트 | 서비스 | 경로 | 검사 |
|---|---|---|---|
| 8081/tcp | `homecam-web` | `/stream.mjpg`, `/snapshot.jpg`, `/api/status`, `/api/clips`, `/clips/<이름>` | 접속 대역, 토큰. CORS는 대시보드 출처 하나만 (`Access-Control-Allow-Origin: http://192.168.0.17:8080`) |
| 8889/tcp | MediaMTX (3단계) | WHEP 신호 | 접속 대역, 인증 훅이 `homecam-web`의 `127.0.0.1` 전용 경로로 토큰 검사. `webrtcAllowOrigin`은 대시보드 출처 하나 |
| 8189/udp | MediaMTX (3단계) | WebRTC 미디어 | 접속 대역. STUN·TURN 서버 없음 (LAN 안의 직접 연결만) |
| 22/tcp | SSH | — | 키 로그인, 집 LAN 대역 |

## 4. 하드웨어

| 항목 | 권장 | 이유 |
|---|---|---|
| 본체 | Raspberry Pi 5, RAM 4GB | 4코어 2.4GHz로 소프트웨어 인코딩 여유. 8GB는 필요 없음 |
| 전원 | **공식 27W USB-C 전원(5.1V 5A)** | 5A가 아닌 어댑터면 USB 포트 전체 전류가 600mA로 제한되어 USB 마이크·SSD가 불안정할 수 있음. 수집 RPi의 전압 부족 경험이 있으므로 정품 권장. 케이블 일체형이라 케이블 변수가 없음 |
| 방열 | 공식 Active Cooler (팬 + 방열판) | 연속 인코딩 시 방열판만으로는 스로틀링 가능. 팬 소음이 아이 방에서 거슬리면 케이스 일체형 수동 방열로 바꾸고 온도 실측 |
| 카메라 | Camera Module 3 **Wide** (120°) | 한 대로 방 전체를 봐야 함. 자동 초점, HDR |
| 밤 보기 (선택) | Camera Module 3 Wide **NoIR** + 850nm IR 조명 | 불 끈 방에서 아이·반려동물을 보려면 필요. IR 조명은 따로 전원을 주고 RPi 5V에서 끌어 쓰지 않음. 낮에는 색이 붉게 보이는 단점 |
| 카메라 케이블 | RPi 5용 22핀(미니) ↔ 15핀 변환 케이블, 필요한 길이 | RPi 5 카메라 포트는 이전 모델과 크기가 다름. 길이는 보통 1m 이내로 둠 |
| 마이크 | USB 마이크 (UAC 표준, 드라이버 불필요) | RPi 5에는 마이크 입력이 없음. 무지향성, 소형. 실내 소리 크기를 실측해 이득 조정 |
| 저장 | OS는 microSD(고내구성), 녹화는 **M.2 HAT+ NVMe SSD** 또는 USB SSD | 녹화 쓰기가 SD 수명을 깎지 않게 분리. 용량 128~256GB면 충분 ([§5.3](#53-녹화-움직임이-있을-때만)) |
| 네트워크 | 유선 이더넷, 공유기에서 고정 IP | MJPEG 대역폭과 안정성. 수집 RPi와 같은 방식 |
| 설치 | 아이·반려동물 손이 닿지 않는 높이, 케이블 고정 | 감전·삼킴 위험과 케이블 뽑힘 방지 |

## 5. 소프트웨어

### 5.1 OS

- Raspberry Pi OS Lite 64-bit (화면 없음). 수집 RPi와 같은 세대(Debian 13 기반)
- 순수 Debian이 아니라 Raspberry Pi OS여야 함: `libcamera`, `rpicam-apps`, `python3-picamera2`가 Raspberry Pi 저장소에서 옴
- 기본 보안은 수집 RPi와 같게: SSH 키 로그인만, `ufw` 기본 거부, `unattended-upgrades`, 시간대 `Asia/Seoul`, NTP, journald 용량 제한
- Bluetooth·Wi-Fi 끔. 5A 정품 전원이므로 클럭·코어 제한은 두지 않고, `vcgencmd get_throttled`가 `0x0`인지 시험 기간에 확인

### 5.2 카메라 소프트웨어

| 용도 | 도구 | 비고 |
|---|---|---|
| 설치 직후 점검 | `rpicam-hello --list-cameras`, `rpicam-still` | 카메라 인식, 초점, 화각 확인 |
| 상시 MJPEG, 움직임 감지, 녹화 | **picamera2** (Python, apt `python3-picamera2`) | 한 프로세스가 카메라를 붙잡고 큰 화면(main, 720p)과 작은 화면(lores, 320×240)을 동시에 받음. 큰 화면은 JPEG로 스트림·녹화, 작은 화면은 움직임 비교 |
| 소리 | ALSA (`arecord` 또는 picamera2의 오디오 출력) | USB 마이크는 `/dev/snd/*` |
| WebRTC (3단계) | MediaMTX 단일 실행 파일 | picamera2 프로세스가 필요할 때만 H.264 + Opus를 로컬(`127.0.0.1`)로 넘김. 넘기는 방법(RTSP 로컬 발행 또는 MediaMTX의 `rpiCamera` 소스)은 구현 때 하나로 정함. 카메라는 한 프로세스만 열 수 있으므로 `rpiCamera` 소스를 쓰면 MJPEG도 MediaMTX에서 받아야 해 구조가 바뀜 → 1순위는 picamera2가 카메라를 갖는 방식 |

### 5.3 녹화 (움직임이 있을 때만)

- 감지: lores 화면의 앞뒤 프레임 밝기 차이 평균이 기준값을 넘으면 움직임. 기준값과 감지 영역(창문·TV 제외)은 설정으로
- 클립
  - 움직임 시작 5초 전부터 끝난 뒤 10초까지. 최대 길이 5분
  - 영상: 1단계는 스트림용 JPEG 프레임을 그대로 묶어 저장(추가 인코딩 없음). 용량이 크면 H.264(소프트웨어, 720p, 저프레임)로 바꾸는 것을 실측 후 결정
  - 소리: 같은 시간대를 Opus로 따로 저장해 재생 때 함께 틂
- 보관: 7일 지나면 자동 삭제, 그리고 디스크 사용 한도(예: 80%)를 넘으면 오래된 것부터 삭제
- 재생: 카메라 탭의 녹화 목록에서 카메라 RPi가 직접 제공. 수집 RPi DB에는 클립 목록조차 넣지 않음
- 아이 영상이므로
  - 녹화 파일은 카메라 RPi의 녹화 디스크에만 둠. 수집 RPi 백업(M5), PC, 클라우드로 복사하지 않음
  - 대시보드에서 클립 삭제 가능(로그인, `Origin` 검사, 기존 쓰기 API와 같은 보호)
  - 사생활 모드(선택, 4단계): 대시보드에서 일정 시간 카메라·마이크를 멈춤

### 5.4 서비스 계정과 파일 위치

- 계정: `homecam` (로그인 불가). 그룹 `video`(카메라), `audio`(마이크)
- 코드 `/opt/homecam` (root, 읽기만), 설정 `/etc/homecam/config.toml`, 비밀키 `/etc/homecam/token.key` (root:homecam, 640)
- 녹화 `/var/lib/homecam/clips` (homecam, 폴더 700). 녹화 디스크를 이 위치에 마운트
- MediaMTX `/opt/homecam-mediamtx/mediamtx` (root:homecam, 750), 설정 `/etc/homecam/mediamtx.yml`

### 5.5 systemd 보안 설정

수집 RPi의 `stcollector-web.service`를 기준으로 하고, 카메라·소리 장치만 열어 준다.

| 설정 | `homecam` (카메라·웹) | `homecam-mediamtx` (3단계) |
|---|---|---|
| `User`, `Group` | `homecam` | `homecam` |
| `ProtectSystem=strict`, `ProtectHome=true`, `PrivateTmp=true`, `NoNewPrivileges=true` | 적용 | 적용 |
| `ReadWritePaths` | `/var/lib/homecam` | 없음 |
| `IPAddressDeny=any`, `IPAddressAllow=192.168.0.0/24 127.0.0.0/8 ::1` | 적용 | 적용 |
| `RestrictAddressFamilies` | `AF_INET AF_INET6 AF_UNIX AF_NETLINK` (libcamera의 장치 감지에 netlink 필요 여부 실측) | `AF_INET AF_INET6 AF_UNIX` |
| `DevicePolicy=closed` + `DeviceAllow` | `/dev/video*`, `/dev/media*`, `/dev/v4l-subdev*`, `/dev/dma_heap/*`, `/dev/snd/*` (실제 필요한 것만 남기도록 실측) | 없음 |
| `PrivateDevices` | 쓰지 않음 (카메라 장치 필요) | `true` |
| `MemoryDenyWriteExecute` | `true`로 시작, libcamera·picamera2가 실패하면 이 서비스에만 `false` (사유 기록) | `true` 시험 (Go 실행 파일은 보통 동작) |
| `ProtectKernel*`, `ProtectControlGroups`, `ProtectClock`, `RestrictNamespaces`, `RestrictRealtime`, `RestrictSUIDSGID`, `LockPersonality`, `SystemCallArchitectures=native` | 적용 | 적용 |
| 자원 | `MemoryMax`, `CPUQuota` 실측 후 지정 | 같음 |

- `IPAddressAllow`를 LAN으로 묶는 것이 "영상·소리를 밖으로 내보내지 않기"의 OS 수준 장치다. 코드에 버그가 있어도 카메라 서비스는 인터넷으로 연결을 열 수 없다
- 인터넷이 필요한 것은 OS 업데이트(apt)뿐이고 카메라 서비스와 별개 프로세스다
- `ufw`: 집 LAN 대역에서 22, 8081 (3단계부터 8889/tcp, 8189/udp)만 허용

## 6. 단계별 구현 순서

| 단계 | 내용 | 완료 기준 |
|---|---|---|
| **C0 준비** | 부품 구매, OS 설치, 기본 보안, 고정 IP, 카메라·마이크 인식 확인(`rpicam-hello`, `arecord -l`), 전원·온도 시험 1시간 | 카메라 화면 1장 촬영, 마이크 녹음 1개, `get_throttled` = `0x0` |
| **C1 MJPEG** | `homecam` 서비스(picamera2, 표준 라이브러리 HTTP 서버), 토큰 검사, 수집 RPi에 토큰 API·`[camera]` 설정·CSP·카메라 탭 | 스마트폰과 PC에서 로그인 한 번으로 영상 보기, 지연 1초 미만, 수집 RPi CPU 변화 없음(상태 탭) |
| **C2 움직임 녹화** | 움직임 감지, 클립 저장(영상), 보관 정리, 녹화 목록·재생·삭제 | 하루 운영 뒤 클립 목록과 디스크 사용량 확인, 7일 정리 동작 |
| **C3 소리** | USB 마이크, 클립에 소리 추가, MediaMTX WHEP "소리 켜고 보기" | 소리와 영상이 맞게 들림, 지연 1초 안팎, 소리를 끄면 H.264 인코딩 중지 확인 |
| **C4 다듬기 (선택)** | 사생활 모드, 감지 영역 설정 화면, 밤 보기(NoIR + IR), 소리 크기 감지 표시 | — |

- 순서 이유: 영상 보기만으로도 쓸모가 있고, 소리(WebRTC)는 추가 실행 파일과 인코딩 부하가 따르므로 마지막에 붙인다
- 각 단계의 RPi 작업(설치, 서비스 시작, 수집 RPi 배포)은 기존처럼 사용자 동의 후에 하고, sudo는 사용자가 터미널에서 입력
- 수집 RPi 쪽 변경(토큰 API, 카메라 탭)은 기존 버전 규칙(`0.2.0.rN`)으로 배포

## 7. CLAUDE.md 규칙 개정안 (승인 전, 아직 반영 안 함)

RPi 한 대를 전제한 규칙만 고친다. 기기 제어 금지, 비밀값, RPi 변경 동의, 테스트 픽스처 규칙은 그대로 두고 두 RPi 모두에 적용한다.

### 7.1 데이터 경로

현행:
> **데이터 경로는 SmartThings와 RPi 둘뿐이다.** Home Assistant, 클라우드 DB, Google Drive, 외부 대시보드, CDN을 넣지 않는다.

개정안:
> **데이터는 SmartThings, 수집 RPi(192.168.0.17), 카메라 RPi 셋 밖으로 나가지 않는다.** Home Assistant, 클라우드 DB, Google Drive, 외부 대시보드, CDN, 클라우드 카메라 서비스를 넣지 않는다.
> - 센서 데이터 경로는 SmartThings ↔ 수집 RPi뿐이다. 카메라 RPi는 SmartThings와 연결하지 않는다.
> - **영상과 소리는 카메라 RPi 안에서만 만들고 저장하며, 집 LAN의 브라우저로만 보낸다.** 수집 RPi, PC, 백업, 클라우드로 복사하지 않는다. 카메라 서비스는 systemd `IPAddressAllow`로 LAN과 localhost만 허용하고, WebRTC에 STUN·TURN 서버를 두지 않는다.
> - **두 RPi는 네트워크로 서로 통신하지 않는다.** 로그인 공유는 같은 비밀키 파일로 만든 짧은 서명 토큰으로만 한다. 수집 RPi는 영상을 중계하지 않는다.
> - (기존 공유기 UPnP 읽기 예외는 수집 RPi에 그대로 둔다.)

### 7.2 들어오는 연결

현행:
> **RPi로 들어오는 연결은 LAN 안의 SSH와 대시보드뿐이다.** 웹훅, 포트포워딩, 외부 공개를 만들지 않는다.

개정안:
> **RPi로 들어오는 연결은 집 LAN 안에서만 받는다.** 웹훅, 포트포워딩, 외부 공개를 만들지 않는다.
> - 수집 RPi: SSH(22), 대시보드(8080)
> - 카메라 RPi: SSH(22), 카메라 웹(8081), WebRTC 신호(8889/tcp)와 미디어(8189/udp)

### 7.3 Python과 의존성

현행:
> **Python은 3.11+ 표준 라이브러리만 쓴다.** Python 외의 실행 의존성은 SmartThings CLI 하나뿐이다. 대시보드는 외부 자원을 불러오지 않는다.

개정안:
> **수집 RPi의 Python은 3.11+ 표준 라이브러리만 쓴다.** Python 외의 실행 의존성은 SmartThings CLI 하나뿐이다.
> **카메라 RPi는 Raspberry Pi OS 저장소의 apt 패키지만 추가로 허용한다:** `python3-picamera2`(와 그 의존성 `libcamera`), `rpicam-apps`, `alsa-utils`, 필요하면 `ffmpeg`. pip·npm·컨테이너는 쓰지 않는다. apt 밖의 실행 파일은 MediaMTX 하나만, 버전을 고정하고 공개 체크섬을 확인해 설치한다. 카메라 RPi의 자체 코드도 위 패키지 외에는 표준 라이브러리만 쓴다.
> **대시보드는 인터넷 자원을 불러오지 않는다.** 예외는 설정한 카메라 RPi 주소 하나(LAN)이며, CSP에 그 주소의 영상(`img-src`)과 신호(`connect-src`)만 더한다.

### 7.4 그 밖에 고칠 곳

- 첫 문단: "Raspberry Pi 3 B+ 한 대의 SQLite" → 수집 RPi와 카메라 RPi 두 대를 소개하는 문장으로
- 코드 지도: 카메라 RPi 코드 폴더(예: `homecam/`) 한 줄 추가
- RPi 환경: 카메라 RPi 접속 주소, OS, 전원(5A 정품, 클럭 제한 없음), 코드·녹화 위치 추가. 전압 시험 중 접속 자제 규칙은 수집 RPi에만 해당한다고 표시
- 테스트 픽스처: "실제 기기 이름, 방 이름, 위치 ID" 뒤에 "실제 사진·영상·소리" 추가
- 버전: 카메라 코드도 같은 저장소라면 버전 규칙을 따로 둘지 정해야 함 ([§9](#9-나중에-정할-것))

## 8. 위협과 대응 (카메라 추가분)

| 위협 | 대응 | 한계 |
|---|---|---|
| 집 밖에서 영상 보기 | 포트포워딩 없음, `ufw`, 서비스 `IPAddressAllow` | 운영 설정에 의존 |
| 카메라 RPi가 영상을 밖으로 보냄 (버그·침해) | 카메라 서비스의 나가는 IP를 LAN으로 제한, STUN·TURN 없음 | root 권한까지 침해되면 막지 못함 |
| 같은 LAN의 다른 기기가 영상 보기 | 토큰(60초, 서명), 접속 대역, CORS는 대시보드 출처만 | HTTP라 LAN 안에서 영상이 암호화되지 않음. 같은 LAN에서 패킷을 엿보면 볼 수 있음. 필요하면 자체 서명 HTTPS (수집 RPi와 함께 결정) |
| 비밀키 유출 | 파일 640, 두 곳에만 둠 | 유출되면 토큰을 만들 수 있음. 바꾸면 즉시 무효 |
| 녹화 파일 유출 | 녹화 디스크는 카메라 RPi에만, 복사 금지, 7일 삭제 | 디스크를 떼어 가면 읽을 수 있음. 디스크 암호화는 C4에서 검토 |
| 수집 RPi 과부하 | 영상 중계 없음, 토큰 발급만 (요청당 HMAC 1회) | — |

## 9. 나중에 정할 것

- 카메라 RPi IP와 호스트 이름
- 카메라 코드를 이 저장소에 둘지(예: `homecam/`), 버전을 stcollector와 따로 매길지
- 밤 보기(NoIR + IR 조명) 여부. 낮 색감과 맞바꿈
- 두 번째 카메라: 비어 있는 MIPI 포트에 달면 MJPEG 스트림 하나 추가로 충분. 소리 켜고 보기는 한 번에 카메라 하나만
- 집 안 HTTPS(자체 서명) 적용 여부. 수집 RPi와 같이 정해야 쿠키·혼합 콘텐츠 문제가 없음
- 녹화 형식 최종안 (JPEG 묶음 대 H.264), C2 실측 후
