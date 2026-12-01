# 식물 광량 (DLI)

대시보드 식물 탭은 조도 센서의 lux 값을 광합성 광량(PPFD)으로 환산하고, 하루 동안 적분한 값(DLI, mol·m⁻²·d⁻¹)을 식물의 목표 범위와 비교한다. 코드는 `stcollector/plants.py`, API는 `stcollector/web/api.py`의 `plants_info`, `plant_dli`, `plant_write`다.

## 계산

1. 시간별 평균 조도
   - 집계가 끝난 시간: `rollup_hour`의 시간 가중 평균(`avg`)과 `coverage`
   - 집계 전 시간(마지막 집계 뒤 ~ 지금): `readings`를 집계와 같은 방식(`iter_segments`, `aggregate_hours`, 조도 `max_hold_s`)으로 계산
2. 낮과 밤
   - 낮(일출~일몰)은 햇빛 계수, 밤은 사용자가 고른 조명 계수로 환산
   - 한 시간이 일출·일몰에 걸치면 낮과 밤 비율로 나눔
   - 일출·일몰: 설정 `[plants] latitude`, `longitude`로 표준 라이브러리 `math`만 써서 계산 (위키백과 "Sunrise equation", 오차 수 분). SmartThings 위치 조회는 쓰지 않음 (CLI 호출을 늘리지 않기 위해)
   - 좌표가 없으면 KST 6~18시를 낮으로 봄
   - 백야·극야: 하루 전체를 낮 또는 밤으로 봄
3. DLI = Σ(시간 평균 lux × 계수 × 그 시간 길이) / 10⁶ (µmol → mol)
4. 빈 구간
   - 데이터가 없는 시간은 0으로 채우지 않고 빼며, 그날의 `coverage`(데이터가 있던 시간 / 24시간)를 함께 보여 줌
   - `coverage` 80% 미만인 날은 막대를 흐리게 그리고, 7일 평균과 판정에서 뺌
5. 7일 평균과 판정
   - 어제까지 7일 중 `coverage` 80% 이상인 날이 3일 이상이면 평균을 냄
   - 하한 미만 "부족", 상한 초과 "과다", 그 사이 "충분"
6. 오늘 예상치
   - 지금까지의 값 + 남은 시간에 대해 지난 7일 같은 시각(KST 시)의 평균
   - 같은 시각의 평균이 하나라도 없으면 예상치를 내지 않음
7. 낮(햇빛)·밤(조명) 비율: 7일 평균에 들어간 날들의 낮 mol 합과 밤 mol 합의 비율

## 환산 계수

lux는 사람 눈의 감도로 가중한 값이라, 같은 lux라도 광원의 스펙트럼에 따라 PPFD가 다르다. 그래서 광원별 계수를 쓴다.

| 광원 | 계수 (µmol·m⁻²·s⁻¹ / lux) | 근거 |
|---|---|---|
| 햇빛 (낮) | 0.0185 | Apogee Instruments 환산표: 햇빛 PPFD 1 = 약 54 lux. AGi32 문서의 주광 평균 18.3/klx와도 맞음 |
| 주광색 LED (5000~6500K) | 0.0146 | AGi32 문서 표, 백색 LED 5000K 14.6/klx |
| 주백색·백색 LED (약 4000K) | 0.0143 | AGi32 문서 표, 백색 LED 4000K 14.3/klx |
| 전구색 LED (2700~3000K) | 0.0171 | AGi32 문서 표, 백색 LED 3000K 17.1/klx (2700K는 18.1) |
| 풀스펙트럼 식물등 (백색 계열) | 0.0160 | **추정**. 제품마다 스펙트럼이 달라 공개 표가 없음. 백색 LED 값 사이로 둠 |
| 형광등 (주광색) | 0.0135 | Apogee Instruments 환산표, cool white fluorescent 약 74 lux = 1 |

- 출처
  - Apogee Instruments, "Conversion - PPFD to Lux": https://www.apogeeinstruments.com/conversion-ppfd-to-lux/
  - AGi32 문서, "Photosynthetic Photon Flux Density (PPFD) Concepts": https://docs.agi32.com/AGi32/Content/adding_calculation_points/PPFD_Concepts.htm
- 다른 자료와의 차이: Bridgelux COB LED 자료로 계산하면 3000~5000K에서 약 0.0132~0.0137로, AGi32 값보다 5~8% 낮음. 백색 LED 계수는 ±10% 정도 오차가 있다고 봄
- 정확히 맞추려면 PAR 측정기로 한 번 재서 계수를 보정해야 함. 지금은 화면에서 계수를 고칠 수 없고, 고치려면 `LIGHT_SOURCES`를 바꿈

### 낮에 조명이 섞일 때의 오차

낮에는 햇빛과 조명이 섞이지만 센서는 합친 lux만 준다. 그래서 낮 전체에 햇빛 계수를 쓴다.

- 낮에 켠 조명 몫은 과대 계산됨. 주광색 LED라면 (0.0185 − 0.0146) / 0.0146 ≈ 27%, 전구색 LED라면 약 8%
- 햇빛이 대부분인 낮에는 오차가 작고, 낮에 조명만 켜 둔 실내(창이 없는 곳)에서는 오차가 커짐
- 화면의 낮·밤 비율은 "햇빛"과 "조명"을 나눈 값이 아니라 "일출~일몰"과 "그 밖"을 나눈 값

