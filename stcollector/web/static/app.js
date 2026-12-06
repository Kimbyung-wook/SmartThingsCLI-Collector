/* 대시보드 화면. API 응답의 이름은 신뢰하지 않고 항상 textContent 로 넣는다. */
(function () {
  'use strict';
  const H = 36e5, KST = 9 * H;
  const { fmt, color, rampColor } = Charts;
  const $ = id => document.getElementById(id);
  const view = $('view');

  function h(tag, props) {
    const el = document.createElement(tag);
    for (const k in props || {}) {
      const v = props[k];
      if (v == null) continue;
      if (k === 'class') el.className = v;
      else if (k === 'text') el.textContent = v;
      else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
      else el.setAttribute(k, v);
    }
    for (let i = 2; i < arguments.length; i++) {
      const c = arguments[i];
      if (c == null || c === false) continue;
      (Array.isArray(c) ? c : [c]).forEach(x => { if (x != null && x !== false) el.append(x); });
    }
    return el;
  }

  // ---- 시각 (항상 KST) ----------------------------------------------------------
  const kst = t => new Date(t + KST);
  const pad = n => String(n).padStart(2, '0');
  const md = t => { const d = kst(t); return (d.getUTCMonth() + 1) + '/' + d.getUTCDate(); };
  const hh = t => kst(t).getUTCHours();
  const hm = t => pad(kst(t).getUTCHours()) + ':' + pad(kst(t).getUTCMinutes());
  const stamp = t => (t == null ? '—' : pad(kst(t).getUTCMonth() + 1) + '/' + pad(kst(t).getUTCDate()) + ' ' + hm(t));
  function ago(t) {
    if (t == null) return '—';
    const m = Math.max(0, Math.round((Date.now() - t) / 6e4));
    if (m < 1) return '방금';
    if (m < 60) return m + '분 전';
    if (m < 1440) return Math.floor(m / 60) + '시간 전';
    return Math.floor(m / 1440) + '일 전';
  }
  function bucketX(t, grain) {
    if (grain === 'hour') return hh(t) + '시';
    if (grain === 'month') return (kst(t).getUTCMonth() + 1) + '월';
    return md(t);
  }
  /* 끄는 차트의 시간 눈금: 자정은 날짜, 그 밖은 시각 */
  function hourTick(t) { return midnight(t) ? md(t) : hh(t) + '시'; }
  function minuteTick(t) { return midnight(t) ? md(t) : hm(t); }
  function bucketTip(t, grain) {
    if (grain === 'hour') return md(t) + ' ' + hh(t) + '시';
    if (grain === 'week') return md(t) + ' 시작 주';
    if (grain === 'month') { const d = kst(t); return d.getUTCFullYear() + '년 ' + (d.getUTCMonth() + 1) + '월'; }
    return md(t);
  }

  // ---- API ----------------------------------------------------------------------
  async function api(path, params) {
    const q = new URLSearchParams(params || {}).toString();
    const res = await fetch(path + (q ? '?' + q : ''), { credentials: 'same-origin' });
    if (res.status === 401) { location.href = '/login'; throw new Error('login'); }
    if (!res.ok) throw new Error('HTTP ' + res.status);
    return res.json();
  }

  // ---- 공용 조각 ------------------------------------------------------------------
  const S = { tab: 'summary', metric: 'temperature', period: '24h', room: 'all', luxRoom: null, luxScope: 'all', luxPeriod: 'month',
    occRoom: null, occPeriod: 'month', plugPeriod: 'month', sysPeriod: '24h', airPeriod: '24h', netPeriod: '24h',
    plant: null, plantDays: '30', plantEdit: null };
  const TABS = [['summary', '요약'], ['trend', '추세'], ['air', '공기질'], ['lux', '조도 분포'], ['plant', '식물'], ['occ', '재실'], ['plug', '플러그'], ['net', '인터넷'], ['status', '상태']];
  const METRICS = [['temperature', '온도'], ['humidity', '습도'], ['illuminance', '조도'], ['dewpoint', '이슬점']];
  const PERIODS = [['24h', '24시간 · 시간별'], ['month', '1개월 · 일별'], ['year', '1년 · 주별']];
  let meta = null;

  // 요약 탭 구성. 브라우저별로 저장한다 (서버에는 쓰지 않음).
  const SUMMARY_BLOCKS = [['rooms', '방별 현재값'], ['temperature', '온도 차트'], ['humidity', '습도 차트'],
    ['illuminance', '조도 차트'], ['state', '방별 상태 표']];
  const LAYOUT_KEY = 'summaryLayout';
  const defaultLayout = () => SUMMARY_BLOCKS.map(([id]) => ({ id, on: true }));
  function loadLayout() {
    let saved = null;
    try { saved = JSON.parse(localStorage.getItem(LAYOUT_KEY)); } catch (e) { /* 저장 불가 또는 손상 */ }
    const known = new Set(SUMMARY_BLOCKS.map(b => b[0])), seen = new Set(), out = [];
    (Array.isArray(saved) ? saved : []).forEach(x => {
      if (x && known.has(x.id) && !seen.has(x.id)) { seen.add(x.id); out.push({ id: x.id, on: x.on !== false }); }
    });
    defaultLayout().forEach(x => { if (!seen.has(x.id)) out.push(x); });
    return out;
  }
  function saveLayout() {
    try { localStorage.setItem(LAYOUT_KEY, JSON.stringify(layout)); } catch (e) { /* 무시 */ }
  }
  let layout = loadLayout();

  // 상태 탭에서 CPU 온도와 견줄 온도 센서 (RPi 가 놓인 방). 브라우저별로 저장한다.
  const REF_KEY = 'refTemp';
  let refTemp = '';
  try { refTemp = localStorage.getItem(REF_KEY) || ''; } catch (e) { /* 저장 불가 환경 */ }
  const refSensors = () => (meta && meta.sensors && meta.sensors.temperature) || [];
  const refSensor = () => refSensors().find(x => x.id === refTemp) || null;  // 센서가 없어졌으면 비교 안 함
  const sysParams = p => { const r = refSensor(); return r ? { ...p, ref: r.id } : p; };

  function seg(key, options, label) {
    return h('div', { class: 'seg', role: 'group', 'aria-label': label },
      options.map(([v, t]) => h('button', { type: 'button', 'aria-pressed': String(S[key] === v), text: t,
        onclick: () => { S[key] = v; render(); } })));
  }
  function empty(title, detail) { return h('div', { class: 'empty' }, h('b', { text: title }), h('span', { text: detail })); }
  function stat(label, value, sub, cls) { return h('div', { class: 'stat' + (cls ? ' ' + cls : '') }, h('span', { text: label }), h('b', { text: value }), sub && h('small', { text: sub })); }
  function section(title, sub) { return h('section', { class: 'sec' }, h('div', null, h('h2', { text: title }), sub && h('p', { class: 'sub', text: sub }))); }
  function legendLine(c, text) { const k = h('i', { class: 'sw' }); k.style.background = c; return h('span', null, k, text); }
  function legendBox(c, text) { const k = h('i', { class: 'swb' }); k.style.background = c; return h('span', null, k, text); }
  function table(headers, rows, numeric) {
    return h('div', { class: 'scroll' }, h('table', null,
      h('thead', null, h('tr', null, headers.map((x, i) => h('th', { class: numeric && numeric(i) ? 'n' : null, text: x })))),
      h('tbody', null, rows.map(r => h('tr', null, r.map((x, i) => {
        const td = h('td', { class: numeric && numeric(i) ? 'n' : null });
        if (x instanceof Node) td.append(x); else td.textContent = x;
        return td;
      }))))));
  }
  /* 표는 열 때 만든다 (DOM을 작게 유지). fresh 면 열 때마다 새로 만든다 (끄는 차트의 지금 보이는 구간) */
  function tableView(build, fresh) {
    const d = h('details', null, h('summary', { text: '표로 보기' }));
    let done = null;
    d.addEventListener('toggle', () => {
      if (!d.open || (done && !fresh)) return;
      if (done) done.remove();
      done = build();
      d.append(done);
    });
    return d;
  }
  function chartHost() { return h('div', { class: 'chart' }); }
  function ramp(lo, hi, kind) {
    const bar = h('i');
    bar.style.background = 'linear-gradient(90deg,' + [0, 0.5, 1].map(t => rampColor(t, kind)).join(',') + ')';
    return h('div', { class: 'ramp' }, h('span', { text: lo }), bar, h('span', { text: hi }));
  }
  function pendingNote() {
    return empty('아직 데이터 없음', '첫 집계(매시 2분)가 끝나면 표시');
  }
  /* DOM에 붙인 뒤에 차트를 그린다 (폭 측정) */
  const afterMount = [];
  function later(fn) { afterMount.push(fn); }

  // ---- 가로로 끄는 차트 (요약·추세·상태) ------------------------------------------------
  const DAY = 24 * H;
  const PAN_VIEW = { '24h': DAY, month: 30 * DAY, year: 52 * 7 * DAY };  // 한 화면 길이
  const STEP = { hour: H, day: DAY, week: 7 * DAY };
  // 시각 눈금 후보. 라벨 사이가 58px 이상인 가장 촘촘한 것을 고른다 (KST 정각 기준)
  const TIME_TICKS = { tickMs: [1, 2, 5, 10, 15, 30].map(m => m * 6e4).concat([1, 2, 3, 6, 12, 24].map(x => x * H)), tickOffset: KST };
  const ymd = t => { const d = kst(t); return d.getUTCFullYear() + '-' + pad(d.getUTCMonth() + 1) + '-' + pad(d.getUTCDate()); };
  const mdhm = t => pad(kst(t).getUTCMonth() + 1) + '-' + pad(kst(t).getUTCDate()) + ' ' + hm(t);
  const midnight = t => (t + KST) % DAY === 0;
  /* 보고 있는 구간 문구. 시간 단위는 "11-10 14:00 ~ 11-11 14:00", 날짜 단위는 끝 날짜를 포함해 쓴다 */
  const rangeText = fine => (a, b) => (fine ? mdhm(a) + ' ~ ' + mdhm(b) : ymd(a) + ' ~ ' + ymd(b - 1));
  const withEnd = (params, end) => (end == null ? params : { ...params, end });
  const visibleIndex = (buckets, xend, g) => {
    const [a, b] = g.visible();
    return buckets.map((_, i) => i).filter(i => (i + 1 < buckets.length ? buckets[i + 1] : xend) > a && buckets[i] < b);
  };
  /* /api/series 응답 하나를 묶음으로 */
  function seriesChunk(d) {
    const step = STEP[d.grain];
    return { start: d.buckets[0], end: d.buckets[d.buckets.length - 1] + step, data: d, hasOlder: d.has_older, oldest: d.oldest_ms };
  }
  /* 시간순 /api/series 응답들을 하나로. 계열은 id 로 맞추고 없는 묶음은 null 로 채운다 */
  function mergeSeries(list) {
    const last = list[list.length - 1], ids = [], info = {};
    list.slice().reverse().forEach(d => d.series.forEach(x => { if (!info[x.id]) { info[x.id] = x; ids.push(x.id); } }));
    const series = ids.map(id => {
      const base = info[id], out = { id, name: base.name, color: base.color, unit: base.unit, digits: base.digits };
      ['avg', 'min', 'max', 'coverage'].forEach(key => {
        if (!list.some(d => d.series.some(x => x.id === id && x[key]))) { out[key] = null; return; }
        out[key] = [];
        list.forEach(d => {
          const src = (d.series.find(x => x.id === id) || {})[key];
          for (let i = 0; i < d.buckets.length; i++) out[key].push(src ? src[i] : null);
        });
      });
      return out;
    });
    const buckets = [].concat(...list.map(d => d.buckets));
    return { ...last, buckets, xend: last.buckets[last.buckets.length - 1] + STEP[last.grain], series };
  }
  /* 함께 움직이는 여러 차트의 묶음 하나 = 항목별 /api/series 응답 배열 */
  const multiChunk = list => ({ ...seriesChunk(list[0]), data: list, hasOlder: list.some(x => x.has_older),
    oldest: list.reduce((m, x) => (x.oldest_ms == null ? m : m == null ? x.oldest_ms : Math.min(m, x.oldest_ms)), null) });
  /* 공기질 단위는 서버가 다듬어 준다 (μg/m³ 등). 다듬지 않은 단위가 와도 ^3 은 위 첨자로 보여 준다 */
  const unitText = u => (u ? String(u).replace(/\^3/g, '³').replace(/\^2/g, '²') : '');
  const airValue = (v, grades) => (v ? fmt(v.now, v.digits) + (v.unit ? ' ' + unitText(v.unit) : '') : '—')
    + (v && v.grade && grades && grades[v.grade] ? ` (${grades[v.grade]})` : '');

  // ---- 요약 -----------------------------------------------------------------------
  async function vSummary() {
    const shown = layout.filter(x => x.on).map(x => x.id);
    if (!shown.length) return [empty('표시할 항목 없음', '오른쪽 위 설정에서 항목을 고르세요')];
    // 숨긴 차트는 요청하지 않는다 (RPi 부하)
    const summaryMetrics = METRICS.filter(m => shown.includes(m[0]));
    const [d, ...charts] = await Promise.all([api('/api/summary'),
      ...summaryMetrics.map(([metric]) => api('/api/series', { metric, period: '24h' }))]);
    if (!d.has_data) return [pendingNote()];

    // 방별 현재값. 스와치 색이 아래 차트의 선 색과 같다.
    const now = (cur, digits) => (cur && cur.now != null ? fmt(cur.now, digits) : '—');
    const roomCard = r => {
      const swatch = h('i', { class: 'sw' });
      swatch.style.background = color(r.color);
      return h('div', { class: 'room' },
        h('div', { class: 'room-head' },
          h('span', { class: 'room-name' }, swatch, h('span', { text: r.name })),
          r.occupancy == null ? null : h('span', { class: 'pill' + (r.occupancy.occupied ? ' on' : '') }, h('i'), r.occupancy.occupied ? '재실' : '비어 있음')),
        h('div', { class: 'room-temp' }, now(r.temperature, 1), h('small', { text: '°C' })),
        h('div', { class: 'room-sub' },
          h('span', { text: '습도 ' + now(r.humidity, 0) + '%' }),
          h('span', { class: 'room-lux', text: now(r.illuminance, 0) + ' lx' })),
        // 공기질은 데이터가 있는 방만. 기기가 등급을 주면 괄호 안에 그대로
        r.air ? h('div', { class: 'room-sub' }, [['fineDustLevel', 'PM2.5'], ['carbonDioxide', 'CO2']]
          .filter(([k]) => r.air[k]).map(([k, label]) => h('span', { text: label + ' ' + airValue(r.air[k], AIR_GRADE_TEXT) }))) : null);
    };
    // 요약 차트는 함께 움직인다. 묶음 하나 = 보이는 항목별 /api/series 응답 배열
    const summaryChunk = multiChunk;
    const g = summaryMetrics.length ? Charts.pan({
      view: PAN_VIEW['24h'], first: summaryChunk(charts), range: rangeText(true),
      load: end => Promise.all(summaryMetrics.map(([metric]) => api('/api/series', withEnd({ metric, period: '24h' }, end)))).then(summaryChunk),
      merge: list => summaryMetrics.map((_, k) => mergeSeries(list.map(x => x[k]))),
    }) : null;
    if (g) later(() => g.start());

    const measured = d.rooms.filter(r => r.temperature || r.humidity || r.illuminance || r.occupancy != null || r.air);
    const strip = measured.length ? h('div', { class: 'rooms' }, measured.map(roomCard)) : null;

    // 첫 차트를 크게, 이어지는 차트는 작게 그린다.
    const plot = ([metric, label], big) => {
      const k = summaryMetrics.findIndex(m => m[0] === metric);
      const c = charts[k], rs = c.series.filter(x => x.avg.some(v => v != null));
      const log = metric === 'illuminance';
      const band = rs.some(x => x.min != null);
      const sub = ['24시간 보기', '선은 평균', band ? '띠는 최소~최대' : null, log ? '로그 눈금' : null];
      const sec = section(label, sub.filter(Boolean).join(' · '));
      if (big) sec.append(g.bar);  // 요약 차트 모두에 적용
      if (!rs.length) { sec.append(empty('아직 집계된 값 없음', '매시 2분 갱신')); return sec; }
      // 이 묶음에 값이 없는 예전 방도 과거로 끌면 나온다
      const host = chartHost(), ids = new Set([...rs.map(x => x.id), ...(c.other_rooms || []).map(x => x.name)]);
      later(() => g.add(host, m => {
        const mc = m[k];
        return {
          xs: mc.buckets, xend: mc.xend, x: i => hourTick(mc.buckets[i]), tip: i => bucketTip(mc.buckets[i], mc.grain),
          series: mc.series.filter(x => ids.has(x.id)), band, log, unit: mc.unit, digits: mc.digits, ...TIME_TICKS,
          height: big ? (W => (W < 520 ? 220 : 300)) : (W => (W < 520 ? 170 : 200)),
          aria: `방별 ${label} 차트, 24시간 보기. 선은 평균, 띠는 최소~최대. 옆으로 끌면 이전 기간. 추세 화면에서 표로 볼 수 있습니다.`,
        };
      }, metric));
      sec.append(host);
      return sec;
    };

    const range = (cur, digits) => (cur && cur.today_min != null ? `${fmt(cur.today_min, digits)}~${fmt(cur.today_max, digits)}` : '—');
    const state = table(['방', '재실', '이슬점 °C', '오늘 온도 °C', '오늘 습도 %', '오늘 조도 lx'], d.rooms.map(r => [
      r.name,
      r.occupancy == null ? '센서 없음'
        : h('span', { class: 'pill' + (r.occupancy.occupied ? ' on' : '') }, h('i'), r.occupancy.occupied ? '재실' : '비어 있음'),
      r.dew_point != null ? fmt(r.dew_point, 1) : '—',
      range(r.temperature, 1), range(r.humidity, 0), range(r.illuminance, 0),
    ]), i => i >= 2);
    const stateSec = section('방별 상태');
    stateSec.append(state);

    // 설정 순서대로 쌓는다. 차트가 아닌 항목이 끼면 작은 차트 묶음을 끊는다.
    const nodes = [];
    let bigDone = false, group = null;
    shown.forEach(id => {
      const metric = summaryMetrics.find(m => m[0] === id);
      if (!metric) { group = null; nodes.push(id === 'rooms' ? strip : stateSec); return; }
      if (!bigDone) { bigDone = true; nodes.push(plot(metric, true)); return; }
      if (!group) { group = h('div', { class: 'grid2' }); nodes.push(group); }
      group.append(plot(metric, false));
    });
    nodes.push(d.closed_until ? h('p', { class: 'sub', text: `${stamp(d.closed_until)}까지 집계 · 매시 2분 갱신` }) : null);
    return nodes;
  }

  // ---- 추세 -----------------------------------------------------------------------
  const unitDigits = d => d.digits;
  /* 현재값에는 보이지만 첫 집계 전이라 차트에 아직 없는 방 */
  const pendingRooms = list => {
    const names = [...new Set(list.flatMap(d => d.pending || []))];
    return names.length ? h('p', { class: 'sub', text: `${names.join(', ')}: 새로 찾은 기기라 첫 집계(매시 2분) 뒤 차트에 나옵니다` }) : null;
  };
  async function vTrend() {
    const metric = S.metric, period = S.period;
    const d = await api('/api/series', { metric, period });
    const available = d.series.filter(x => x.avg.some(v => v != null));
    // 이 묶음에는 값이 없지만 과거로 끌면 나오는 방 (기기가 옮겨 가기 전의 방 등)
    const others = (d.other_rooms || []).map(x => ({ id: x.name, name: x.name, color: x.color }));
    const names = [...available, ...others].map(x => x.name);
    if (S.room !== 'all' && !names.includes(S.room)) S.room = 'all';
    const controls = h('div', { class: 'controls' },
      seg('metric', METRICS, '측정 항목'), seg('period', PERIODS, '기간'),
      names.length > 1 ? seg('room', [['all', '방별 비교'], ...names.map(n => [n, n])], '방') : null);
    if (!available.length) return [controls, pendingNote()];
    const pendingLine = pendingRooms([d]);

    const cmp = S.room === 'all' && names.length > 1;
    const rs = S.room === 'all' ? [...available, ...(cmp ? others : [])] : [...available, ...others].filter(x => x.name === S.room);
    const digits = unitDigits(d);
    const log = S.metric === 'illuminance';
    // 평균은 선, 구간별 최소~최대는 띠 (이슬점은 계산값이라 띠 없음)
    const band = available.some(r => r.min != null);
    const legend = h('div', { class: 'legend' },
      cmp ? rs.map(r => legendLine(color(r.color), r.name)) : legendLine(color(rs[0].color), '평균'),
      band ? h('span', null, h('i', { class: 'band-key' }), cmp ? '옅은 띠는 방별 최소~최대' : '최소~최대 범위') : null,
      log ? h('span', { text: '세로축은 로그 눈금' }) : null,
      h('span', { text: '흐린 구간은 수집률 50% 미만' }));
    const host = chartHost();
    const metricLabel = METRICS.find(m => m[0] === metric)[1];
    const g = Charts.pan({
      view: PAN_VIEW[period], first: seriesChunk(d), range: rangeText(d.grain === 'hour'),
      load: end => api('/api/series', withEnd({ metric, period }, end)).then(seriesChunk), merge: mergeSeries,
    });
    const ids = new Set(rs.map(r => r.id)), pick = m => m.series.filter(x => ids.has(x.id));
    later(() => g.add(host, m => ({
      xs: m.buckets, xend: m.xend, tip: i => bucketTip(m.buckets[i], m.grain), series: pick(m), band, log, unit: m.unit, digits,
      ...(m.grain === 'hour' ? { x: i => hourTick(m.buckets[i]), ...TIME_TICKS } : { x: i => bucketX(m.buckets[i], m.grain) }),
      aria: `${metricLabel} 추세 차트. 선은 평균, 띠는 최소~최대. 옆으로 끌면 이전 기간. 값은 아래 표로도 볼 수 있습니다.`,
    }), 'trend'));
    later(() => g.start());
    const cell = (r, i) => fmt(r.avg[i], digits) + (band && r.min && r.min[i] != null ? ` (${fmt(r.min[i], digits)}~${fmt(r.max[i], digits)})` : '');
    const tv = tableView(() => {  // 지금 보이는 구간만
      const m = g.merged, shown = pick(m);
      return table(['구간', ...shown.map(r => (cmp ? r.name + ' ' : '') + (band ? '평균 (최소~최대)' : '평균'))],
        visibleIndex(m.buckets, m.xend, g).map(i => [bucketTip(m.buckets[i], m.grain), ...shown.map(r => cell(r, i))]),
        i => i > 0);
    }, true);
    return [controls, pendingLine, legend, g.bar, host, tv,
      S.period === '24h' && d.closed_until ? h('p', { class: 'sub', text: `${stamp(d.closed_until)}까지 집계 · 매시 2분 갱신` }) : null];
  }

  // ---- 공기질 ---------------------------------------------------------------------
  // 등급 문구. /api/air 와 같은 표를 요약 카드에서도 쓴다
  const AIR_GRADE_TEXT = { good: '좋음', moderate: '보통', slightlyUnhealthy: '약간 나쁨', unhealthy: '나쁨', veryUnhealthy: '매우 나쁨', hazardous: '위험' };
  async function vAir() {
    const period = S.airPeriod;
    const d = await api('/api/air');
    if (!d.metrics.length) {
      return [empty('공기질 센서 없음', 'SmartThings에 공기질 측정기를 연결하면 첫 집계(매시 2분) 뒤 여기에 방별 추세가 나옵니다')];
    }
    const metrics = d.metrics;  // 데이터가 있는 항목. 차트를 받는다
    // 표와 차트 자리 순서: 데이터 있는 항목과 예비 자리(reserved)를 서버가 정한 순서로 섞는다
    const slots = [...metrics, ...(d.reserved || []).map(r => ({ ...r, empty: true }))].sort((a, b) => a.order - b.order);
    const q = m => ({ metric: m.key, period });
    const first = await Promise.all(metrics.map(m => api('/api/series', q(m))));
    const controls = h('div', { class: 'controls' }, seg('airPeriod', PERIODS, '기간'));

    const swatchName = r => { const k = h('i', { class: 'sw' }); k.style.background = color(r.color); return h('span', { class: 'room-name' }, k, h('span', { text: r.name })); };
    const cur = section('방별 현재값', '기기가 등급을 주면 괄호 안에 그대로 표시');
    cur.append(table(['방', ...slots.map(m => m.label)],
      d.rooms.map(r => [swatchName(r), ...slots.map(m => airValue(r.values[m.key], d.grades))]), i => i > 0), pendingRooms(first) || '');

    const g = Charts.pan({
      view: PAN_VIEW[period], first: multiChunk(first), range: rangeText(period === '24h'),
      load: end => Promise.all(metrics.map(m => api('/api/series', withEnd(q(m), end)))).then(multiChunk),
      merge: list => metrics.map((_, k) => mergeSeries(list.map(x => x[k]))),
    });
    const legend = h('div', { class: 'legend' }, d.rooms.map(r => legendLine(color(r.color), r.name)),
      h('span', null, h('i', { class: 'band-key' }), '옅은 띠는 방별 최소~최대'), h('span', { text: '흐린 구간은 수집률 50% 미만' }));
    const charts = [];
    // 항목마다 차트 하나. 같은 항목이라도 기기마다 단위가 다르면 단위별로 나눈다 (한 축에 섞지 않는다)
    // 데이터가 없는 항목은 자리만 남긴다. 측정기를 연결하면 같은 자리에 차트가 나온다
    slots.forEach(m => {
      if (!m.empty) return chartsOf(m, metrics.indexOf(m));
      const sec = section(m.label, null);
      sec.append(empty('측정기 없음', m.pending
        ? '이 항목을 보내는 측정기를 연결하고 수집 항목에 더하면 여기에 차트가 나옵니다'
        : '이 항목을 보내는 측정기를 연결하면 첫 집계(매시 2분) 뒤 여기에 차트가 나옵니다'));
      charts.push(sec);
    });
    function chartsOf(m, k) { m.units.forEach(u => {
      const title = m.label + (u ? ` (${unitText(u)})` : '');
      const sec = section(title, m.note), host = chartHost();  // 부제: 값 품질 메모 (예: 추정값(추세용))
      const pick = mc => (m.scope ? mc.series : mc.series.filter(x => (x.unit || null) === (u || null)));
      const digitsOf = (rs, mc) => (m.scope ? mc.digits : rs.reduce((a, x) => Math.max(a, x.digits || 0), 0));
      later(() => g.add(host, mm => {
        const mc = mm[k], rs = pick(mc);
        return {
          xs: mc.buckets, xend: mc.xend, tip: i => bucketTip(mc.buckets[i], mc.grain), series: rs, band: true,
          unit: unitText(u), digits: digitsOf(rs, mc), height: W => (W < 520 ? 190 : 240),
          ...(mc.grain === 'hour' ? { x: i => hourTick(mc.buckets[i]), ...TIME_TICKS } : { x: i => bucketX(mc.buckets[i], mc.grain) }),
          aria: `방별 ${title} 차트. 선은 평균, 띠는 최소~최대. 옆으로 끌면 이전 기간. 값은 아래 표로도 볼 수 있습니다.`,
        };
      }, 'air-' + m.key + '-' + (u || '')));
      const tv = tableView(() => {  // 지금 보이는 구간만
        const mc = g.merged[k], rs = pick(mc), dg = digitsOf(rs, mc);
        const cell = (r, i) => fmt(r.avg[i], dg) + (r.min && r.min[i] != null ? ` (${fmt(r.min[i], dg)}~${fmt(r.max[i], dg)})` : '');
        return table(['구간', ...rs.map(r => r.name + ' 평균 (최소~최대)')],
          visibleIndex(mc.buckets, mc.xend, g).map(i => [bucketTip(mc.buckets[i], mc.grain), ...rs.map(r => cell(r, i))]), i => i > 0);
      }, true);
      sec.append(host, tv);
      charts.push(sec);
    }); }
    later(() => g.start());
    return [controls, cur, legend, g.bar, ...charts,
      period === '24h' && d.closed_until ? h('p', { class: 'sub', text: `${stamp(d.closed_until)}까지 집계 · 매시 2분 갱신` }) : null];
  }

  // ---- 조도 분포 -------------------------------------------------------------------
  function binRangeText(bins, range) {
    const first = bins[range.from].split('–')[0];
    const lastLabel = bins[range.to];
    const last = lastLabel.includes('–') ? lastLabel.split('–')[1] : lastLabel;
    return first.replace('+', '') + '–' + last + ' lx';
  }
  function histogram(d) {
    const max = Math.max.apply(null, d.totals_hours) || 1, sum = d.total_hours || 1;
    return h('div', { class: 'hist' }, d.bins.map((label, i) => {
      const inRange = d.range80 && i >= d.range80.from && i <= d.range80.to;
      const bar = h('div', { class: 'bar' });
      bar.style.width = (d.totals_hours[i] / max * 100) + '%';
      return h('div', { class: 'hrow' + (inRange ? ' in' : '') + (i === d.mode_bin ? ' mode' : ''), tabindex: 0,
        title: `${label} lx: ${fmt(d.totals_hours[i], 1)}시간` },
        h('span', { class: 'lab', text: label }), h('div', { class: 'tr' }, bar),
        h('span', { class: 'v', text: fmt(d.totals_hours[i] / sum * 100, 1) + '%' }));
    }));
  }
  function histLegend() {
    return h('div', { class: 'legend' }, legendBox('var(--hmode)', '가장 오래 머문 구간'),
      legendBox('var(--hrange)', '시간의 80%가 속한 범위'), legendBox('var(--hbar)', '그 밖의 구간'));
  }
  function histTable(d) {
    return tableView(() => table(['구간 (lx)', '시간', '비율'], d.bins.map((b, i) => [b, fmt(d.totals_hours[i], 1), fmt(d.totals_hours[i] / (d.total_hours || 1) * 100, 1) + '%']), i => i > 0));
  }

  async function vLux() {
    // 방은 조도 센서가 지금 있거나 예전에 있던 곳. 값은 센서가 그 방에 있던 기간만 모은다
    const rooms = meta.lux_rooms || [];
    const periodSeg = seg('luxPeriod', [['week', '7일'], ['month', '30일'], ['year', '1년']], '기간');
    if (!rooms.length) return [pendingNote()];
    if (!rooms.includes(S.luxRoom)) S.luxRoom = rooms[0];
    const d = await api('/api/lux-dist', { room: S.luxRoom, period: S.luxPeriod, scope: S.luxScope });
    const controls = h('div', { class: 'controls' },
      rooms.length > 1 ? seg('luxRoom', rooms.map(x => [x, x]), '방') : null,
      periodSeg,
      d.occupancy_available ? seg('luxScope', [['all', '전체 시간'], ['occupied', '재실 중만']], '시간 범위') : null);
    if (S.luxScope === 'occupied' && !d.occupancy_available) { S.luxScope = 'all'; return vLux(); }
    if (!d.has_data) return [controls, pendingNote()];

    const bins = d.bins;
    const stats = h('div', { class: 'stats' },
      stat('기간 평균', fmt(d.avg) + ' lx'),
      stat('최대 / 최소', fmt(d.max) + ' / ' + fmt(d.min, 1)),
      stat('가장 오래 머문 구간', bins[d.mode_bin] + ' lx', '전체의 ' + fmt(d.totals_hours[d.mode_bin] / d.total_hours * 100) + '%', 'lux'),
      stat('시간의 80%가 속한 범위', binRangeText(bins, d.range80)));
    const histSec = section('조도 구간별 머문 시간');
    histSec.append(histLegend(), histogram(d), histTable(d));

    const hours = Array.from({ length: 24 }, (_, i) => i + '시');
    const rowsDesc = bins.slice().reverse();
    let peak = 0; d.matrix.forEach(r => r.forEach(v => { peak = Math.max(peak, v); }));
    const binHost = chartHost();
    later(() => Charts.heat(binHost, {
      rows: rowsDesc, cols: hours, L: 62, colEvery: 3, ch: W => (W < 520 ? 17 : 21), rowEvery: () => true,
      fill: (r, c) => { const v = d.matrix[12 - r][c]; return v > 0 ? rampColor(Math.sqrt(v / peak), 'lux') : 'var(--cell0)'; },
      tip: (r, c) => ({ title: `${c}시 · ${rowsDesc[r]} lx`, rows: [{ key: '머문 시간', value: fmt(d.matrix[12 - r][c], 1) + '시간' }] }),
      aria: '시각과 조도 구간별 머문 시간 히트맵. 값은 아래 표로도 볼 수 있습니다.',
    }));
    const binSec = section('시각 × 조도 구간', '어느 시간대에 어떤 밝기가 많은지');
    binSec.append(ramp('짧음', '김', 'lux'), binHost, tableView(() => table(['조도 (lx)', ...hours], rowsDesc.map((b, r) => [b, ...hours.map((_, c) => fmt(d.matrix[12 - r][c], 1))]), i => i > 0)));

    const colLabels = d.date_columns.map(t => md(t));
    let top = 0; d.dates.forEach(col => col.forEach(v => { if (v != null) top = Math.max(top, v); }));
    const logTop = Math.log10(1 + top) || 1;
    const dateHost = chartHost();
    later(() => Charts.heat(dateHost, {
      rows: hours, cols: colLabels, L: 38, colEvery: S.luxPeriod === 'week' ? 1 : 5, ch: W => (W < 520 ? 12 : 14), rowEvery: r => r % 3 === 0,
      fill: (r, c) => { const v = d.dates[c][r]; return v == null ? null : rampColor(Math.log10(1 + v) / logTop, 'lux'); },
      tip: (r, c) => ({ title: `${colLabels[c]}${d.date_grain === 'week' ? ' 시작 주' : ''} ${r}시`, rows: [{ key: '평균', value: d.dates[c][r] == null ? '데이터 없음' : fmt(d.dates[c][r]) + ' lx' }] }),
      aria: '날짜와 시각별 평균 조도 히트맵. 값은 아래 표로도 볼 수 있습니다.',
    }));
    const dateSec = section('날짜 × 시각 평균 조도', d.date_grain === 'week' ? '주 단위 · 색은 로그 눈금' : '색은 로그 눈금');
    const key = h('div', { class: 'legend' }, ramp('0 lx', fmt(top) + ' lx', 'lux'), h('span', null, h('i', { class: 'nodata' }), '데이터 없음'));
    dateSec.append(key, dateHost, tableView(() => table(['시각', ...colLabels], hours.map((x, r) => [x, ...colLabels.map((_, c) => fmt(d.dates[c][r]))]), i => i > 0)));
    return [controls, stats, histSec, binSec, dateSec];
  }

  // ---- 재실 -----------------------------------------------------------------------
  const WD = ['월', '화', '수', '목', '금', '토', '일'];
  async function vOcc() {
    const d = await api('/api/occupancy', { period: S.occPeriod });
    const devices = d.devices.filter(x => x.known_hours > 0);
    const periodSeg = seg('occPeriod', [['month', '30일'], ['year', '1년']], '기간');
    if (!devices.length) return [h('div', { class: 'controls' }, periodSeg), pendingNote()];
    if (!devices.some(x => x.name === S.occRoom)) S.occRoom = devices[0].name;
    const dev = devices.find(x => x.name === S.occRoom);
    const controls = h('div', { class: 'controls' },
      devices.length > 1 ? seg('occRoom', devices.map(x => [x.name, x.name]), '방') : null, periodSeg);
    const stats = h('div', { class: 'stats' },
      stat('재실 비율이 가장 높은 시간', dev.peak ? `${WD[dev.peak.weekday]}요일 ${dev.peak.hour}시` : '—', dev.peak ? fmt(dev.peak.ratio * 100) + '%' : null),
      stat('전체 재실 비율', dev.ratio != null ? fmt(dev.ratio * 100) + '%' : '—', fmt(dev.known_hours) + '시간 측정'));
    const hours = Array.from({ length: 24 }, (_, i) => i + '시');
    const host = chartHost();
    later(() => Charts.heat(host, {
      rows: WD, cols: hours, L: 24, colEvery: 3, ch: W => (W < 520 ? 24 : 28), rowEvery: () => true,
      fill: (r, c) => { const v = dev.matrix[r][c]; return v == null ? null : rampColor(v); },
      tip: (r, c) => ({ title: `${WD[r]}요일 ${c}시`, rows: [{ key: '재실 비율', value: dev.matrix[r][c] == null ? '데이터 없음' : fmt(dev.matrix[r][c] * 100) + '%' }] }),
      aria: '요일과 시각별 재실 비율 히트맵. 값은 아래 표로도 볼 수 있습니다.',
    }));
    const heatSec = section('요일 × 시각 재실 비율');
    heatSec.append(ramp('0%', '100%'), host, tableView(() => table(['요일', ...hours], WD.map((x, r) => [x, ...hours.map((_, c) => dev.matrix[r][c] == null ? '—' : fmt(dev.matrix[r][c] * 100))]), i => i > 0)));
    const out = [controls, stats, heatSec];
    const luxSec = section('재실 중 조도 분포', '같은 방의 조도 센서 기준 · 보조등 기준값을 정할 때 참고');
    if (dev.lux_room) {
      const period = S.occPeriod === 'month' ? 'month' : 'year';
      const lux = await api('/api/lux-dist', { room: dev.lux_room, period, scope: 'occupied' });
      if (lux.has_data) {
        luxSec.append(h('div', { class: 'stats' },
          stat('재실 중 가장 많은 구간', lux.bins[lux.mode_bin] + ' lx', fmt(lux.totals_hours[lux.mode_bin] / lux.total_hours * 100) + '%'),
          stat('재실 시간의 80% 범위', binRangeText(lux.bins, lux.range80))), histLegend(), histogram(lux), histTable(lux));
      } else {
        luxSec.append(empty('재실 중 조도 데이터 없음', '이 기간에 재실과 조도가 함께 기록된 시간 없음'));
      }
    } else {
      luxSec.append(empty('같은 방에 조도 센서 없음', 'SmartThings에서 재실 센서와 조도 센서를 같은 방에 지정하면 계산'));
    }
    out.push(luxSec);
    return out;
  }

  // ---- 플러그 ---------------------------------------------------------------------
  async function vPlug() {
    const d = await api('/api/plugs', { period: S.plugPeriod });
    const controls = h('div', { class: 'controls' }, seg('plugPeriod', [['month', '30일 · 일별'], ['year', '1년 · 월별']], '기간'));
    if (!d.plugs.length) return [controls, pendingNote()];
    const on = d.plugs.filter(p => p.state === 'on').length;
    const metered = d.plugs.filter(p => p.kwh_total != null);
    const total = metered.reduce((a, p) => a + p.kwh_total, 0);
    const stats = h('div', { class: 'stats' },
      stat('지금 켜진 플러그', `${on} / ${d.plugs.length}`),
      metered.length ? stat('기간 전력량', fmt(total, 1) + ' kWh', `측정 지원 ${metered.length}기 합계`) : stat('기간 전력량', '—', '측정 지원 기기 없음'));
    const out = [controls, stats];
    if (d.total_kwh) {
      const host = chartHost();
      later(() => Charts.bars(host, {
        labels: d.buckets.map(b => bucketX(b, d.grain)), title: i => bucketTip(d.buckets[i], d.grain),
        values: d.total_kwh, unit: 'kWh', digits: 2, aria: '기간별 전력량 합계 막대 차트. 값은 아래 표로도 볼 수 있습니다.',
      }));
      const sec = section(d.grain === 'day' ? '일별 전력량 합계' : '월별 전력량 합계', '측정 지원 플러그만 합산');
      sec.append(host, tableView(() => table(['구간', 'kWh'], d.buckets.map((b, i) => [bucketTip(b, d.grain), fmt(d.total_kwh[i], 2)]), i => i > 0)));
      out.push(sec);
    }
    const maxKwh = Math.max.apply(null, metered.map(p => p.kwh_total).concat([0.001]));
    const listSec = section('플러그별', '전력량 순 · 켜진 시간은 기간 합계');
    listSec.append(table(['플러그', '상태', '지금', '오늘 켜진 시간', '기간 켜진 시간', 'kWh', ''], d.plugs.map(p => {
      const bar = h('div', { class: 'kbar' }); bar.style.width = ((p.kwh_total || 0) / maxKwh * 100) + '%';
      return [p.room ? `${p.name} · ${p.room}` : p.name,
        h('span', { class: 'pill' + (p.state === 'on' ? ' on' : '') }, h('i'), p.state === 'on' ? '켜짐' : p.state === 'off' ? '꺼짐' : '—'),
        p.power_w != null ? fmt(p.power_w, 1) + ' W' : '—',
        fmt(p.today_on_hours, 1) + '시간', fmt(p.on_hours_total, 1) + '시간',
        p.kwh_total == null ? '측정 안 됨' : fmt(p.kwh_total, 1) + (p.estimated ? ' (추정)' : ''),
        p.kwh_total == null ? '' : bar];
    }), i => i >= 2 && i <= 5));
    out.push(listSec);
    return out;
  }

  // ---- 상태 -----------------------------------------------------------------------
  const GB = 1024 ** 3;
  const SYS_PERIODS = [['1h', '1시간 · 1분별'], ['24h', '24시간 · 5분별']];
  function statusPill(text, kind) { return h('span', { class: 'pill' + (kind ? ' ' + kind : '') }, h('i'), text); }
  const EVENT_LABELS = { undervoltage: '전압 부족', throttled: '스로틀링', freq_capped: '클럭 제한', soft_temp: '온도 제한', overheat: '과열', boot: '부팅' };
  function duration(sec) {
    if (sec < 60) return sec + '초';
    if (sec < 3600) return Math.floor(sec / 60) + '분 ' + (sec % 60) + '초';
    return Math.floor(sec / 3600) + '시간 ' + Math.floor(sec % 3600 / 60) + '분';
  }
  function eventRow(e) {
    const label = EVENT_LABELS[e.kind] || e.kind;
    const kind = e.kind === 'boot' ? '' : e.kind === 'undervoltage' || e.kind === 'overheat' ? 'bad' : 'warn';
    const state = e.kind === 'boot' ? '' : e.end == null ? '진행 중' : e.interrupted ? '끝 시각 모름 (재시작)' : duration(e.seconds);
    const body = h('div', { class: 'body' });
    if (e.kind === 'boot') {
      body.append(h('p', { class: 'sub', text: 'Raspberry Pi 부팅 · 직전 프로세스 기록 없음' }));
    } else {
      const at = [e.temp_c != null ? fmt(e.temp_c, 1) + '°C' : null, e.freq_mhz != null ? fmt(e.freq_mhz) + ' MHz' : null, e.load1 != null ? 'CPU Load ' + loadPct(e.load1) : null].filter(Boolean).join(' · ');
      if (at) body.append(h('p', { class: 'sub', text: '시작할 때: ' + at }));
      body.append(e.procs.length ? table(['직전 60초 프로세스', 'CPU 초', '점유율'], e.procs.map(p => [p.name, fmt(p.cpu_s, 1), fmt(p.pct, 1) + '%']), i => i > 0)
        : h('p', { class: 'sub', text: '직전 프로세스 기록 없음' }));
    }
    return h('details', { class: 'event' },
      h('summary', null,  // 표시 / 시각 / 문제 / 기간. 값이 없어도 칸을 유지해 열을 맞춘다
        h('span', { class: 'pill' + (kind ? ' ' + kind : '') }, h('i')),
        h('span', { class: 'when', text: stamp(e.start) }),
        h('span', { text: label }),
        h('span', { class: 'when', text: state })),
      body);
  }
  /* /api/system 응답 하나를 묶음으로. 첫 기록 시각은 구간 경계로 내린다 */
  function sysChunk(s) {
    const q = s.series, b = s.bucket_ms;
    return { start: q.buckets[0], end: s.end, data: { ...q, xend: s.end, bucket_ms: b }, hasOlder: s.has_older,
      oldest: s.oldest_ms == null ? null : s.oldest_ms - s.oldest_ms % b };
  }
  const SYS_KEYS = ['buckets', 'temp_avg', 'temp_min', 'temp_max', 'freq', 'load', 'cpu', 'undervolt_s', 'overheat_s', 'coverage', 'ref_temp'];
  function mergeSystem(list) {
    const out = { xend: list[list.length - 1].xend, bucket_ms: list[0].bucket_ms, cpu_cores: {} };
    SYS_KEYS.forEach(k => { out[k] = [].concat(...list.map(q => q[k] || q.buckets.map(() => null))); });
    const cores = new Set();
    list.forEach(q => Object.keys(q.cpu_cores || {}).forEach(c => cores.add(c)));
    cores.forEach(c => { out.cpu_cores[c] = [].concat(...list.map(q => (q.cpu_cores || {})[c] || q.buckets.map(() => null))); });
    return out;
  }
  // ---- 인터넷 (공유기 WAN 송수신량) ----------------------------------------------------
  const NET_CHARTS = [
    ['volume', '송수신량', '구간별 합계'],
    ['speed', '속도', '선은 구간 평균, 띠는 평균~최대 (약 1분 평균 속도 기준)'],
  ];
  const netChunk = d => ({ ...seriesChunk(d), data: d });
  const netPart = (d, key) => ({ ...d[key], buckets: d.buckets, grain: d.grain });
  const mbpsText = v => (v == null ? '—' : fmt(v, v < 10 ? 2 : 1) + ' Mbps');
  async function vNet() {
    const period = S.netPeriod;
    const d = await api('/api/network', { period });
    const controls = h('div', { class: 'controls' }, seg('netPeriod', PERIODS, '기간'));
    if (!d.enabled) return [controls, empty('인터넷 사용량 수집 꺼짐', '설정 파일 [netmon] enabled = true 로 켜고 stcollector-netmon 서비스를 시작하면 표시')];
    if (!d.available) return [controls, empty('인터넷 사용량 기록 없음', 'stcollector-netmon 서비스가 공유기에서 송수신량을 읽기 시작하면 표시')];
    const c = d.current, out = [controls];
    if (c) {
      out.push(h('div', { class: 'stats' },
        stat('지금 받기', mbpsText(c.rx_mbps), c.stale ? '모니터 응답 없음' : '최근 1분 평균'),
        stat('지금 보내기', mbpsText(c.tx_mbps)),
        stat('오늘 받은 양', fmt(c.today_rx_gb, 2) + ' GB', '자정부터'),
        stat('오늘 보낸 양', fmt(c.today_tx_gb, 2) + ' GB'),
        stat('공유기 링크', c.link_down_mbps ? fmt(c.link_down_mbps) + ' Mbps' : '—', c.link_status)));
      if (c.error) out.push(h('p', { class: 'sub', text: '공유기 읽기 실패' + (c.error_since ? ` (${stamp(c.error_since)}부터)` : '') + ' · 그동안은 결측으로 둡니다' }));
    }
    const g = Charts.pan({
      view: PAN_VIEW[period], first: netChunk(d), range: rangeText(d.grain === 'hour'),
      load: end => api('/api/network', withEnd({ period }, end)).then(netChunk),
      merge: list => ({ volume: mergeSeries(list.map(x => netPart(x, 'volume'))), speed: mergeSeries(list.map(x => netPart(x, 'speed'))) }),
    });
    out.push(h('div', { class: 'legend' }, legendLine(color(0), '받기 (인터넷 → 집)'), legendLine(color(1), '보내기 (집 → 인터넷)'),
      h('span', { text: '흐린 구간은 기록 50% 미만' })), g.bar);
    NET_CHARTS.forEach(([key, title, sub]) => {
      const band = key === 'speed', digits = d[key].digits, unit = d[key].unit;
      const sec = section(`${title} (${unit})`, sub), host = chartHost();
      later(() => g.add(host, mm => {
        const m = mm[key];
        return {
          xs: m.buckets, xend: m.xend, tip: i => bucketTip(m.buckets[i], m.grain), series: m.series, band, unit, digits,
          height: W => (W < 520 ? 190 : 240),
          ...(m.grain === 'hour' ? { x: i => hourTick(m.buckets[i]), ...TIME_TICKS } : { x: i => bucketX(m.buckets[i], m.grain) }),
          aria: `인터넷 ${title} 차트. 받기와 보내기. 옆으로 끌면 이전 기간. 값은 아래 표로도 볼 수 있습니다.`,
        };
      }, 'net-' + key));
      const tv = tableView(() => {  // 지금 보이는 구간만
        const m = g.merged[key];
        const cell = (r, i) => fmt(r.avg[i], digits) + (band && r.max && r.max[i] != null ? ` (최대 ${fmt(r.max[i], digits)})` : '');
        return table(['구간', ...m.series.map(r => r.name)],
          visibleIndex(m.buckets, m.xend, g).map(i => [bucketTip(m.buckets[i], m.grain), ...m.series.map(r => cell(r, i))]), i => i > 0);
      }, true);
      sec.append(host, tv);
      out.push(sec);
    });
    later(() => g.start());
    out.push(h('p', { class: 'sub', text: '공유기(UPnP)의 인터넷 누적 송수신 바이트로 계산 · 집 안 기기끼리의 통신과 기기별 사용량은 포함되지 않음' }));
    return out;
  }

  // ---- 식물 (하루 광량 DLI) ----------------------------------------------------------
  const VERDICT = { ok: ['충분', 'on'], low: ['부족', 'warn'], high: ['과다', 'bad'] };
  const TARGET_SOURCE = { estimated: '추정값', reference: '참고 자료 값', user: '직접 입력' };
  const DLI_COLOR = 'var(--hrange)';
  const molText = v => (v == null ? '—' : fmt(v, v < 10 ? 1 : 0) + ' mol');
  const pct = v => (v == null ? '—' : fmt(v * 100) + '%');
  const targetText = p => fmt(p.target_low, 1) + '~' + fmt(p.target_high, 1) + ' mol';
  /* 식물 설정 저장·삭제. 같은 출처 fetch 라서 브라우저가 Origin 을 붙인다 (서버가 확인) */
  async function post(path, body) {
    const res = await fetch(path, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    if (res.status === 401) { location.href = '/login'; throw new Error('login'); }
    let data = null;
    try { data = await res.json(); } catch (e) { /* 본문 없음 */ }
    if (!res.ok) throw new Error((data && data.error) || '저장하지 못했습니다 (HTTP ' + res.status + ')');
    return data;
  }
  function plantLine(p) {
    const lamp = (p.watts ? ` ${fmt(p.watts, p.watts % 1 ? 1 : 0)}W` : '') + (p.lamp_count ? ` × ${p.lamp_count}` : '');
    return `${p.preset_label}${p.stage_label ? ' · ' + p.stage_label : ''} · 목표 ${targetText(p)} (${TARGET_SOURCE[p.target_source]}) · `
      + `센서 ${p.sensor_name || '없음'} · 주 조명 ${p.light_label}${lamp}`;
  }
  async function vPlant() {
    const info = await api('/api/plants');
    if (S.plantEdit != null) return plantForm(info);
    const add = h('button', { type: 'button', class: 'ghost', text: '식물 추가', disabled: info.plants.length >= info.max_plants ? '' : null,
      onclick: () => { S.plantEdit = 'new'; render(); } });
    if (!info.plants.length) {
      return [empty('등록한 식물 없음', '식물을 추가하면 고른 조도 센서로 하루 광량(DLI)을 계산해 목표와 비교합니다'), h('div', { class: 'controls' }, add)];
    }
    if (!info.plants.some(x => x.id === S.plant)) S.plant = info.plants[0].id;
    const p = info.plants.find(x => x.id === S.plant);
    const d = await api('/api/plant-dli', { id: p.id, days: S.plantDays });
    const controls = h('div', { class: 'controls' },
      info.plants.length > 1 ? seg('plant', info.plants.map(x => [x.id, x.name]), '식물') : null,
      seg('plantDays', [['14', '14일'], ['30', '30일'], ['90', '90일']], '기간'),
      h('button', { type: 'button', class: 'ghost', text: '고치기', onclick: () => { S.plantEdit = p.id; render(); } }), add);
    const head = h('p', { class: 'sub', text: plantLine(p) });
    if (!p.sensor_name) return [controls, head, empty('조도 센서가 없습니다', '고치기에서 이 식물이 받는 빛을 재는 조도 센서를 고르세요')];
    if (!d.has_data) return [controls, head, pendingNote()];
    const t = d.today, r = d.recent, v = VERDICT[r.verdict];
    const stats = h('div', { class: 'stats' },
      stat('오늘 지금까지', molText(t.so_far), '데이터 ' + pct(t.coverage)),
      stat('오늘 예상', molText(t.forecast), t.forecast == null ? '최근 7일 기록이 모자람' : '남은 시간은 최근 7일 같은 시각 평균'),
      stat('최근 7일 평균', molText(r.avg), r.avg == null ? `온전한 날 ${r.days}일 (3일 이상 필요)` : `온전한 날 ${r.days}/${r.of}일`),
      h('div', { class: 'stat' }, h('span', { text: '판단 (7일 평균)' }), h('b', null, v ? statusPill(v[0], v[1]) : '—'), h('small', { text: '목표 ' + targetText(p) })));
    const bars = d.bars, last = bars.length - 1;
    const host = chartHost();
    later(() => Charts.stack(host, {
      labels: bars.map(b => md(b.day)), title: i => ymd(bars[i].day) + (bars[i].today ? ' (오늘, 지금까지)' : ''),
      parts: [{ name: '하루 광량', color: DLI_COLOR, values: bars.map(b => b.total) }],
      band: [p.target_low, p.target_high], faded: i => !bars[i].today && bars[i].coverage < d.complete_coverage,
      ghost: { i: last, value: t.forecast, name: '오늘 예상' }, extra: i => [{ key: '데이터', value: pct(bars[i].coverage) }],
      unit: 'mol', digits: 1,
      aria: `${p.name} 날짜별 하루 광량 막대 차트와 목표 범위. 값은 아래 표로도 볼 수 있습니다.`,
    }));
    const sec = section('날짜별 하루 광량 (DLI, mol/m²/일)', `주 조명 ${p.light_label} 기준 · 계수 ${d.factor}${p.light_estimated ? ' (추정)' : ''}`);
    const judge = b => (b.today || b.coverage < d.complete_coverage ? (b.today ? '진행 중' : '데이터 부족')
      : (VERDICT[b.total < p.target_low ? 'low' : b.total > p.target_high ? 'high' : 'ok'][0]));
    sec.append(h('div', { class: 'legend' },
      legendBox(DLI_COLOR, '하루 광량'),
      h('span', null, h('i', { class: 'tband-key' }), '목표 범위'),
      h('span', null, h('i', { class: 'dash-key' }), '오늘 예상'),
      h('span', { text: '흐린 막대는 데이터 ' + pct(d.complete_coverage) + ' 미만' })),
      host,
      tableView(() => table(['날짜', 'DLI', '데이터', '판단'],
        bars.slice().reverse().map(b => [ymd(b.day), fmt(b.total, 2), pct(b.coverage), judge(b)]),
        i => i > 0 && i < 3)));
    const notes = h('div', { class: 'notes' },
      h('p', { class: 'sub', text: `환산: lux × ${d.factor} (${p.light_label}) → µmol/m²/s, 하루 동안 더한 값이 DLI입니다. 하루 전체를 주 조명 계수 하나로 계산하므로, 다른 빛(햇빛, 방 조명)이 섞이면 그만큼 오차가 생깁니다.` }),
      h('p', { class: 'sub', text: '조도 센서 위치와 잎 위치의 밝기 차이, 창유리와 방충망에 의한 감소는 따로 반영하지 않습니다. 판단은 데이터가 ' + pct(d.complete_coverage) + ' 이상인 최근 7일의 평균으로 합니다.' }));
    return [controls, head, stats, sec, notes];
  }
  function plantForm(info) {
    const editing = S.plantEdit === 'new' ? null : info.plants.find(x => x.id === S.plantEdit);
    if (S.plantEdit !== 'new' && !editing) { S.plantEdit = null; return vPlant(); }
    const cur = editing || { name: '', preset: 'foliage', stage: null, device_id: info.sensors[0] ? info.sensors[0].id : '',
      light: info.lights[0].key, watts: null, lamp_count: null };
    const field = (label, control, hint) => h('label', { class: 'field' }, h('span', { text: label }), control, hint || null);
    const num = (value, attrs) => h('input', { type: 'number', inputmode: 'decimal', value: value == null ? '' : value, ...attrs });
    const name = h('input', { type: 'text', maxlength: '40', value: cur.name, required: '', autocomplete: 'off' });
    const preset = h('select', null, info.presets.map(x => h('option', { value: x.key, text: x.label, selected: x.key === cur.preset ? '' : null })));
    const stage = h('select');
    const low = num(editing ? editing.target_low : null, { step: '0.1', min: '0.1', max: '70', required: '' });
    const high = num(editing ? editing.target_high : null, { step: '0.1', min: '0.1', max: '70', required: '' });
    const note = h('small');
    const sensor = h('select', null, h('option', { value: '', text: '선택 안 함' }),
      info.sensors.map(x => h('option', { value: x.id, text: x.name, selected: x.id === cur.device_id ? '' : null })));
    const light = h('select', null, info.lights.map(x => h('option', { value: x.key, selected: x.key === cur.light ? '' : null,
      text: `${x.label} · ${x.factor}${x.estimated ? ' (추정)' : ''}` })));
    const watts = num(cur.watts, { step: '0.1', min: '0', max: '2000' });
    const count = num(cur.lamp_count, { step: '1', min: '0', max: '100', inputmode: 'numeric' });
    const err = h('p', { class: 'err', role: 'alert' });
    const stageField = field('생육 단계', stage, h('small', { text: '단계마다 필요한 빛의 양이 달라 지금 단계를 고릅니다' }));
    const presetOf = () => info.presets.find(x => x.key === preset.value);
    function fillStages(keep) {
      const ps = presetOf();
      stage.replaceChildren(...ps.stages.map(st => h('option', { value: st.key, text: st.label, selected: keep && st.key === cur.stage ? '' : null })));
      stageField.hidden = ps.stages.length < 2;
    }
    function fillTarget() {
      const st = presetOf().stages.find(x => x.key === stage.value);
      if (st) { low.value = st.low; high.value = st.high; }
      note.textContent = st ? (st.estimated ? '추정값입니다. 식물 상태를 보며 고쳐 쓰세요.' : '참고 자료 값입니다. 고쳐 쓸 수 있습니다.') : '목표 DLI를 직접 입력합니다.';
    }
    preset.addEventListener('change', () => { fillStages(false); fillTarget(); });
    stage.addEventListener('change', fillTarget);
    fillStages(true);
    if (editing) note.textContent = TARGET_SOURCE[editing.target_source] + '입니다. 고쳐 쓸 수 있습니다.'; else fillTarget();
    const value = el => (el.value === '' ? null : Number(el.value));
    const save = h('button', { type: 'submit', class: 'primary', text: '저장' });
    const form = h('form', { class: 'pform', novalidate: '' },
      h('h2', { text: editing ? '식물 고치기' : '식물 추가' }),
      field('이름', name),
      field('종류', preset),
      stageField,
      h('div', { class: 'row2' }, field('목표 하한 (mol/m²/일)', low), field('목표 상한', high)), note,
      field('조도 센서', sensor, h('small', { text: '식물이 받는 빛을 재는 센서' })),
      field('주 조명 종류', light, h('small', { text: '이 식물이 주로 받는 빛. 숫자는 lux → µmol/m²/s 환산 계수로, 하루 전체에 씁니다' })),
      h('div', { class: 'row2' }, field('와트 (참고)', watts), field('개수 (참고)', count)),
      err,
      h('div', { class: 'actions' }, save,
        h('button', { type: 'button', class: 'ghost', text: '취소', onclick: () => { S.plantEdit = null; render(); } }),
        editing ? h('button', { type: 'button', class: 'ghost danger', text: '삭제', onclick: async () => {
          if (!confirm(`'${editing.name}'을(를) 삭제할까요?`)) return;
          try { await post('/api/plants/delete', { id: editing.id }); S.plantEdit = null; S.plant = null; render(); }
          catch (e) { if (e.message !== 'login') err.textContent = e.message; }
        } }) : null));
    form.addEventListener('submit', async e => {
      e.preventDefault();
      err.textContent = '';
      const body = { name: name.value, preset: preset.value, stage: presetOf().stages.length ? stage.value : null,
        target_low: value(low), target_high: value(high), device_id: sensor.value || null, light: light.value,
        watts: value(watts), lamp_count: value(count) };
      if (editing) body.id = editing.id;
      save.disabled = true;
      try {
        const res = await post('/api/plants/save', body);
        S.plantEdit = null; S.plant = res.plant.id;
        render();
      } catch (ex) {
        if (ex.message !== 'login') err.textContent = ex.message;
        save.disabled = false;
      }
    });
    later(() => name.focus());
    return [form];
  }

  // load 는 저장된 값 그대로 받고, 화면에서만 코어 수로 나눈 % 로 보여 준다 (100% 를 넘을 수 있다)
  let cores = 1;
  const loadToPct = v => (v == null ? null : v * 100 / cores);
  const loadPct = v => (v == null ? '—' : fmt(loadToPct(v)) + '%');
  function systemSections(sys) {
    cores = (sys && sys.cpu_count) || 1;
    const head = section('Raspberry Pi', '5초 간격');
    if (!sys || !sys.available) {
      head.append(empty('시스템 기록 없음', 'stcollector-sysmon 서비스가 실행되면 표시'));
      return [head];
    }
    const c = sys.current, out = [head];
    if (c) {
      const caps = c.capabilities || {};
      const uptime = c.uptime_s == null ? '—' : duration(c.uptime_s);
      head.append(h('div', { class: 'stats' },
        sys.ref
          ? stat('CPU 온도 (' + sys.ref.name + ')', fmt(c.temp_c, 1) + ' (' + fmt(sys.ref.temp_c, 1) + ') °C',
            sys.ref.temp_c == null ? sys.ref.name + ' 최근 보고 없음' : null)
          : stat('CPU 온도', c.temp_c != null ? fmt(c.temp_c, 1) + ' °C' : '—'),
        stat('CPU 클럭', c.freq_mhz != null ? fmt(c.freq_mhz) + ' MHz' : '—'),
        stat('CPU Load (1분)', loadPct(c.load1)),
        stat('여유 메모리', c.mem_avail_mb != null ? fmt(c.mem_avail_mb) + ' MB' : '—', c.mem_total_mb ? '전체 ' + fmt(c.mem_total_mb) + ' MB' : null),
        stat('디스크 여유', c.disk_free_gb != null ? fmt(c.disk_free_gb, 1) + ' GB' : '—', c.disk_total_gb ? '전체 ' + fmt(c.disk_total_gb, 1) + ' GB' : null),
        stat('가동 시간', uptime)));
      const pills = [c.undervoltage === true ? statusPill('전압 부족', 'bad') : c.undervoltage === false ? statusPill('전압 정상', 'on') : statusPill('전압 읽기 불가', 'warn')];
      (c.active || []).filter(k => k !== 'undervoltage').forEach(k => pills.push(statusPill(EVENT_LABELS[k] || k, k === 'overheat' ? 'bad' : 'warn')));
      head.append(h('div', { class: 'legend' }, pills));
      if (!caps.throttle_bits) head.append(h('p', { class: 'sub', text: '이 기기는 전압 부족만 읽을 수 있어 스로틀링은 표시 안 됨' }));
      if (c.stale) head.append(h('p', { class: 'sub', text: `현재값 갱신 멈춤 (마지막 ${stamp(c.ts_ms)}) · 서비스 상태 확인 필요` }));
      if (c.top && c.top.length) {
        const top = section('최근 60초 CPU 사용 프로세스');
        top.append(table(['프로세스', 'CPU 초', '점유율'], c.top.map(p => [p.name, fmt(p.cpu_s, 1), fmt(p.pct, 1) + '%']), i => i > 0));
        out.push(top);
      }
    } else {
      head.append(h('p', { class: 'sub', text: '현재값 파일 없음 · 모니터 중단 또는 재부팅 직후' }));
    }

    const q = sys.series, period = S.sysPeriod;
    const oneHour = period === '1h', periodLabel = oneHour ? '1시간 보기' : '24시간 보기';
    const charts = section(periodLabel, (oneHour ? '1분 평균' : '5분 평균, 14일보다 전은 1시간 평균') + ' · 온도의 띠는 최대~최소');
    charts.append(h('div', { class: 'controls' }, seg('sysPeriod', SYS_PERIODS, '기간')));
    out.push(charts);
    if (q.temp_avg.some(v => v != null)) {
      const g = Charts.pan({
        view: sys.view_ms, first: sysChunk(sys), range: rangeText(true),
        load: end => api('/api/system', withEnd(sysParams({ period }), end)).then(sysChunk), merge: mergeSystem,
      });
      later(() => g.start());
      charts.append(g.bar);
      const key = q.undervolt_s.some(v => v > 0) ? h('div', { class: 'legend' }, legendBox('var(--shade)', '전압 부족 구간')) : null;
      const wide = (m, i) => (i + 1 < m.buckets.length ? m.buckets[i + 1] : m.xend) - m.buckets[i] > m.bucket_ms;
      const base = m => ({
        xs: m.buckets, xend: m.xend, x: i => minuteTick(m.buckets[i]), ...TIME_TICKS,
        tip: i => stamp(m.buckets[i]) + (wide(m, i) ? ' · 1시간 평균' : ''), shade: i => m.undervolt_s[i] > 0,
        extra: i => (m.undervolt_s[i] > 0 ? [{ key: '전압 부족', value: m.undervolt_s[i] + '초' }] : []), height: W => (W < 520 ? 150 : 180),
      });
      const chart = (title, label, pick, opts) => {
        const sec = section(title, opts.sub), host = chartHost();
        if (opts.legend) sec.append(opts.legend);
        later(() => g.add(host, m => {
          const series = opts.series ? opts.series(m)
            : [{ name: label, color: 'ink', avg: pick(m), coverage: m.coverage, min: opts.min ? m.temp_min : null, max: opts.min ? m.temp_max : null }];
          return { ...base(m), series, band: !!opts.min, unit: opts.unit, digits: opts.digits, domain: opts.domain && opts.domain(m),
            aria: `${title} 차트, ${periodLabel}. 옆으로 끌면 이전 기간. 값은 아래 표로도 볼 수 있습니다.` };
        }, title));
        sec.append(host);
        return sec;
      };
      const loadOf = m => m.load.map(loadToPct);
      if (key) charts.append(key);
      const ref = sys.ref, refColor = ref ? ((refSensors().find(x => x.id === ref.id) || {}).color ?? null) : null;
      const tempChart = ref
        ? chart('CPU 온도', null, null, { min: true, unit: '°C', digits: 1, sub: ref.name + ' 온도와 함께',
          legend: h('div', { class: 'legend' }, legendLine(color('ink'), 'CPU'), legendLine(color(refColor), ref.name)),
          series: m => [{ name: 'CPU', color: 'ink', avg: m.temp_avg, coverage: m.coverage, min: m.temp_min, max: m.temp_max },
            { name: ref.name, color: refColor, avg: m.ref_temp, coverage: null, min: null, max: null }] })
        : chart('CPU 온도', '온도', m => m.temp_avg, { min: true, unit: '°C', digits: 1, sub: '설정에서 비교할 방 온도를 고르면 함께 표시' });
      out.push(tempChart,
        chart('CPU 클럭', 'CPU 클럭', m => m.freq, { unit: 'MHz', digits: 0 }),
        chart('CPU Load', 'CPU Load', loadOf, { unit: '%', digits: 0, sub: '100% 초과는 CPU를 기다리는 작업이 있다는 뜻',
          domain: m => [0, Math.max(100, ...loadOf(m).filter(v => v != null))] }));
      // 코어별 사용률은 한 차트에 겹쳐 그린다. 꺼진 코어(maxcpus)는 기록이 없어 빠진다
      const coreIds = Object.keys(q.cpu_cores || {});
      if (coreIds.length) {
        const coreSeries = m => Object.keys(m.cpu_cores).sort((a, b) => a - b)
          .map((c, j) => ({ name: '코어 ' + c, color: j, avg: m.cpu_cores[c], coverage: null, min: null, max: null }));
        out.push(chart('코어별 CPU 사용률', null, null, {
          unit: '%', digits: 1, domain: () => [0, 100], series: coreSeries,
          sub: coreIds.length > 1 ? null : '켜진 코어 1개',
          legend: coreIds.length > 1 ? h('div', { class: 'legend' }, coreIds.map((c, j) => legendLine(color(j), '코어 ' + c))) : null,
        }));
      }
      out.push(tableView(() => {  // 지금 보이는 구간만
        const m = g.merged, load = loadOf(m);
        return table(['시각', ref ? '온도 °C (' + ref.name + ')' : '온도 °C', 'CPU 클럭 MHz', 'CPU Load %', 'CPU 사용률 %', '전압 부족 초'],
          visibleIndex(m.buckets, m.xend, g).filter(i => m.coverage[i] != null)
            .map(i => [stamp(m.buckets[i]), ref ? fmt(m.temp_avg[i], 1) + ' (' + fmt(m.ref_temp[i], 1) + ')' : fmt(m.temp_avg[i], 1),
              fmt(m.freq[i]), fmt(load[i]), fmt(m.cpu[i], 1), m.undervolt_s[i]]), i => i > 0);
      }, true));
    } else {
      charts.append(empty('이 기간 기록 없음', '모니터가 기록을 남기면 표시'));
    }
    const log = section('이벤트 로그', '행을 누르면 시작 직전 60초의 프로세스 표시');
    log.append(sys.events.length ? h('div', { class: 'events' }, sys.events.map(eventRow)) : h('p', { class: 'sub', text: '기록된 이벤트 없음' }));
    out.push(log);
    return out;
  }
  // ---- 지금 수집 (대시보드 → 수집기 요청) ---------------------------------------------
  // 웹은 요청만 남기고 수집기가 몇 초 안에 알아채 처리한다. 진행 중에는 이 상자만 몇 초마다 다시 읽는다.
  const hms = t => hm(t) + ':' + pad(kst(t).getUTCSeconds());
  const COLLECT_STATE = { running: ['진행 중', 'warn'], done: ['성공', 'on'], failed: ['실패', 'bad'] };
  function collectBox() {
    const box = h('div', { class: 'collect' });
    let timer = null, fetchedAt = 0;
    async function load() {
      clearTimeout(timer);
      if (!box.isConnected && timer !== null) return;  // 다른 탭으로 옮겨 가면 멈춘다
      let d;
      try { d = await api('/api/collect-now'); fetchedAt = Date.now(); } catch (e) { if (e.message !== 'login') box.replaceChildren(h('p', { class: 'sub', text: '상태를 읽지 못했습니다' })); return; }
      if (!d.available) { box.replaceChildren(); return; }
      draw(d);
      timer = setTimeout(load, d.busy ? 3000 : 30000);
    }
    function lastLine(k) {
      const r = k.last;
      if (!r) return h('small', { text: '아직 요청한 적 없음' });
      const st = COLLECT_STATE[r.state] || [r.state, ''];
      const parts = [`요청 ${hms(r.requested_ms)}`, r.started_ms ? `시작 ${hms(r.started_ms)}` : null, r.finished_ms ? `완료 ${hms(r.finished_ms)}` : null];
      if (r.state === 'done') {
        if (r.new_devices) parts.push(r.new_devices.length ? `새 기기 ${r.new_devices.length}개 (${r.new_devices.join(', ')})` : '새 기기 없음');
        if (r.devices != null && k.kind === 'devices') parts.push(`수집 대상 ${r.devices}개`);
        parts.push(`저장 ${fmt(r.inserted || 0)}건`);
      }
      if (r.message) parts.push(r.message);
      return h('small', null, statusPill(st[0], st[1]), ' ', stamp(r.requested_ms).slice(0, 5) + ' · ' + parts.filter(Boolean).join(' · '));
    }
    function draw(d) {
      const now = d.now_ms + (Date.now() - fetchedAt);
      const rows = d.kinds.map(k => {
        const wait = k.next_allowed_ms - now;
        const busyHere = d.busy && d.busy.kind === k.kind;
        const hint = busyHere ? (d.busy.state === 'pending' ? `수집기가 알아채기를 기다리는 중 (요청 ${hms(d.busy.since_ms)})` : `처리 중 · 시작 ${hms(d.busy.since_ms)}`)
          : d.busy ? '다른 요청이 끝난 뒤 가능'
            : wait > 0 ? `약 ${k.estimate_s}초 걸림 · 다음 가능 ${hms(k.next_allowed_ms)}`
              : `약 ${k.estimate_s}초 걸림 · 지금 가능`;
        const err = h('p', { class: 'err', role: 'alert' });
        const btn = h('button', { type: 'button', class: 'primary', text: k.label, disabled: d.busy || wait > 0 ? '' : null,
          onclick: async () => {
            btn.disabled = true; err.textContent = '';
            try { await post('/api/collect-now/request', { kind: k.kind }); }
            catch (e) { if (e.message !== 'login') err.textContent = e.message; }
            load();
          } });
        return h('div', { class: 'collect-row' }, h('div', { class: 'collect-btn' }, btn, h('small', { text: hint })), lastLine(k), err);
      });
      box.replaceChildren(...rows,
        h('p', { class: 'sub', text: `최소 간격: 기기 목록 ${d.kinds[0].min_interval_s / 60}분, 측정값 ${d.kinds[1].min_interval_s / 60}분 · 수집기가 ${d.poll_s}초마다 요청을 확인 · 기기는 제어하지 않고 읽기만 합니다` }));
    }
    later(load);
    return box;
  }

  async function vStatus() {
    const [d, sys] = await Promise.all([api('/api/status'), api('/api/system', sysParams({ period: S.sysPeriod })).catch(e => { if (e.message === 'login') throw e; return null; })]);
    const token = d.auth_state === 'reauth_required' ? statusPill('재인증 필요', 'bad')
      : d.auth_state === 'ok' ? statusPill('정상', 'on') : '수집 시작 전';
    const rows = [
      ['프로그램 버전', meta.version],
      ['수집 방식', d.mode === 'history' ? '이벤트 이력' : d.mode === 'status' ? '상태 조회' : '수집 시작 전'],
      ['마지막 수집', d.last_ok_ms ? `${stamp(d.last_ok_ms)} (${ago(d.last_ok_ms)})` : '—'],
      ['마지막 집계', d.rollup_finished_ms ? `${stamp(d.rollup_finished_ms)} (${ago(d.rollup_finished_ms)})` : '아직 없음'],
      ['SmartThings 인증', token],
      ['디스크', `사용 ${fmt(d.disk.used / GB, 1)}GB / 전체 ${fmt(d.disk.total / GB, 1)}GB`],
      ['DB 크기', `${fmt(d.disk.db_bytes / 1048576, 1)}MB`],
      ['최근 수집 오류', d.last_error_ms ? `${stamp(d.last_error_ms)}: ${d.last_error || ''}` : '없음'],
    ];
    const main = table(['항목', '값'], rows);
    const gaps = section('수집 공백', '최근 14일, 온습도·조도 센서가 모두 조용했던 시간');
    gaps.append(d.gaps.length ? table(['시작', '끝', '길이'], d.gaps.map(g => [stamp(g.start), stamp(g.end), g.hours + '시간']), i => i === 2)
      : h('p', { class: 'sub', text: d.closed_until ? '최근 14일 공백 없음' : '집계가 시작되면 표시' }));
    const sensors = section('센서별 마지막 보고');
    const low = b => b != null && b < 20;
    sensors.append(d.devices.length ? table(['기기', '방', '마지막 보고', '배터리'], d.devices.map(x => [x.pending ? h('span', null, x.name, ' ', statusPill('첫 집계 전', 'warn')) : x.name, x.room || '—', `${stamp(x.last_ms)} (${ago(x.last_ms)})`,
      x.battery == null ? '—' : low(x.battery) ? statusPill(`${fmt(x.battery)}% 교체 권장`, 'warn') : fmt(x.battery) + '%']), i => i === 3)
      : h('p', { class: 'sub', text: '아직 보고한 센서 없음' }));
    const now = section('지금 수집', '새 기기를 SmartThings에 추가했거나 최신 값을 바로 보고 싶을 때. 평소에는 5분마다, 기기 목록은 하루에 한 번 자동으로 읽습니다');
    now.append(collectBox());
    return [...systemSections(sys), section('수집'), main, now, gaps, sensors];
  }

  // ---- 틀 -------------------------------------------------------------------------
  const VIEWS = { summary: vSummary, trend: vTrend, air: vAir, lux: vLux, plant: vPlant, occ: vOcc, plug: vPlug, net: vNet, status: vStatus };
  let token = 0;
  async function render() {
    const me = ++token;
    view.classList.add('busy');
    afterMount.length = 0;
    let nodes;
    try {
      nodes = await VIEWS[S.tab]();
    } catch (e) {
      if (e.message === 'login') return;
      nodes = [empty('데이터를 불러오지 못했습니다', '잠시 후 다시 시도해 주세요')];
    }
    if (me !== token) return;
    view.replaceChildren(...nodes.filter(Boolean));
    view.classList.remove('busy');
    afterMount.splice(0).forEach(fn => fn());
    renderTabs();
  }
  function renderTabs() {
    $('tabs').replaceChildren(...TABS.map(([v, t]) => h('a', { href: '#' + v, text: t, 'aria-current': S.tab === v ? 'page' : null })));
  }
  function route() {
    const tab = location.hash.slice(1);
    S.tab = VIEWS[tab] ? tab : 'summary';
    renderTabs();
    window.scrollTo(0, 0);
    render();
  }
  function warnIcon() {
    const NS = 'http://www.w3.org/2000/svg', svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('width', 15); svg.setAttribute('height', 15); svg.setAttribute('viewBox', '0 0 16 16'); svg.setAttribute('aria-hidden', 'true');
    [['M8 1.6L15 14H1z', 1.5], ['M8 6.4v3.8M8 11.8v.6', 1.6]].forEach(([d, w]) => {
      const p = document.createElementNS(NS, 'path'); p.setAttribute('d', d); p.setAttribute('fill', 'none');
      p.setAttribute('stroke', 'currentColor'); p.setAttribute('stroke-width', w); p.setAttribute('stroke-linejoin', 'round'); p.setAttribute('stroke-linecap', 'round');
      svg.appendChild(p);
    });
    return svg;
  }
  async function loadMeta() {
    meta = await api('/api/meta');
    $('footer').textContent = `stcollector ${meta.version}`;
    $('alerts').replaceChildren(...meta.alerts.map(a => h('div', { class: 'alert' + (a.level === 'critical' ? ' critical' : '') }, warnIcon(), h('span', { text: (a.level === 'critical' ? '위험: ' : '') + a.text }))));
  }
  function tick() {
    const d = kst(Date.now());
    $('clock').textContent = `${d.getUTCMonth() + 1}월 ${d.getUTCDate()}일 ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} KST`;
  }

  // ---- 테마 -----------------------------------------------------------------------
  const THEMES = [['auto', '자동'], ['light', '라이트'], ['dark', '다크']];
  let theme = 'auto';
  try { theme = localStorage.getItem('theme') || 'auto'; } catch (e) { /* 저장 불가 환경 */ }
  function applyTheme() {
    if (theme === 'auto') document.documentElement.removeAttribute('data-theme');
    else document.documentElement.setAttribute('data-theme', theme);
    Charts.resetTheme();
  }

  // ---- 설정 창 --------------------------------------------------------------------
  const dialog = $('settings-dialog');
  let dirtyTheme = false, dirtyLayout = false, dirtyRef = false;
  function changeLayout(next, focus) {
    layout = next;
    dirtyLayout = true;
    saveLayout();
    renderSettings(focus);
  }
  function layoutRow(item, i) {
    const label = SUMMARY_BLOCKS.find(b => b[0] === item.id)[1];
    const move = (dir, word) => {
      const j = i + dir, edge = j < 0 || j >= layout.length;
      return h('button', { type: 'button', class: 'ghost', text: word, disabled: edge ? '' : null, 'aria-label': `${label} ${word}로`,
        'data-move': item.id + ':' + dir,
        onclick: () => {
          const next = layout.slice();
          [next[i], next[j]] = [next[j], next[i]];
          changeLayout(next, item.id + ':' + dir);
        } });
    };
    return h('li', null,
      h('label', null,
        h('input', { type: 'checkbox', checked: item.on ? '' : null,
          onchange: e => changeLayout(layout.map(x => (x.id === item.id ? { id: x.id, on: e.target.checked } : x))) }),
        h('span', { text: label })),
      h('div', { class: 'move' }, move(-1, '위'), move(1, '아래')));
  }
  function renderSettings(focus) {
    dialog.replaceChildren(h('div', { class: 'settings-body' },
      h('h2', { id: 'settings-title', text: '화면 설정' }),
      h('div', { class: 'sec' },
        h('h3', { text: '화면 모드' }),
        h('div', { class: 'seg', role: 'group', 'aria-label': '화면 모드' }, THEMES.map(([v, t]) => h('button', {
          type: 'button', 'aria-pressed': String(theme === v), text: t,
          onclick: () => {
            theme = v;
            dirtyTheme = true;
            try { localStorage.setItem('theme', theme); } catch (e) { /* 무시 */ }
            applyTheme();
            renderSettings();
          } })))),
      h('div', { class: 'sec' },
        h('h3', { text: '상태 탭 비교 온도' }),
        h('p', { class: 'sub', text: 'RPi가 놓인 곳의 온도를 CPU 온도와 함께 봅니다. 이 브라우저에만 저장됩니다.' }),
        h('select', { 'aria-label': '비교 온도 센서',
          onchange: e => {
            refTemp = e.target.value;
            dirtyRef = true;
            try { localStorage.setItem(REF_KEY, refTemp); } catch (err) { /* 무시 */ }
          } },
          h('option', { value: '', text: '표시 안 함', selected: refSensor() ? null : '' }),
          refSensors().map(x => h('option', { value: x.id, text: x.name, selected: x.id === refTemp ? '' : null })))),
      h('div', { class: 'sec' },
        h('h3', { text: '요약 탭 항목' }),
        h('p', { class: 'sub', text: '위에서부터 이 순서로 표시합니다. 이 브라우저에만 저장됩니다.' }),
        h('ol', { class: 'layout-list' }, layout.map(layoutRow))),
      h('div', { class: 'settings-foot' },
        h('button', { type: 'button', class: 'ghost', text: '요약 항목 기본값으로', onclick: () => changeLayout(defaultLayout()) }),
        h('button', { type: 'button', class: 'primary', text: '닫기', onclick: closeSettings }))));
    if (focus) {
      const b = dialog.querySelector(`[data-move="${focus}"]`);
      if (b && !b.disabled) b.focus();
      else dialog.querySelector(`[data-move^="${focus.split(':')[0]}:"]:not([disabled])`).focus();
    }
  }
  $('settings').addEventListener('click', () => { renderSettings(); dialog.showModal(); });
  // 닫을 때 한 번만 다시 그린다 (RPi API 호출 수 절약). Esc는 close 이벤트로 들어온다.
  function applySettings() {
    if (dirtyTheme || (dirtyLayout && S.tab === 'summary') || (dirtyRef && S.tab === 'status')) render();
    dirtyTheme = dirtyLayout = dirtyRef = false;
  }
  function closeSettings() { dialog.close(); applySettings(); }
  dialog.addEventListener('click', e => { if (e.target === dialog) closeSettings(); });
  dialog.addEventListener('close', applySettings);

  window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => {
    if (theme === 'auto') { Charts.resetTheme(); render(); }
  });

  let lastWidth = 0, raf = 0;
  new ResizeObserver(entries => {
    const w = Math.round(entries[0].contentRect.width);
    if (w === lastWidth) return;
    lastWidth = w;
    cancelAnimationFrame(raf);
    raf = requestAnimationFrame(() => view.querySelectorAll('.chart').forEach(c => c._draw && c._draw()));
  }).observe(view);

  window.addEventListener('hashchange', route);
  applyTheme(); tick(); setInterval(tick, 20000);
  setInterval(() => loadMeta().catch(() => {}), 300000);
  loadMeta().catch(() => {}).finally(() => {
    if (!meta) meta = { sensors: { illuminance: [], occupancy: [], temperature: [], humidity: [] }, alerts: [] };
    route();
  });
})();
