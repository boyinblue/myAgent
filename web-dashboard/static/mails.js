// 📧 메일 탭 (관리자 화면에만 로드됩니다) — Data 디스크의 Mails 폴더를 보여 주고, 관리자가 메일을 지울 수 있습니다.
// 메일 HTML 은 서버가 정리해 주고, 여기서는 스크립트를 막은 iframe(sandbox) 안에만 넣습니다.
// dashboard.html 의 공용 함수(adminSend, escapeHtml, switchTab)를 씁니다.
(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const state = { page: 1, openId: null, openMail: null, listToken: 0, readToken: 0, timer: null };
  const EMPTY_READER = '<p class="mail-empty">왼쪽에서 메일을 고르면 여기에 내용이 나옵니다.</p>';

  const isActive = () => $('tab-mails').classList.contains('active');
  const folderLabel = (name) => name || '기본 폴더';
  const person = (p) => (p.name && p.addr ? `${p.name} <${p.addr}>` : p.name || p.addr);

  function formatSize(bytes) {
    if (bytes < 1024) return `${bytes}B`;
    if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)}KB`;
    return `${(bytes / 1024 / 1024).toFixed(1)}MB`;
  }

  async function get(url) {
    const { resp, data } = await adminSend(url);
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    return data;
  }

  // 고른 값은 그대로 두고 선택지만 새로 채웁니다 (색인하는 동안 개수가 계속 늘어납니다)
  function fillSelect(select, allLabel, options) {
    const current = select.value;
    select.innerHTML = `<option value="">${allLabel}</option>`
      + options.map((o) => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)} (${o.count.toLocaleString()})</option>`).join('');
    if (options.some((o) => o.value === current)) select.value = current;
  }

  function renderStatus(data) {
    const box = $('mailStatus');
    let text = `${data.total.toLocaleString()}통`;
    let warning = false;
    if (!data.available) {
      text = 'Mails 폴더가 보이지 않습니다. Data 디스크 연결을 확인해 주세요. 목록은 지난번에 읽은 것입니다.';
      warning = true;
    } else if (data.index.error) {
      text = data.index.error;
      warning = true;
    } else if (data.index.running && data.index.total) {
      text += ` · 새 메일 읽는 중 ${data.index.done.toLocaleString()} / ${data.index.total.toLocaleString()}`;
    }
    box.textContent = text;
    box.classList.toggle('is-warning', warning);
  }

  function renderList(data) {
    $('mailList').innerHTML = data.mails.map((m) => {
      const who = m.folder === '보낸메일함' ? `→ ${m.to_text}` : m.from_name || m.from_addr;
      return `<button type="button" class="mail-row${m.id === state.openId ? ' is-open' : ''}" data-id="${m.id}">
        <span class="mail-row-top"><span class="mail-row-who">${escapeHtml(who || '(보낸 사람 없음)')}</span>
          <time>${m.attachments ? '📎 ' : ''}${escapeHtml(m.date.slice(0, 10))}</time></span>
        <span class="mail-row-subject">${escapeHtml(m.subject || '(제목 없음)')}</span>
        <span class="mail-row-snippet">${escapeHtml(m.snippet)}</span></button>`;
    }).join('') || `<p class="mail-empty">${data.index.running ? '메일을 읽는 중입니다...' : '조건에 맞는 메일이 없습니다.'}</p>`;
    $('mailPager').innerHTML = data.pages > 1
      ? `<button type="button" data-page="${data.page - 1}"${data.page <= 1 ? ' disabled' : ''}>이전</button>
         <span>${data.page} / ${data.pages}</span>
         <button type="button" data-page="${data.page + 1}"${data.page >= data.pages ? ' disabled' : ''}>다음</button>` : '';
    $('mailPager').hidden = data.pages <= 1;
  }

  async function load(page = 1, { keepScroll = false } = {}) {
    clearTimeout(state.timer);
    const token = ++state.listToken;
    state.page = page;
    const params = new URLSearchParams({ page });
    const q = $('mailSearch').value.trim();
    if (q) params.set('q', q);
    if ($('mailFolder').value) params.set('folder', $('mailFolder').value.slice(2));   // 'f:' + 이름 (기본 폴더는 이름이 빈칸)
    if ($('mailYear').value) params.set('year', $('mailYear').value);
    if ($('mailAttach').checked) params.set('attach', '1');
    try {
      const data = await get(`/api/mails?${params}`);
      if (token !== state.listToken) return;
      fillSelect($('mailFolder'), '모든 폴더', data.folders.map((f) => ({ value: `f:${f.name}`, label: folderLabel(f.name), count: f.count })));
      fillSelect($('mailYear'), '모든 연도', data.years.map((y) => ({ value: y.year, label: `${y.year}년`, count: y.count })));
      renderStatus(data);
      renderList(data);
      if (!keepScroll) $('mailList').scrollTop = 0;
      if (data.index.running) {
        state.timer = setTimeout(() => { if (isActive()) load(state.page, { keepScroll: true }); }, 2000);
      }
    } catch (e) {
      if (token !== state.listToken) return;
      $('mailStatus').textContent = `메일 목록을 불러오지 못했습니다: ${e.message}`;
      $('mailStatus').classList.add('is-warning');
    }
  }

  function fitFrame() {
    const frame = $('mailReader').querySelector('.mail-frame');
    const doc = frame && frame.contentDocument;
    if (!doc || !doc.body) return;
    frame.style.height = '0';
    frame.style.height = `${Math.max(120, doc.documentElement.scrollHeight + 20)}px`;
  }

  function renderMail(mail) {
    const rows = [['보낸 사람', mail.from], ['받는 사람', mail.to], ['참조', mail.cc]]
      .filter(([, people]) => people.length)
      .map(([label, people]) => `<dt>${label}</dt><dd>${escapeHtml(people.map(person).join(', '))}</dd>`).join('');
    $('mailContent').innerHTML = `<div class="mail-head"><div class="mail-head-top"><h3>${escapeHtml(mail.subject || '(제목 없음)')}</h3>
        <button type="button" class="mail-delete" data-delete title="이 메일을 삭제">🗑️ 삭제</button></div>
        <dl>${rows}<dt>날짜</dt><dd>${escapeHtml(mail.date)}</dd><dt>폴더</dt><dd>${escapeHtml(folderLabel(mail.folder))}</dd></dl>
        ${mail.attachments.length ? `<div class="mail-files">${mail.attachments.map((a) =>
          `<a href="${escapeHtml(a.url)}" download>📎 ${escapeHtml(a.name)} · ${formatSize(a.size)}</a>`).join('')}</div>` : ''}</div>
      ${mail.remote_blocked ? '<div class="mail-images"><span>외부 이미지를 막아 두었습니다.</span><button type="button" data-images>이미지 표시</button></div>' : ''}`;
    if (mail.html) {
      const frame = document.createElement('iframe');
      frame.className = 'mail-frame';
      frame.title = '메일 본문';
      // allow-scripts 는 절대 넣지 않습니다. allow-same-origin 은 본문 높이를 재고 첨부 그림을 보이는 데만 씁니다.
      frame.setAttribute('sandbox', 'allow-same-origin allow-popups allow-popups-to-escape-sandbox');
      frame.addEventListener('load', fitFrame);
      frame.srcdoc = mail.html;
      $('mailContent').appendChild(frame);
    } else {
      const text = document.createElement('pre');
      text.className = 'mail-text';
      text.textContent = mail.text || '(본문 없음)';
      $('mailContent').appendChild(text);
    }
  }

  async function read(id, { images = false } = {}) {
    const token = ++state.readToken;
    state.openId = id;
    state.openMail = null;
    document.querySelectorAll('#mailList .mail-row').forEach((row) => row.classList.toggle('is-open', row.dataset.id === id));
    $('mailLayout').classList.add('is-reading');
    if (!images) {
      $('mailContent').innerHTML = '<p class="mail-empty">불러오는 중...</p>';
      const top = $('mailLayout').getBoundingClientRect().top;
      if (top < 0) window.scrollBy(0, top - 8);
    }
    try {
      const mail = await get(`/api/mails/${id}${images ? '?images=1' : ''}`);
      if (token === state.readToken) { state.openMail = mail; renderMail(mail); }
    } catch (e) {
      if (token === state.readToken) $('mailContent').innerHTML = `<p class="mail-empty">메일을 열지 못했습니다: ${escapeHtml(e.message)}</p>`;
    }
  }

  // 관리자 삭제 — 확인 뒤 서버에서 지우고(사본 파일까지) 목록을 다시 읽습니다
  async function remove(id) {
    if (!id) return;
    const subject = state.openMail && state.openMail.id === id ? (state.openMail.subject || '(제목 없음)') : '';
    if (!confirm(`이 메일을 삭제할까요?\n\n${subject}\n\n메일 파일(.eml)을 지우므로 되돌릴 수 없습니다.`)) return;
    const btn = $('mailContent').querySelector('[data-delete]');
    if (btn) btn.disabled = true;
    try {
      const { resp, data } = await adminSend(`/api/mails/${encodeURIComponent(id)}`, { method: 'DELETE' });
      if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
      state.openId = null;
      state.openMail = null;
      $('mailContent').innerHTML = EMPTY_READER;
      $('mailLayout').classList.remove('is-reading');
      const remaining = document.querySelectorAll('#mailList .mail-row').length;
      load(remaining <= 1 && state.page > 1 ? state.page - 1 : state.page, { keepScroll: true });
    } catch (e) {
      if (btn) btn.disabled = false;
      const note = document.createElement('p');
      note.className = 'mail-empty mail-delete-error';
      note.setAttribute('role', 'alert');
      note.textContent = `메일을 삭제하지 못했습니다: ${e.message}`;
      $('mailContent').insertAdjacentElement('afterbegin', note);
    }
  }

  // 관리자에서 내려오면 개인 메일이 화면에 남지 않게 치웁니다
  function clear() {
    clearTimeout(state.timer);
    state.listToken++;
    state.readToken++;
    state.openId = null;
    state.openMail = null;
    $('mailSearch').value = '';
    ['mailList', 'mailPager', 'mailStatus'].forEach((id) => { $(id).innerHTML = ''; });
    $('mailContent').innerHTML = EMPTY_READER;
    $('mailLayout').classList.remove('is-reading');
    if (isActive()) switchTab('dashboard');
  }

  let searchTimer = null;
  $('mailSearch').addEventListener('input', () => { clearTimeout(searchTimer); searchTimer = setTimeout(() => load(1), 300); });
  ['mailFolder', 'mailYear', 'mailAttach'].forEach((id) => $(id).addEventListener('change', () => load(1)));
  $('mailList').addEventListener('click', (e) => { const row = e.target.closest('[data-id]'); if (row) read(row.dataset.id); });
  $('mailPager').addEventListener('click', (e) => { const btn = e.target.closest('[data-page]'); if (btn) load(Number(btn.dataset.page)); });
  $('mailReader').addEventListener('click', (e) => {
    if (e.target.closest('[data-images]')) read(state.openId, { images: true });
    else if (e.target.closest('[data-delete]')) remove(state.openId);
    else if (e.target.closest('.mail-back')) $('mailLayout').classList.remove('is-reading');
  });
  window.addEventListener('resize', fitFrame);
  $('mailContent').innerHTML = EMPTY_READER;

  // 날짜 페이지의 메일 링크: 메일 탭으로 옮겨 그 메일을 바로 엽니다 (브라우저 뒤로 가기로 날짜 페이지에 돌아옵니다)
  function show(id) {
    switchTab('mails');
    window.scrollTo(0, 0);
    read(id);
  }

  window.mailsTab = { show, open: () => load(state.page, { keepScroll: true }), clear };
})();
