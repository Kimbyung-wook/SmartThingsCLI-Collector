# 집 안 홈캠 설계 (카메라 RPi)

- 작성: 2026-12-03. 상태: 설계만 있음, 코드 없음
- 범위: 새 Raspberry Pi 3 B+ 한 대에 카메라 1대와 USB 마이크를 달아, 기존 대시보드의 "카메라" 탭에서 집 안에서만 영상과 소리를 본다
- 용어
  - **수집 RPi**: 지금 운영 중인 RPi 3 B+ (`192.168.0.17`, stcollector)
  - **카메라 RPi**: 새로 추가할 RPi 3 B+. 수집 RPi와 같은 기종이지만 별도 보드, 별도 전원
- 이 문서의 수치 중 "예상"은 실측 전 값이다. 구현 단계에서 카메라 RPi로 잰다

## 1. 사용자 결정 사항 (2026-12-03)

| 항목 | 결정 | 설계에 주는 영향 |
|---|---|---|
| 보드 | **Raspberry Pi 3 B+ 새 보드** (수집 RPi와 같은 기종) | 카메라 포트 1개, H.264 하드웨어 인코더 있음(최대 1080p30), 4코어 1.4GHz, RAM 1GB, USB 2.0 |
| 카메라 수 | **1대** | 스트림 하나, 하드웨어 인코딩 한 번 |
| 쓰임 | **반려동물·아이 보기.** 실내 한 공간을 넓게 봄 | 광각 렌즈, 밤에도 보려면 적외선(NoIR + IR 조명) 검토. 아이 영상이므로 저장·공유를 더 엄격하게 |
| 영상 전달 | **처음부터 WebRTC** (H.264 + Opus) | MediaMTX 실행 파일 1개 추가. MJPEG 스트림은 두지 않고 정지 사진만 |
| 인코더 | **하드웨어 인코더를 최대한 활용** | H.264는 하드웨어로 한 번만 인코딩하고 실시간 보기·녹화·여러 시청자가 그 결과를 복사해 씀 |
| 소리 | **필요.** USB 마이크를 따로 단다 | 3 B+에는 마이크 입력이 없음. 소리는 Opus로 CPU 인코딩 |
| 녹화 | **움직임이 있을 때만** | 움직임 감지, 앞뒤 몇 초 포함한 클립, 보관 기간과 용량 한도, USB SSD |
| SmartThings 연동 | **안 함.** 움직임·소리 감지를 SmartThings 센서로 보내지 않음 | 카메라 RPi는 SmartThings와 아무 연결이 없음. Edge 드라이버 추가 없음 |
| 외부 공개 | 포트포워딩·클라우드·외부 중계 없음 (기존 원칙 유지) | 볼 수 있는 곳은 집 LAN뿐. 집 밖은 기존 원칙대로 필요할 때 공유기 VPN만 |

SmartThings 앱이나 Edge 드라이버로 영상을 보는 방식은 공식 지원이 없고 외부 공개 원칙과 부딪혀 제외했다.

### 1.1 권장안으로 정해 둔 것 (바꿀 수 있음)