## 식물 프리셋 (목표 DLI)

모든 값이 **추정**이다. DLI "요구량"은 품종, 온도, 생육 목적에 따라 달라 공식 기준표가 없다. 미시간 주립대(Runkle)는 DLI 요구량이라는 단일 값은 없고 목표는 주관적이며 상황에 따라 다르다고 설명한다. 아래 값은 일반 범주와 재배 안내를 바탕으로 정했다.

| 종류 | 목표 (mol·m⁻²·d⁻¹) | 바탕 |
|---|---|---|
| 튤립: 개화 전 (싹~꽃봉오리) | 6~15 | 촉성 재배 안내는 튤립이 낮은 광량으로도 개화까지 자란다고 설명. 꽃대가 웃자라지 않게 중간 범주(6~12) 이상으로 둠 |
| 튤립: 개화 중 | 4~12 | 꽃이 핀 뒤에는 광량보다 낮은 온도가 꽃을 오래 가게 함. 낮은 범주부터 허용 |
| 튤립: 개화 후 (구근 비대) | 12~25 | 다음 해 꽃을 위해 잎이 시들 때까지 광합성으로 구근을 키우는 시기. 높은 범주(12~18) 이상 |
| 히아신스·수선화 | 4~12 | Purdue 표가 촉성 구근(히아신스, 수선화, 튤립)을 함께 다룸. 튤립 개화 중과 같은 범위 |
| 관엽식물 (그늘에 강한 종류) | 4~10 | 낮은~중간 범주 |
| 호접란 | 4~10 | 낮은~중간 범주. 직사광에 잎이 타기 쉬움 |
| 라벤더·타임 같은 허브 | 12~25 | 높은 범주 이상 |
| 제라늄·페튜니아 | 10~25 | 온실 꽃 작물의 흔한 최소 목표 10~12 이상 |
| 토마토 | 14~30 | 열매채소. 높은~매우 높은 범주 |

- 범주: Purdue HO-238은 작물을 낮음(3~6), 중간(6~12), 높음(12~18), 매우 높음(18 이상)으로 나누고, 많은 꽃 작물의 마무리 단계 최소값으로 10~12를 권함
- 출처
  - Purdue Extension HO-238, "Measuring Daily Light Integral in a Greenhouse": https://ag.purdue.edu/department/hla/extension/extension-publications-library/ext-pubs/ho-238-w.html
  - Michigan State University Floriculture, "Daily light integral defined": https://www.canr.msu.edu/resources/daily_light_integral_defined
  - Johnny's Selected Seeds, "Forcing Tulip Bulbs": https://www.johnnyseeds.com/growers-library/flowers/tulips/forcing-tulip-bulbs.html
- 튤립 행 값은 Purdue 표의 막대에서 숫자를 읽지 못해 확인하지 못함. 원문 PDF로 확인되면 이 표와 `PRESETS`를 고침
- 화면에서는 프리셋 값을 그대로 쓰면 "추정값", 고친 값이면 "직접 입력"으로 표시

### 튤립 생육 단계

- 단계는 사용자가 식물 설정에서 고름 (개화 전, 개화 중, 개화 후 구근 비대). 단계를 바꾸면 목표 범위가 그 단계의 값으로 바뀜
- 날짜로 자동 전환하지 않음. 개화 시기는 품종과 실내 온도에 따라 달라, 틀린 날짜로 바뀌는 것보다 직접 고르는 편이 정확
- 막대 그래프의 목표 띠는 지금 단계의 범위 하나만 그림. 단계를 바꾸면 지난 날짜도 새 범위로 판정

## 식물 설정 저장

- 위치: 수집 DB 옆 `plants/plants.db` (RPi에서는 `/var/lib/stcollector/plants/plants.db`)
- 쓰는 쪽: 웹 서비스뿐. 수집 DB(`sensors.db`)는 웹에서 계속 읽기 전용(`mode=ro`) 연결로만 읽음
- 항목: 이름, 종류(프리셋 또는 직접 입력), 생육 단계, 목표 하한·상한, 조도 센서, 조명 종류, 참고용 와트와 개수
  - 와트와 개수는 계산에 쓰지 않음. 같은 lux라도 거리와 각도에 따라 달라 와트로는 광량을 알 수 없어서
- 최대 20개
- 백업: 이 파일은 작고 화면에서 다시 입력할 수 있음. 자동 백업(M5)을 만들 때 함께 넣음

## 쓰기 API의 보호

- 경로: `POST /api/plants/save`, `POST /api/plants/delete`. 그 밖의 POST는 404
- 로그인 세션 필수 (401)
- `Origin` 필수, 요청 `Host`와 같아야 함 (403). 로그인 폼은 `Origin`이 없어도 받지만, 이 경로는 없으면 거부
- `Sec-Fetch-Site`가 오면 `same-origin`이어야 함 (403)
- `Content-Type: application/json`만 받음 (415). 다른 사이트의 HTML 폼은 JSON을 보낼 수 없고, `fetch`로 보내려면 CORS 사전 요청이 필요한데 이 서버는 CORS를 허용하지 않음
- 본문 4096바이트까지 (413)
- 값 검사: `plants.validate()`. 종류·단계·조명은 정해진 키만, 센서는 지금 있는 조도 센서 ID만, 숫자는 범위 검사, 이름은 제어 문자 제거와 40자 제한
- SQL은 자리표시자(`?`)만 사용
