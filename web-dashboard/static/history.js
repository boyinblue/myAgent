// History 탭: 가족 인생 연표.
// 왼쪽에 사람마다 세로선 하나(위가 옛날, 아래가 오늘), 등록한 시점은 선 위의 점.
// 점에서 오른쪽 빈 공간으로 선을 이어 대표사진 카드를 놓습니다.
// 카드가 겹치지 않도록 시점이 몰린 때는 간격을 벌리고, 긴 공백은 줄입니다. 그래서 연도 눈금 간격이 일정하지 않습니다.
// dashboard.html 의 공용 함수(readApiJson, escapeHtml, photoImgUrl, openPhotoViewer, switchTab)를 씁니다.

(() => {
  const PX_PER_YEAR = 60;
  const MAX_GAP = 220;
  const narrow = window.matchMedia('(max-width: 768px)');
  const $ = (id) => document.getElementById(id);

  const state = { data: null, hidden: new Set(), form: null, modalMode: null, pickToken: 0 };

  async function api(path, method = 'GET', body) {
    const send = () => fetch(`/api/history${path}`, body === undefined ? { method }
      : { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    let resp = await send();
    let data = await readApiJson(resp, { authResync: false });
    if (method !== 'GET' && resp.status === 403 && data.code === 'admin_required') {
      // 열람은 로그인한 사람 누구나, 시점·인물 등록/수정/삭제는 관리자만 — 로그인 창을 띄우고 성공하면 이어서 저장합니다
      if (await adminLogin('가족 연표에 시점을 등록·수정·삭제하려면 관리자 로그인이 필요합니다.')) {
        resp = await send();
        data = await readApiJson(resp, { authResync: false });
      }
    }
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    return data;
  }

  async function load() {
    try {
      state.data = await api('');
      render();
    } catch (e) {
      $('historyGraph').innerHTML = `<p class="history-error">불러오지 못했습니다: ${escapeHtml(e.message)}</p>`;
    }
  }

  // ---------------------------------------------------------------- 날짜

  // '2015', '2015-3', '2015.03.01' → [2015, 3, 1] 처럼 적힌 데까지만. 형식이 다르면 null
  function dateParts(text) {
    const m = String(text || '').trim().match(/^(\d{4})(?:[-./년\s]+(\d{1,2}))?(?:[-./월\s]+(\d{1,2}))?[년월일.\s]*$/);
    return m && m.slice(1).filter(Boolean).map(Number);
  }

  // 소수 연도 (2015-07-01 → 약 2015.5)
  function yearOf(text) {
    const [y, m = 1, d = 1] = dateParts(text);
    return y + (m - 1 + (d - 1) / 31) / 12;
  }

  function dateLabel(text) {
    const [y, m, d] = dateParts(text);
    return `${y}년${m ? ` ${m}월` : ''}${d ? ` ${d}일` : ''}`;
  }

  // 만 나이. 생일이나 시점을 연도까지만 알면 틀릴 수 있어 '약'을 붙입니다. 자동차는 출고일부터의 경과를 씁니다
  function ageLabel(birth, when, kind = 'person') {
    if (kind === 'car') return carAgeLabel(birth, when);
    if (!birth || yearOf(when) < yearOf(birth)) return '';
    const [b, w] = [dateParts(birth), dateParts(when)];
    const n = Math.min(b.length, w.length);
    const before = b.slice(1, n).join() !== w.slice(1, n).join() && (w[1] < b[1] || (w[1] === b[1] && w[2] < b[2]));
    const exact = n === 3 || (n === 2 && b[1] !== w[1]);
    const age = Math.max(0, w[0] - b[0] - (before ? 1 : 0));
    return ` · ${exact ? '만' : '약'} ${age}세`;
  }

  // 자동차 연식: 출고일부터 시점까지 경과 (' · 출고 2년차', ' · 출고 5개월')
  function carAgeLabel(birth, when) {
    if (!birth || yearOf(when) < yearOf(birth)) return '';
    const [b, w] = [dateParts(birth), dateParts(when)];
    const months = Math.max(0, (w[0] - b[0]) * 12 + ((w[1] || 1) - (b[1] || 1)));
    if (months >= 12) return ` · 출고 ${Math.floor(months / 12)}년차`;
    if (months > 0) return ` · 출고 ${months}개월`;
    return ' · 출고';
  }

  // ---------------------------------------------------------------- 그래프

  // 세로선 이름표·좁은 화면용 짧은 이름. 사람은 끝 두 글자('박세진' → '세진'),
  // 자동차는 '자동차' → '차', 그 밖에는 앞쪽 세 글자까지('GLC220d' → 'GLC', '아반떼' → '아반떼')
  const SHORT_NAMES = { '자동차': '차' };
  function shortName(name, kind = 'person') {
    const text = String(name || '').trim();
    if (SHORT_NAMES[text]) return SHORT_NAMES[text];
    if (kind === 'car') return text.replace(/\s+/g, '').slice(0, 3) || '차';
    return text.slice(-2);
  }

  function render() {
    const { people, events } = state.data;
    $('historyPeople').innerHTML = people.map((p) => `<button type="button" class="history-person" data-person="${p.id}"
      style="--c:${p.color}" aria-pressed="${!state.hidden.has(p.id)}" title="눌러서 보이기·숨기기">${escapeHtml(p.name)}</button>`).join('');

    const lanes = people.filter((p) => !state.hidden.has(p.id));
    const shown = events.filter((e) => e.people.some((id) => !state.hidden.has(id)));
    const box = $('historyGraph');
    if (!lanes.length) {
      box.innerHTML = '<p class="home-empty">위에서 볼 항목을 골라 주세요.</p>';
      return;
    }

    const small = narrow.matches;
    const cardH = small ? 116 : 136;
    const laneGap = small ? 24 : 40;
    const x0 = small ? 52 : 70;
    const laneX = new Map(lanes.map((p, i) => [p.id, x0 + i * laneGap]));
    const cardX = x0 + (lanes.length - 1) * laneGap + (small ? 24 : 64);
    const headH = 30;

    // 시각 → 세로 위치
    const now = new Date();
    const END_LABEL_H = 24;   // 말소한 자동차의 오른쪽 이름표가 차지하는 높이
    const HAD_END = (p) => p.end_date && (!p.birth || yearOf(p.end_date) >= yearOf(p.birth));
    const rank = (a) => (a.event ? 1 : a.end ? 2 : 0);
    const anchors = [
      ...lanes.filter((p) => p.birth).map((p) => ({ t: yearOf(p.birth), birth: p.id })),
      ...shown.map((e) => ({ t: yearOf(e.date), event: e })),
      // 말소일이 있는 자동차는 그날 선이 끝나고 '말소 · 날짜' 이름표를 붙입니다
      ...lanes.filter(HAD_END).map((p) => ({ t: yearOf(p.end_date), end: p.id })),
    ].sort((a, b) => a.t - b.t || rank(a) - rank(b));
    let y = headH + cardH / 2;
    let prev = null;
    let floor = -Infinity;   // 오른쪽(카드·말소 이름표) 칸에서 이미 쓴 맨 아래
    for (const a of anchors) {
      if (prev) y += Math.min(MAX_GAP, (a.t - prev.t) * PX_PER_YEAR);
      if (a.event) {
        y = Math.max(y, floor + 14 + cardH / 2);
        floor = y + cardH / 2;
      } else if (a.end) {
        y = Math.max(y, floor + 10 + END_LABEL_H / 2);
        floor = y + END_LABEL_H / 2;
      }
      a.y = y;
      prev = a;
    }
    const nowT = now.getFullYear() + (now.getMonth() + (now.getDate() - 1) / 31) / 12;
    const end = { t: nowT, y: prev ? y + Math.max(cardH / 2 + 24, Math.min(MAX_GAP, (nowT - prev.t) * PX_PER_YEAR)) : headH + 220 };
    anchors.push(end);
    const height = end.y + 30;

    const svg = [];
    // 연도 눈금: 두 시점 사이를 고르게 나눕니다
    let lastTick = -Infinity;
    for (let i = 1; i < anchors.length; i++) {
      const [a, b] = [anchors[i - 1], anchors[i]];
      for (let yr = Math.ceil(a.t); yr <= b.t && b.t > a.t; yr++) {
        const ty = a.y + (yr - a.t) / (b.t - a.t) * (b.y - a.y);
        if (ty - lastTick < 24 || end.y - ty < 20) continue;
        lastTick = ty;
        svg.push(`<text class="tick" x="${small ? 34 : 44}" y="${ty + 4}">${yr}</text>
          <line class="tick" x1="${small ? 37 : 49}" x2="${cardX - 14}" y1="${ty}" y2="${ty}"/>`);
      }
    }
    svg.push(`<text class="tick now" x="${small ? 34 : 44}" y="${end.y + 4}">오늘</text>`);

    const endLabels = [];
    for (const p of lanes) {
      const x = laneX.get(p.id);
      const start = anchors.find((a) => a.birth === p.id);
      const stop = anchors.find((a) => a.end === p.id);
      const top = start ? start.y : headH;
      const bottom = stop ? stop.y : end.y;
      svg.push(`<text class="lane" x="${x}" y="18" fill="${p.color}">${escapeHtml(shortName(p.name, p.kind))}</text>
        <line class="lane${start ? '' : ' unknown'}" x1="${x}" x2="${x}" y1="${top}" y2="${bottom}" stroke="${p.color}"/>`
        + (stop ? '' : `\n        <circle cx="${x}" cy="${end.y}" r="3" fill="${p.color}"/>`));
      if (start) svg.push(`<circle class="birth" cx="${x}" cy="${top}" r="6" stroke="${p.color}"><title>${escapeHtml(p.name)} ${p.kind === 'car' ? '출고' : '태어남'} ${dateLabel(p.birth)}</title></circle>`);
      if (stop) {
        // 선의 끝: 마름모 마커와 '말소 · YYYY-MM-DD' 이름표 (운행을 마친 자동차)
        svg.push(`<rect class="lane-end" x="${x - 5}" y="${stop.y - 5}" width="10" height="10" rx="2" fill="${p.color}" transform="rotate(45 ${x} ${stop.y})"><title>${escapeHtml(p.name)} 말소 ${dateLabel(p.end_date)}</title></rect>`);
        endLabels.push(`<span class="history-end-label" style="left:${x + 10}px;top:${stop.y}px;color:${p.color}">말소 · ${escapeHtml(p.end_date)}</span>`);
      }
    }

    const person = new Map(people.map((p) => [p.id, p]));
    const cards = [];
    for (const { event: e, y: ey } of anchors.filter((a) => a.event)) {
      const on = e.people.filter((id) => laneX.has(id));
      const color = on.length === 1 ? person.get(on[0]).color : '#64748b';
      svg.push(`<line class="leader" x1="${laneX.get(on[0])}" x2="${cardX}" y1="${ey}" y2="${ey}" stroke="${color}"/>`);
      for (const id of on) svg.push(`<circle class="dot" cx="${laneX.get(id)}" cy="${ey}" r="7" fill="${person.get(id).color}"><title>${escapeHtml(e.title)}</title></circle>`);
      const photo = e.photo
        ? `<button type="button" class="history-photo" data-photo="${e.photo.id}" title="사진 크게 보기"><img loading="lazy" src="${photoImgUrl(e.photo.id, 's', e.photo.rotation)}" alt="${escapeHtml(e.title)} 대표사진"></button>` : '';
      cards.push(`<article class="history-card" data-event="${e.id}" style="--c:${color};left:${cardX}px;top:${ey - cardH / 2}px;height:${cardH}px">
        ${photo}<div class="history-copy">
          <div class="history-date">${small ? dateParts(e.date).join('.') : dateLabel(e.date)}<button type="button" data-edit="${e.id}" aria-label="${escapeHtml(e.title)} 고치기">✏️</button></div>
          <b title="${escapeHtml(e.title)}">${escapeHtml(e.title)}</b>
          <div class="history-who">${e.people.map((id) => person.get(id)).map((p) => `<span style="color:${p.color}">${small ? escapeHtml(shortName(p.name, p.kind)) + ageLabel(p.birth, e.date, p.kind).replace(/ · (만|약|출고)/, '') : escapeHtml(p.name) + ageLabel(p.birth, e.date, p.kind)}</span>`).join(' ')}</div>
          ${e.note ? `<p title="${escapeHtml(e.note)}">${escapeHtml(e.note)}</p>` : ''}</div></article>`);
    }
    const empty = shown.length ? '' : `<div class="history-empty" style="left:${cardX}px">
      <p>아직 등록된 시점이 없습니다.</p><p>태어난 날, 결혼, 입학, 이사처럼 남기고 싶은 시점을 등록해 보세요.<br>Photos 탭에서 사진을 크게 열고 "📍 History에 등록"을 눌러도 됩니다.</p>
      <button type="button" data-new>＋ 시점 등록</button></div>`;
    box.innerHTML = `<div class="history-canvas" style="height:${height}px"><svg width="${cardX}" height="${height}" aria-hidden="true">${svg.join('')}</svg>${cards.join('')}${endLabels.join('')}${empty}</div>`;
  }

  function reveal(eventId) {
    const card = document.querySelector(`.history-card[data-event="${eventId}"]`);
    if (!card) return;
    card.scrollIntoView({ block: 'center' });
    card.classList.add('flash');
    setTimeout(() => card.classList.remove('flash'), 1600);
  }

  // ---------------------------------------------------------------- 등록·수정 창

  const modal = $('historyModal');

  function openModal(html) {
    modal.innerHTML = `<form class="history-form">${html}</form>`;
    modal.style.display = 'flex';
  }

  function closeModal() {
    modal.style.display = 'none';
    modal.innerHTML = '';
    state.form = null;
    state.modalMode = null;
    state.pickToken++;
  }

  function showError(message) {
    const box = modal.querySelector('.history-error');
    if (box) box.textContent = message;
  }

  async function loadIfNeeded() {
    if (state.data) return true;
    try { state.data = await api(''); return true; } catch (e) { alert('❌ 연표를 불러오지 못했습니다: ' + e.message); return false; }
  }

  // event: 고칠 시점. 새로 등록할 때는 { date, photo } 로 미리 채울 수 있습니다
  async function openForm(event = {}) {
    // 시점 등록·수정은 관리자만: 누르면 로그인 창부터 띄우고, 로그인하면 그대로 폼을 엽니다
    if (typeof ensureAdmin === 'function' && !(await ensureAdmin('가족 연표에 시점을 등록·수정·삭제하려면 관리자 로그인이 필요합니다.'))) return;
    if (!(await loadIfNeeded())) return;
    state.modalMode = 'event';
    state.form = { id: event.id || null, photo: event.photo || null, photoChanged: !event.id && Boolean(event.photo) };
    const picked = new Set(event.people || []);
    const check = (p) => `<label class="history-check" style="--c:${p.color}">
        <input type="checkbox" name="people" value="${p.id}"${picked.has(p.id) ? ' checked' : ''}> ${escapeHtml(p.name)}</label>`;
    const group = (label, list) => list.length ? `<div class="history-check-group"><span class="history-check-label">${label}</span>${list.map(check).join('')}</div>` : '';
    const persons = state.data.people.filter((p) => (p.kind || 'person') !== 'car');
    const cars = state.data.people.filter((p) => (p.kind || 'person') === 'car');
    openModal(`<h3>${event.id ? '시점 고치기' : '시점 등록'}</h3>
      <label>날짜 <input name="date" required autocomplete="off" placeholder="2015-03-01 (2015-03, 2015도 됩니다)" value="${escapeHtml(event.date || '')}"></label>
      <fieldset><legend>어느 선에 놓을까요?</legend>${group('인물', persons)}${group('자동차', cars)}</fieldset>
      <label>제목 <input name="title" required maxlength="100" autocomplete="off" placeholder="결혼, 초등학교 입학" value="${escapeHtml(event.title || '')}"></label>
      <label>설명 <textarea name="note" rows="2" maxlength="2000">${escapeHtml(event.note || '')}</textarea></label>
      <div class="history-pick">
        <div class="history-pick-head"><b>대표사진</b><span class="history-picked"></span></div>
        <div class="history-pick-search"><input name="q" type="search" autocomplete="off" placeholder="비우면 위 날짜의 사진, 검색어를 넣으면 전체에서" aria-label="사진 검색어">
          <button type="button" data-find>찾기</button></div>
        <div class="history-pick-grid"><p class="home-empty">날짜를 적으면 그때 찍은 사진이 나옵니다.</p></div>
      </div>
      <p class="history-error" role="alert"></p>
      <div class="history-buttons">${event.id ? '<button type="button" class="danger" data-delete>삭제</button>' : ''}
        <button type="button" class="sub" data-close>취소</button><button type="submit">저장</button></div>`);
    renderPicked();
    modal.querySelector(event.date ? '[name=title]' : '[name=date]').focus();
    if (event.date) findPhotos(1);
  }

  function renderPicked() {
    const { photo } = state.form;
    modal.querySelector('.history-picked').innerHTML = photo
      ? `<img src="${photoImgUrl(photo.id, 's', photo.rotation)}" alt="고른 사진"><button type="button" class="sub" data-unpick>빼기</button>` : '고르지 않음';
    modal.querySelectorAll('[data-pick]').forEach((b) => b.classList.toggle('on', Boolean(photo) && Number(b.dataset.pick) === photo.id));
  }

  async function findPhotos(page) {
    const form = modal.querySelector('form');
    const grid = modal.querySelector('.history-pick-grid');
    const q = form.q.value.trim();
    const params = new URLSearchParams({ sort: 'taken_asc', per_page: 24, page });
    if (q) {
      params.set('q', q);
    } else {
      const parts = dateParts(form.date.value);
      if (!parts) { grid.innerHTML = '<p class="home-empty">날짜를 적으면 그때 찍은 사진이 나옵니다.</p>'; return; }
      const [y, m, d] = parts;
      const pad = (n) => String(n).padStart(2, '0');
      params.set('from', `${y}-${pad(m || 1)}-${pad(d || 1)}`);
      params.set('to', `${y}-${pad(m || 12)}-${pad(d || new Date(y, m || 12, 0).getDate())}`);
    }
    const token = ++state.pickToken;
    if (page === 1) grid.innerHTML = '<p class="home-empty">찾는 중...</p>';
    try {
      const data = await readApiJson(await fetch(`/api/photos?${params}`));
      if (token !== state.pickToken) return;
      if (data.error) throw new Error(data.error);
      if (page === 1) grid.innerHTML = data.items.length ? '' : '<p class="home-empty">사진이 없습니다. 검색어로 찾아보세요.</p>';
      grid.querySelector('[data-more]')?.remove();
      grid.insertAdjacentHTML('beforeend', data.items.map((it) => `<button type="button" data-pick="${it.id}" data-rotation="${it.rotation}"
          title="${escapeHtml([formatTakenAt(it.taken_at), it.file_name].filter(Boolean).join(' · '))}"><img loading="lazy" src="${photoImgUrl(it.id, 's', it.rotation)}" alt="${escapeHtml(it.file_name || '사진')}"></button>`).join('')
        + (page * 24 < data.total ? `<button type="button" class="more" data-more="${page + 1}">더 보기<br>${page * 24} / ${data.total.toLocaleString()}</button>` : ''));
      renderPicked();
    } catch (e) {
      if (token === state.pickToken) grid.innerHTML = `<p class="history-error">사진을 불러오지 못했습니다: ${escapeHtml(e.message)}</p>`;
    }
  }

  async function saveEvent(form) {
    const { id, photo, photoChanged } = state.form;
    const body = {
      date: form.date.value, title: form.title.value, note: form.note.value,
      people: [...form.querySelectorAll('[name=people]:checked')].map((c) => Number(c.value)),
    };
    if (photoChanged) body.photo_id = photo ? photo.id : null;   // 바꾸지 않았으면 보내지 않아 지금 사진을 지킵니다
    const data = await api(id ? `/events/${id}` : '/events', id ? 'PUT' : 'POST', body);
    // 방금 저장한 시점이 걸러져 안 보이는 일이 없게
    body.people.forEach((p) => state.hidden.delete(p));
    closeModal();
    state.data = data;
    switchTab('history');
    render();
    reveal(data.id);
  }

  async function openPeople() {
    if (typeof ensureAdmin === 'function' && !(await ensureAdmin('인물 이름·생일을 고치려면 관리자 로그인이 필요합니다.'))) return;
    if (!(await loadIfNeeded())) return;
    state.modalMode = 'people';
    const people = state.data.people.filter((p) => (p.kind || 'person') !== 'car');
    openModal(`<h3>인물 설정</h3><p class="home-empty">생일을 넣으면 선이 태어난 날부터 시작하고, 시점마다 나이가 나옵니다.</p>
      ${people.map((p) => `<div class="history-person-row" data-id="${p.id}" style="--c:${p.color}">
        <label>이름 <input name="name" required maxlength="20" autocomplete="off" value="${escapeHtml(p.name)}"></label>
        <label>생일 <input name="birth" autocomplete="off" placeholder="2015-03-01" value="${escapeHtml(p.birth || '')}"></label></div>`).join('')}
      <div class="history-person-row new" style="--c:#94a3b8">
        <label>＋ 인물 추가 <input name="name" maxlength="20" autocomplete="off" placeholder="예: 부모님, 반려동물"></label>
        <label>생일 <input name="birth" autocomplete="off" placeholder="비워도 됩니다"></label></div>
      <p class="history-error" role="alert"></p>
      <div class="history-buttons"><button type="button" class="sub" data-close>취소</button><button type="submit">저장</button></div>`);
  }

  // 자동차 설정: 인물 설정과 같은 모양으로, kind === 'car' 인 선만 고칩니다
  async function openCars() {
    if (typeof ensureAdmin === 'function' && !(await ensureAdmin('자동차 이름·출고일·말소일을 고치려면 관리자 로그인이 필요합니다.'))) return;
    if (!(await loadIfNeeded())) return;
    state.modalMode = 'cars';
    const cars = state.data.people.filter((p) => (p.kind || 'person') === 'car');
    openModal(`<h3>자동차 설정</h3><p class="home-empty">출고·구입일을 넣으면 선이 그때부터 시작하고, 시점마다 연식·경과가 나옵니다. 말소일을 넣으면 그날 선이 끝나고, 비워 두면 운행 중으로 표시합니다.</p>
      ${cars.map((p) => `<div class="history-person-row car" data-id="${p.id}" style="--c:${p.color}">
        <label>차종·이름 <input name="name" required maxlength="20" autocomplete="off" value="${escapeHtml(p.name)}"></label>
        <label>출고일 <input name="birth" autocomplete="off" placeholder="2023-05-01" value="${escapeHtml(p.birth || '')}"></label>
        <label>말소일 <input name="end_date" autocomplete="off" placeholder="비워 두면 운행 중" value="${escapeHtml(p.end_date || '')}"></label></div>`).join('')}
      <div class="history-person-row new car" style="--c:#94a3b8">
        <label>＋ 자동차 추가 <input name="name" maxlength="20" autocomplete="off" placeholder="예: GLC220d, 아반떼"></label>
        <label>출고일 <input name="birth" autocomplete="off" placeholder="비워도 됩니다"></label>
        <label>말소일 <input name="end_date" autocomplete="off" placeholder="비워도 됩니다"></label></div>
      <p class="history-error" role="alert"></p>
      <div class="history-buttons"><button type="button" class="sub" data-close>취소</button><button type="submit">저장</button></div>`);
  }

  // 인물 설정·자동차 설정 저장: 고친 줄은 PUT, 새 줄은 kind 를 붙여 POST
  async function saveLanes(kind) {
    const rows = [...modal.querySelectorAll('.history-person-row')];
    const collect = (r) => {
      const item = { name: r.querySelector('[name=name]').value.trim(), birth: r.querySelector('[name=birth]').value.trim() || null };
      const end = r.querySelector('[name=end_date]');   // 자동차 줄에만 있는 말소일 (비우면 null 로 지웁니다)
      if (end) item.end_date = end.value.trim() || null;
      return item;
    };
    const existing = rows.filter((r) => r.dataset.id).map((r) => ({ id: Number(r.dataset.id), ...collect(r), kind }));
    const added = rows.filter((r) => !r.dataset.id).map(collect).filter((p) => p.name);
    state.data = await api('/people', 'PUT', { people: existing });
    for (const item of added) state.data = await api('/people', 'POST', { ...item, kind });
    closeModal();
    render();
  }

  async function savePeople() { await saveLanes('person'); }

  async function saveCars() { await saveLanes('car'); }

  modal.addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const button = ev.target.querySelector('[type=submit]');
    button.disabled = true;
    showError('');
    try {
      if (state.modalMode === 'event') await saveEvent(ev.target);
      else if (state.modalMode === 'cars') await saveCars();
      else await savePeople();
    } catch (e) {
      showError(e.message);
      button.disabled = false;
    }
  });

  modal.addEventListener('click', async (ev) => {
    const b = ev.target.closest('button');
    if (!b) return;
    if ('close' in b.dataset) closeModal();
    else if ('find' in b.dataset) findPhotos(1);
    else if (b.dataset.more) findPhotos(Number(b.dataset.more));
    else if (b.dataset.pick) {
      Object.assign(state.form, { photo: { id: Number(b.dataset.pick), rotation: Number(b.dataset.rotation) }, photoChanged: true });
      renderPicked();
    } else if ('unpick' in b.dataset) {
      Object.assign(state.form, { photo: null, photoChanged: true });
      renderPicked();
    } else if ('delete' in b.dataset) {
      if (!confirm('이 시점을 연표에서 삭제할까요?\n사진 파일은 지워지지 않습니다.')) return;
      try {
        state.data = await api(`/events/${state.form.id}`, 'DELETE');
        closeModal();
        render();
      } catch (e) { showError(e.message); }
    }
  });
  modal.addEventListener('change', (ev) => { if (ev.target.name === 'date' && !ev.target.form.q.value.trim()) findPhotos(1); });
  modal.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') closeModal();
    if (ev.key === 'Enter' && ev.target.name === 'q') { ev.preventDefault(); findPhotos(1); }
  });

  // ---------------------------------------------------------------- 화면 연결

  $('tab-history').addEventListener('click', (ev) => {
    const b = ev.target.closest('button');
    if (!b) return;
    if (b.dataset.person) {
      const id = Number(b.dataset.person);
      if (!state.hidden.delete(id)) state.hidden.add(id);
      render();
    } else if (b.dataset.photo) openPhotoViewer(Number(b.dataset.photo));
    else if (b.dataset.edit) openForm(state.data.events.find((e) => e.id === Number(b.dataset.edit)));
    else if ('new' in b.dataset) openForm();
    else if ('people' in b.dataset) openPeople();
    else if ('cars' in b.dataset) openCars();
  });
  narrow.addEventListener('change', () => { if (state.data) render(); });

  window.historyTab = { open() { if (!state.data) load(); else render(); }, add: openForm };
})();