| 항목 | 권장안 | 다시 볼 때 |
|---|---|---|
| 운영 클럭 | 제한 없이 시작하고 C0 전원 시험 뒤 결정 | 전압 부족이 나오면 클럭만 단계적으로 낮춤. `maxcpus=1`은 쓰지 않는 것이 원칙 |
| 카메라 모듈 | Camera Module 3 **Wide** (일반) | 밤 보기가 필요하면 NoIR로 ([§9](#9-나중에-정할-것)) |
| iPhone 재생 | 녹화 클립의 Opus 재생 여부를 C2에서 실측 | 안 되면 녹화 쪽만 AAC로 한 번 더 인코딩 |
| 코드 위치와 버전 | 이 저장소의 `homecam/`, 버전은 stcollector와 따로 | 규칙은 [§7.4](#74-그-밖에-고칠-곳) |

## 2. 영상 전달 방식 비교와 권장안

### 2.1 비교

| 방식 | 지연 (LAN, 예상) | 소리 | 카메라 RPi 부하 (3 B+) | 브라우저 쪽 | 추가 소프트웨어 | 판단 |
|---|---|---|---|---|---|---|
| 정지 사진 자동 갱신 (1~5초마다 JPEG) | 1~5초 | 없음 | 가장 낮음 | `<img>` 갱신만 | 없음 | 움직임이 끊겨 아이·반려동물 보기로는 부족. **WebRTC가 안 될 때의 대체 화면**으로만 둠 |
| MJPEG (`multipart/x-mixed-replace`) | 0.2~0.5초 | 없음 | 낮음 (하드웨어 JPEG 가능) | `<img src>` 하나 | 없음 | 단순하지만 소리가 없고 대역폭이 H.264의 5~10배. 소리가 필요해 채택하지 않음 |
| HLS (H.264 조각 파일) | 6~20초 (LL-HLS 1~3초) | 있음 | 낮음 (하드웨어 H.264) | `<video>`, Safari 외에는 MSE 재생 코드 필요 | 패키저 | 지연이 길어 실시간 보기에 맞지 않음. 제외 |
| **WebRTC** (MediaMTX) | 0.3~0.8초 | 있음, 영상과 맞춤 | 낮음~중간 (하드웨어 H.264 + CPU Opus·암호화) | `RTCPeerConnection` 몇십 줄 | MediaMTX 실행 파일 1개 | **채택.** 영상과 소리를 함께 낮은 지연으로 보냄 |

### 2.2 H.264가 느리다는 말에 대하여

- 느린 것은 H.264 자체가 아니라 **HLS 전달 방식**이다
  - HLS는 2~6초짜리 조각 파일을 만들고, 플레이어는 조각을 2~3개 먼저 받아 둔다. 그래서 6~20초가 늦다
  - 키프레임 간격(GOP)만큼 첫 화면을 기다린다. 간격 2초면 최대 2초
  - B프레임과 인코더 미리 보기 버퍼는 프레임을 모았다가 내보낸다
- 같은 H.264라도 WebRTC는 조각을 만들지 않고 실시간으로 보내므로 1초 안쪽이다
- 3 B+의 하드웨어 인코더(V4L2 M2M)는 B프레임을 만들지 않아 지연에 유리하다. 키프레임 간격은 1초로, 헤더(SPS/PPS)는 키프레임마다 반복해 중간에 접속한 브라우저도 바로 화면을 받게 한다

### 2.3 권장안

- **영상과 소리: WebRTC (WHEP)**
  - 대시보드는 `<video muted autoplay playsinline>`로 시작. "소리 켜기" 버튼은 음소거만 푼다(브라우저 자동재생 정책). 소리 트랙은 늘 함께 받으므로 모드 전환이 없음
  - 해상도 1280×720, 25~30fps, 2~3Mbps. 보는 사람 1명당 약 2~3Mbps (예상)
  - 여러 명이 봐도 MediaMTX가 같은 H.264를 복사만 하므로 인코딩이 늘지 않음
- **WebRTC가 실패할 때:** 정지 사진 `/snapshot.jpg`를 몇 초마다 갱신해 대신 보여 줌 (소리 없음 표시)
- **중계 서버: MediaMTX**
  - 단일 실행 파일, WHEP 지원, 외부 인증 훅(`authMethod: http`)으로 우리 토큰 검사를 맡길 수 있음
  - go2rtc도 기능은 충분하지만 인증을 우리 토큰과 묶는 방법이 MediaMTX보다 덜 직접적
  - RTMP·HLS·SRT·관리 API·metrics·playback 같은 안 쓰는 기능은 끔. RTSP는 `127.0.0.1`에서 로컬 발행용으로만 받음

## 3. 대시보드 "카메라" 탭 구조

### 3.1 원칙

- 영상과 소리는 **브라우저가 카메라 RPi에서 직접** 받는다
- 수집 RPi는 영상을 **중계하지 않는다.** 900MHz·1코어라 중계는 부담이고, 전압 여유도 작다 ([POWER_TEST](POWER_TEST.md))
- 수집 RPi와 카메라 RPi는 **네트워크로 서로 통신하지 않는다.** 로그인 공유는 공유 비밀키로 만든 서명만으로 한다 (아래)

```mermaid
sequenceDiagram
    participant B as 브라우저 (집 LAN)
    participant S as 수집 RPi :8080
    participant C as 카메라 RPi :8081, :8889
    B->>S: 로그인 (기존 세션 쿠키)
    B->>S: GET /api/camera/token
    S-->>B: 짧은 토큰 (60초, HMAC 서명)
    B->>C: POST :8889 WHEP (토큰 포함, SDP 교환)
    C-->>B: WebRTC 영상 H.264 + 소리 Opus (8189/udp)
    B->>C: GET :8081 상태, 녹화 목록, 정지 사진 (토큰 포함)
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
  - 내용: 만료 시각(정수 초), 용도(`view`, `clips`), 임의값 16바이트
- 유효 시간: **60초.** 연결을 시작할 때만 검사하고, 이미 열린 WebRTC 연결은 끊지 않음
- 연결 최대 길이: 30분. 넘으면 화면이 새 토큰을 받아 다시 연결 (탭을 열어 두고 잊는 경우 대비)
- 시각 차이 허용: ±30초. 두 RPi 모두 NTP 동기화 필요
- 전달 위치
  - WHEP: `Authorization: Bearer <토큰>` 헤더. MediaMTX가 인증 훅으로 넘김
  - 카메라 웹(8081): 쿼리 `?t=<토큰>`. `<img>`, `<video src>`는 헤더를 붙일 수 없기 때문
- 비밀키
  - 32바이트 임의값 파일 하나. 카메라 RPi 설치 스크립트가 만들고, 사용자가 터미널에서 수집 RPi의 `/etc/stcollector/`로 복사 (Claude는 내용을 읽지 않음)
  - 권한: 각 RPi에서 `root:<서비스 계정>`, 640
  - 바꾸면 발급된 토큰이 모두 무효. 대시보드 비밀번호와는 별개
- 토큰이 URL에 들어가는 경우가 있으므로
  - 카메라 웹과 MediaMTX는 접속 로그를 남기지 않음 (수집 RPi 웹과 같음)
  - 60초 뒤 쓸모없음. 탈취돼도 같은 LAN 대역과 60초 안이라는 조건이 겹쳐야 함
- 수집 RPi 쪽 추가 API: `GET /api/camera/token?use=view|clips`
  - 로그인 필수, `Sec-Fetch-Site: same-origin` 검사, `Cache-Control: no-store`
  - 설정 `[camera]`가 없으면 404, 탭도 숨김

### 3.4 수집 RPi 웹에서 바꿀 것

- 설정 `[camera]`: `base_url`(예: `http://192.168.0.18:8081`), `whep_url`(예: `http://192.168.0.18:8889/cam/whep`), `secret_file`
- CSP: 지금은 `img-src 'self'; connect-src 'self'`. **설정한 카메라 주소만** 더함
  - `connect-src 'self' http://<카메라>:8081 http://<카메라>:8889` (상태 JSON, 녹화 목록, WHEP)
  - `img-src 'self' http://<카메라>:8081` (정지 사진, 녹화 썸네일)
  - `media-src http://<카메라>:8081` (녹화 재생). WebRTC로 받은 영상은 `srcObject`라 별도 지정 불필요
  - 인터넷 주소, CDN은 계속 금지
- `Referrer-Policy: same-origin` 유지. 카메라로 가는 요청에 대시보드 경로가 실리지 않음
- HTTPS가 없어도 됨: 브라우저는 영상을 받기만 하고 카메라·마이크 권한(`getUserMedia`)을 쓰지 않으므로 HTTP에서도 `RTCPeerConnection`이 동작
- 카메라 탭 화면
  - 영상 1개, "소리 켜기" 버튼, 카메라 RPi 상태(CPU 온도, 전압 부족 여부, 녹화 중 여부, 디스크), 최근 녹화 목록
  - 탭을 떠나거나 화면이 숨겨지면(`visibilitychange`) 연결을 닫음. 모바일 데이터·배터리와 카메라 RPi 부하 절약
  - 카메라 RPi가 꺼져 있으면 "카메라에 연결할 수 없음"만 표시. 수집 RPi는 카메라 상태를 따로 확인하지 않음
- 수집 RPi의 `ufw`, `IPAddressAllow`는 바꾸지 않음. 수집 RPi는 카메라 RPi로 나가는 연결도 만들지 않음

### 3.5 카메라 RPi가 받는 요청

| 포트 | 서비스 | 경로·용도 | 검사 |
|---|---|---|---|
| 8081/tcp | `homecam-web` | `/snapshot.jpg`, `/api/status`, `/api/clips`, `/clips/<이름>` | 접속 대역, 토큰. CORS는 대시보드 출처 하나만 (`Access-Control-Allow-Origin: http://192.168.0.17:8080`) |
| 8889/tcp | `homecam-mediamtx` | WHEP 신호 | 접속 대역, 인증 훅이 `homecam-web`의 `127.0.0.1` 전용 경로로 토큰 검사. `webrtcAllowOrigin`은 대시보드 출처 하나 |
| 8189/udp | `homecam-mediamtx` | WebRTC 미디어 | 접속 대역. STUN·TURN 서버 없음, 후보 주소는 `eth0`만 |
| 8554/tcp | `homecam-mediamtx` | RTSP, 카메라 프로세스의 로컬 발행 | `127.0.0.1`에만 열림. LAN에 열지 않음 |
| 22/tcp | SSH | — | 키 로그인, 집 LAN 대역 |

## 4. 하드웨어

| 항목 | 권장 | 이유 |
|---|---|---|
| 본체 | Raspberry Pi 3 B+ (새 보드) | 사용자 결정. H.264 하드웨어 인코더가 있어 영상 인코딩을 CPU에서 덜어냄 |
| 전원 | **공식 5.1V 2.5A 어댑터** (micro-USB, 케이블 일체형) | 수집 RPi의 전압 부족은 어댑터·케이블 문제였음. 정품 일체형으로 케이블 변수를 없애고 C0에서 따로 검증 |
| 운영 클럭 | 제한 없이 시작 | C0에서 카메라·WebRTC·녹화를 함께 1시간 돌리고 `vcgencmd get_throttled` 확인. 전압 부족이 나오면 `arm_freq`만 단계적으로 낮춤. `maxcpus=1`은 Opus·움직임 감지·암호화를 감당하기 빠듯해 쓰지 않는 것이 원칙 |
| 방열 | 방열판 + 소형 팬 | 3 B+는 60°C부터 1.2GHz로 낮춤. 연속 운영이므로 온도를 함께 기록 |
| 카메라 | Camera Module 3 **Wide** (120°) | 한 대로 방 전체를 봐야 함. 자동 초점, HDR. 3 B+의 표준 15핀 케이블 그대로 연결 (변환 케이블 불필요) |
| 밤 보기 (선택) | Camera Module 3 Wide **NoIR** + 850nm IR 조명 | 불 끈 방에서 보려면 필요. IR 조명은 따로 전원을 주고 RPi 5V에서 끌어 쓰지 않음. 낮에는 색이 붉게 보이는 단점 |
| 마이크 | USB 마이크 (UAC 표준, 드라이버 불필요) | 3 B+에는 마이크 입력이 없음. 무지향성, 소형. 실내 소리 크기를 실측해 이득 조정 |
| 저장 | OS는 microSD(고내구성), 녹화와 링 버퍼는 **USB SSD 64~128GB** | 녹화 쓰기가 SD 수명을 깎지 않게 분리. USB 2.0이지만 약 2.5Mbps 기록이면 충분 |
| 네트워크 | 유선 이더넷, 공유기에서 고정 IP | 3 B+의 이더넷은 USB 2.0을 나눠 써 약 300Mbps. 시청자 몇 명과 녹화에 충분 |
| 설치 | 아이·반려동물 손이 닿지 않는 높이, 케이블 고정 | 감전·삼킴 위험과 케이블 뽑힘 방지 |

- 전원 주의: USB 마이크와 SSD가 3 B+의 USB 전류를 함께 씀. 정품 2.5A로도 SSD가 전압 부족을 일으키면 전원 공급형 USB 허브나 자체 전원 SSD 케이스로 바꿈 (C0 시험 항목)
- 녹화 용량 (예상): 720p 2.5Mbps면 약 1.1GB/시간. 하루 움직임 2시간이면 7일에 약 16GB, 링 버퍼(수 분)를 더해도 64GB로 충분

## 5. 소프트웨어

### 5.1 OS

- Raspberry Pi OS Lite 64-bit (화면 없음). 수집 RPi와 같은 세대(Debian 13 기반)
- 순수 Debian이 아니라 Raspberry Pi OS여야 함: `libcamera`, `rpicam-apps`, `python3-picamera2`가 Raspberry Pi 저장소에서 옴
- 기본 보안은 수집 RPi와 같게: SSH 키 로그인만, `ufw` 기본 거부, `unattended-upgrades`, 시간대 `Asia/Seoul`, NTP, journald 용량 제한
- Bluetooth·Wi-Fi 끔 (`dtoverlay=disable-bt`, `dtoverlay=disable-wifi`). 전원 여유와 공격면을 줄임
- 카메라용 연속 메모리(CMA)가 부족하면 `config.txt`에서 늘림. 필요 여부는 C0에서 확인

### 5.2 영상·소리 흐름 (하드웨어 인코더 최대 활용)

```
카메라 ─ picamera2 (homecam 한 프로세스가 카메라를 엶)
   ├─ 큰 화면 1280×720 → 하드웨어 H.264 인코딩 1번
   │     (V4L2 M2M, B프레임 없음, 키프레임 1초, SPS/PPS 반복, 2~3Mbps)
   │     └─ ffmpeg: 영상은 다시 인코딩하지 않고 복사 + USB 마이크 소리 → Opus
   │           ├─ MediaMTX(127.0.0.1:8554)로 발행 → WebRTC로 브라우저에 전달 (시청자 수만큼 복사만)
   │           └─ 10초 조각 파일로 계속 저장 (링 버퍼, USB SSD)
   └─ 작은 화면 320×240 → 움직임 감지 (CPU, 앞뒤 프레임 밝기 차이)
           └─ 움직임이 있으면 앞뒤 조각을 녹화 폴더로 옮김
```

- **H.264 인코딩은 하드웨어로 한 번만 한다.** 실시간 보기, 녹화, 여러 시청자가 모두 그 결과를 복사해 쓴다
- CPU가 하는 일: Opus 인코딩(모노 48kHz, 약 32kbps), 움직임 비교, WebRTC 암호화(시청자마다), 조각 파일 쓰기. 4코어 1.4GHz에서 합계 40% 미만 예상 (실측 필요)
- 정지 사진(`/snapshot.jpg`)은 요청이 올 때만 만듦. 가능하면 하드웨어 JPEG 인코더를 쓰고, 안 되면 작은 화면을 CPU로 인코딩
- 검토 후 뺀 방식
  - MediaMTX `rpiCamera` 소스: MediaMTX가 카메라와 하드웨어 인코더를 직접 써 가장 단순하지만, 마이크 입력이 없고 움직임 감지를 하려면 영상을 다시 디코딩해야 함
  - `rpicam-vid` + 움직임 후처리 단계: 앞뒤 구간을 포함한 녹화 로직을 따로 짜야 하고 소리와 묶기 어려움
  - 소리만 별도 스트림(`<audio>`): 영상과 맞지 않고 브라우저 버퍼로 1~3초 늦음

### 5.3 녹화 (움직임이 있을 때만)

- 감지: 작은 화면의 앞뒤 프레임 밝기 차이 평균이 기준값을 넘으면 움직임. 기준값과 감지 영역(창문·TV 제외)은 설정으로
- 클립
  - 링 버퍼의 10초 조각(H.264 + Opus, MP4)을 그대로 옮김. **다시 인코딩하지 않음**
  - 움직임 시작 앞 조각 1개 이상(5~15초)부터 끝난 뒤 10초까지. 최대 길이 5분
  - 링 버퍼는 최근 몇 분만 유지하고 나머지는 바로 지움
- 보관: 7일 지나면 자동 삭제, 그리고 디스크 사용 한도(예: 80%)를 넘으면 오래된 것부터 삭제
- 재생: 카메라 탭의 녹화 목록에서 카메라 RPi가 직접 제공 (`<video src>`). 수집 RPi DB에는 클립 목록조차 넣지 않음
- iPhone Safari에서 Opus가 든 MP4를 재생하지 못하면, 녹화 조각만 소리를 AAC로 한 번 더 인코딩 (영상은 그대로 복사)
- 아이 영상이므로
  - 녹화 파일은 카메라 RPi의 USB SSD에만 둠. 수집 RPi 백업(M5), PC, 클라우드로 복사하지 않음
  - 대시보드에서 클립 삭제 가능(로그인, `Origin` 검사, 기존 쓰기 API와 같은 보호)
  - 사생활 모드(선택, C3): 대시보드에서 일정 시간 카메라·마이크를 멈춤

### 5.4 서비스와 계정, 파일 위치

- 계정: `homecam` (로그인 불가). 그룹 `video`(카메라, 인코더), `audio`(마이크)
- 서비스
  - `homecam`: picamera2, ffmpeg 하위 프로세스, 움직임 감지, 녹화 정리
  - `homecam-web`: 표준 라이브러리 HTTP 서버. 정지 사진, 상태, 녹화 목록·재생·삭제, MediaMTX 인증 훅(`127.0.0.1` 전용)
  - `homecam-mediamtx`: WebRTC 전달
- 코드 `/opt/homecam` (root, 읽기만), 설정 `/etc/homecam/config.toml`, 비밀키 `/etc/homecam/token.key` (root:homecam, 640)
- 녹화 `/var/lib/homecam/clips`, 링 버퍼 `/var/lib/homecam/ring` (homecam, 폴더 700). USB SSD를 `/var/lib/homecam`에 마운트
- MediaMTX `/opt/homecam-mediamtx/mediamtx` (root:homecam, 750), 설정 `/etc/homecam/mediamtx.yml`

### 5.5 systemd 보안 설정

수집 RPi의 `stcollector-web.service`를 기준으로 하고, 카메라·인코더·소리 장치만 열어 준다.

| 설정 | `homecam` (카메라·인코딩) | `homecam-web` | `homecam-mediamtx` |
|---|---|---|---|
| `User`, `Group` | `homecam` | `homecam` | `homecam` |
| `ProtectSystem=strict`, `ProtectHome=true`, `PrivateTmp=true`, `NoNewPrivileges=true` | 적용 | 적용 | 적용 |
| `ReadWritePaths` | `/var/lib/homecam` | `/var/lib/homecam/clips` (삭제용) | 없음 |
| `IPAddressDeny=any` + `IPAddressAllow` | `127.0.0.0/8 ::1` (로컬 발행만) | `192.168.0.0/24 127.0.0.0/8 ::1` | `192.168.0.0/24 127.0.0.0/8 ::1` |
| `RestrictAddressFamilies` | `AF_INET AF_INET6 AF_UNIX AF_NETLINK` (libcamera 장치 감지에 netlink 필요 여부 실측) | `AF_INET AF_INET6 AF_UNIX` | `AF_INET AF_INET6 AF_UNIX` |
| `DevicePolicy=closed` + `DeviceAllow` | 카메라 `/dev/video*`·`/dev/media*`·`/dev/v4l-subdev*`, 하드웨어 인코더 `/dev/video11` 계열, `/dev/dma_heap/*`, 소리 `/dev/snd/*` (필요한 것만 남기도록 실측) | `PrivateDevices=true` | `PrivateDevices=true` |
| `MemoryDenyWriteExecute` | `true`로 시작, libcamera·picamera2·ffmpeg가 실패하면 이 서비스에만 `false` (사유 기록) | `true` | `true` 시험 |
| `ProtectKernel*`, `ProtectControlGroups`, `ProtectClock`, `RestrictNamespaces`, `RestrictRealtime`, `RestrictSUIDSGID`, `LockPersonality`, `SystemCallArchitectures=native` | 적용 | 적용 | 적용 |
| 자원 | `MemoryMax`, `CPUQuota` 실측 후 지정 | 같음 | 같음 |

- `IPAddressAllow`가 "영상·소리를 밖으로 내보내지 않기"의 OS 수준 장치다. 카메라를 여는 `homecam`은 localhost밖에 못 쓰고, LAN으로 내보내는 두 서비스도 인터넷으로는 연결을 열 수 없다
- 인터넷이 필요한 것은 OS 업데이트(apt)뿐이고 카메라 서비스와 별개 프로세스다
- `ufw`: 집 LAN 대역에서 22, 8081, 8889/tcp, 8189/udp만 허용. 8554는 열지 않음

## 6. 단계별 구현 순서

| 단계 | 내용 | 완료 기준 |
|---|---|---|
| **C0 준비·전원 시험** | 부품 구매, OS 설치, 기본 보안, 고정 IP, 카메라·인코더·마이크 인식 확인(`rpicam-hello --list-cameras`, `rpicam-vid --codec h264`, `arecord -l`), 카메라+인코딩+SSD+마이크를 함께 1시간 돌리는 전원·온도 시험 | 하드웨어 H.264 영상 1개, 마이크 녹음 1개, `get_throttled` = `0x0`, CPU 온도 기록. 결과로 운영 클럭 결정 |
| **C1 WebRTC 영상+소리** | `homecam`(picamera2 → 하드웨어 H.264 → ffmpeg → MediaMTX), `homecam-web`(정지 사진, 상태, 인증 훅), `homecam-mediamtx`. 수집 RPi에 토큰 API·`[camera]` 설정·CSP·카메라 탭 | 스마트폰과 PC에서 로그인 한 번으로 영상과 소리, 지연 1초 미만, 소리와 영상이 맞음, 시청자 2명일 때 카메라 RPi CPU·온도, 수집 RPi CPU 변화 없음(상태 탭) |
| **C2 움직임 녹화** | 링 버퍼 조각, 움직임 감지, 클립 이동, 보관 정리, 녹화 목록·재생·삭제 | 하루 운영 뒤 클립 목록과 디스크 사용량 확인, 7일 정리 동작, iPhone에서 클립 재생 확인(안 되면 AAC 전환) |
| **C3 다듬기 (선택)** | 사생활 모드, 감지 영역 설정 화면, 밤 보기(NoIR + IR), 소리 크기 감지 표시 | — |

- 순서 이유: 영상과 소리를 보는 것이 핵심이고, 녹화는 같은 H.264·Opus 흐름에 조각 저장을 붙이는 일이라 그 뒤에 둔다
- 각 단계의 RPi 작업(설치, 서비스 시작, 수집 RPi 배포)은 기존처럼 사용자 동의 후에 하고, sudo는 사용자가 터미널에서 입력
- 수집 RPi 쪽 변경(토큰 API, 카메라 탭)은 기존 버전 규칙(`0.2.0.rN`)으로 배포. 카메라 RPi 코드는 별도 버전 ([§7.4](#74-그-밖에-고칠-곳))

### 6.1 실측 전이라 확인할 것

| 항목 | 확인 단계 | 안 되면 |
|---|---|---|
| picamera2 하드웨어 H.264를 ffmpeg로 넘길 때 소리와 영상이 맞는지 (타임스탬프) | C1 | 영상 타임스탬프를 picamera2가 넘기는 방식으로 바꾸거나 소리 지연 보정값 설정 |
| 3 B+에서 720p30 하드웨어 인코딩과 Opus·WebRTC를 함께 돌릴 때 CPU·온도·전압 | C0, C1 | 25fps나 낮은 비트레이트로 낮춤 |
| 시청자 2명일 때 부하와 이더넷 여유 | C1 | 시청자 수 제한 |
| Opus가 든 MP4 클립의 iPhone Safari 재생 | C2 | 녹화 조각만 AAC 인코딩 |
| libcamera·ffmpeg가 `MemoryDenyWriteExecute=true`, `AF_NETLINK` 없이 동작하는지 | C1 | `homecam`에만 완화하고 사유 기록 |
| USB SSD + 마이크를 단 상태의 전압 | C0 | 전원 공급형 USB 허브나 자체 전원 SSD 케이스 |
| 카메라용 CMA 메모리 | C0 | `config.txt`에서 늘림 |

## 7. CLAUDE.md 규칙 개정안 (승인 전, 아직 반영 안 함)

RPi 한 대를 전제한 규칙만 고친다. 기기 제어 금지, 비밀값, RPi 변경 동의 규칙은 그대로 두고 두 RPi 모두에 적용한다.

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
> - 카메라 RPi: SSH(22), 카메라 웹(8081), WebRTC 신호(8889/tcp)와 미디어(8189/udp). RTSP(8554)는 `127.0.0.1`에서만

### 7.3 Python과 의존성, 대시보드 외부 자원

현행:
> **Python은 3.11+ 표준 라이브러리만 쓴다.** Python 외의 실행 의존성은 SmartThings CLI 하나뿐이다. 대시보드는 외부 자원을 불러오지 않는다.

개정안:
> **수집 RPi의 Python은 3.11+ 표준 라이브러리만 쓴다.** Python 외의 실행 의존성은 SmartThings CLI 하나뿐이다.
> **카메라 RPi는 Raspberry Pi OS 저장소의 apt 패키지만 추가로 허용한다:** `python3-picamera2`(의존성 `libcamera`, `python3-numpy` 포함), `ffmpeg`, `alsa-utils`, `rpicam-apps`(점검용). pip·npm·컨테이너는 쓰지 않는다. apt 밖의 실행 파일은 MediaMTX 하나만, 버전을 고정하고 공개 체크섬을 확인해 설치한다. 카메라 RPi의 자체 코드도 위 패키지 외에는 표준 라이브러리만 쓴다.
> **대시보드는 인터넷 자원을 불러오지 않는다.** 예외는 설정한 카메라 RPi 주소 하나(LAN)이며, CSP에 그 주소의 신호·상태(`connect-src`), 정지 사진(`img-src`), 녹화 재생(`media-src`)만 더한다.

### 7.4 그 밖에 고칠 곳

- 첫 문단: "Raspberry Pi 3 B+ 한 대의 SQLite" → 수집 RPi와 카메라 RPi(같은 기종 3 B+) 두 대를 소개하는 문장으로
- 코드 지도: `homecam/` 한 줄 추가
- RPi 환경
  - 카메라 RPi 접속 주소, OS, 코드·녹화 위치 추가
  - "카메라 RPi는 수집 RPi와 같은 기종이지만 전원과 클럭 설정은 따로 시험해 정한다" 추가
  - 900MHz·1코어, 전압 시험 중 접속 자제 규칙은 수집 RPi에만 해당한다고 표시
- 테스트 픽스처: "실제 기기 이름, 방 이름, 위치 ID" 뒤에 "실제 사진·영상·소리" 추가
- 버전: 카메라 코드는 `homecam/__init__.py`에 stcollector와 별개 버전을 두고, 카메라 RPi에 배포할 때만 올린다. 시험판·확정판·태그 형식은 stcollector와 같은 규칙에 접두어만 달리한다(예: 태그 `homecam-v0.1.0`)

## 8. 위협과 대응 (카메라 추가분)

| 위협 | 대응 | 한계 |
|---|---|---|
| 집 밖에서 영상 보기 | 포트포워딩 없음, `ufw`, 서비스 `IPAddressAllow` | 운영 설정에 의존 |
| 카메라 RPi가 영상을 밖으로 보냄 (버그·침해) | 카메라를 여는 서비스는 localhost만, 전달 서비스는 LAN만. STUN·TURN 없음 | root 권한까지 침해되면 막지 못함 |
| 같은 LAN의 다른 기기가 영상 보기 | 토큰(60초, 서명), 접속 대역, CORS·`webrtcAllowOrigin`은 대시보드 출처만 | WebRTC 미디어는 DTLS-SRTP로 암호화되지만 신호(WHEP)와 녹화 재생은 HTTP라 LAN에서 엿볼 수 있음. 필요하면 자체 서명 HTTPS (수집 RPi와 함께 결정) |
| 비밀키 유출 | 파일 640, 두 곳에만 둠 | 유출되면 토큰을 만들 수 있음. 바꾸면 즉시 무효 |
| 녹화 파일 유출 | 녹화는 카메라 RPi의 USB SSD에만, 복사 금지, 7일 삭제 | SSD를 떼어 가면 읽을 수 있음. 디스크 암호화는 C3에서 검토 |
| 수집 RPi 과부하 | 영상 중계 없음, 토큰 발급만 (요청당 HMAC 1회) | — |
| 카메라 RPi 전압 부족으로 SD 손상 | 정품 전원, C0 시험, 녹화는 SSD로 분리 | 시험한 어댑터·케이블에만 유효 |

## 9. 나중에 정할 것

- 카메라 RPi IP와 호스트 이름
- 밤 보기(NoIR + IR 조명) 여부. 낮 색감과 맞바꿈
- 운영 클럭 최종값 (C0 결과)
- 녹화 소리 코덱 최종안 (C2 iPhone 재생 결과)
- 집 안 HTTPS(자체 서명) 적용 여부. 수집 RPi와 같이 정해야 쿠키·혼합 콘텐츠 문제가 없음
- 시청자 수 제한이 필요한지 (C1 부하 결과)
