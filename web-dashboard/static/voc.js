// 💬 VOC(개선 요청) — 헤더의 💬 VOC 버튼 · 작성 모달 · Settings 탭 [VOC / 개선 요청] 패널.
// dashboard.html 의 공용 함수(readApiJson, ensureAdmin)를 씁니다.
// - POST /api/voc                      VOC 등록 (로그인 사용자)
// - GET  /api/voc                      목록 (관리자 전체 · 일반 사용자 본인 것)
// - GET  /api/voc/config               GitHub 연동 설정 (관리자)
// - PUT  /api/voc/config               GitHub 연동 설정 저장 (관리자)
// - POST /api/voc/<voc_id>/retry       실패/대기 VOC 재등록 (관리자)

(() => {
  const $ = (id) => document.getElementById(id);
  const CATEGORY_NAMES = { bug: '🐞 버그', feature: '✨ 개선 요청', other: '💬 기타' };

  const esc = (value) => String(value == null ? '' : value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

  function fmtTime(value) {
    if (!value) return '';
    const date = new Date(String(value).replace(/([+-]\d{2})(\d{2})$/, '$1:$2'));
    if (isNaN(date.getTime())) return String(value);
    const p = (n) => String(n).padStart(2, '0');
    return `${date.getFullYear()}-${p(date.getMonth() + 1)}-${p(date.getDate())} ${p(date.getHours())}:${p(date.getMinutes())}`;
  }

  function isAdminUi() {
    return Boolean($('vocConfigBox')) || Boolean(window.dashboardAdminAuthenticated);
  }

  async function readJson(resp) {
    return readApiJson(resp, { authResync: false });
  }

  // ---- 작성 모달 ----
  function setFormNote(text, kind) {
    const el = $('vocFormNote');
    if (!el) return;
    el.textContent = text || '';
    el.classList.toggle('bad', kind === 'bad');
    el.classList.toggle('ok', kind === 'ok');
  }

  function setResult(html, kind) {
    const el = $('vocResult');
    if (!el) return;
    el.innerHTML = html || '';
    el.classList.toggle('ok', kind === 'ok');
    el.classList.toggle('bad', kind === 'bad');
  }

  function activeTabName() {
    const panel = document.querySelector('.tab-panel.active');
    if (!panel || !panel.id) return 'dashboard';
    return panel.id.replace(/^tab-/, '');
  }

  function screenContext() {
    const ctx = { tab: activeTabName() };
    if (location.hash) ctx.hash = location.hash;
    return ctx;
  }

  function openVocModal() {
    const modal = $('vocModal');
    if (!modal) return;
    setFormNote('');
    setResult('');
    modal.style.display = 'flex';
    const title = $('vocTitleInput');
    if (title) setTimeout(() => title.focus(), 30);
  }

  function closeVocModal() {
    const modal = $('vocModal');
    if (!modal) return;
    modal.style.display = 'none';
  }

  function issueLinkHtml(item) {
    const url = String(item.issue_url || '');
    const number = item.issue_number;
    const label = number != null ? `#${esc(number)}` : '이슈';
    if (/^https:\/\/github\.com\//.test(url)) {
      return `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${label} 열기 ↗</a>`;
    }
    return esc(url);
  }

  function describeResult(item) {
    const status = item.github_status;
    if (status === 'created') {
      return { html: `✅ VOC를 등록했습니다. GitHub 이슈 ${issueLinkHtml(item)}`, kind: 'ok' };
    }
    if (status === 'pending') {
      return { html: '✅ VOC를 저장했습니다. GitHub 이슈 자동 생성이 꺼져 있어 대기 상태입니다.', kind: 'ok' };
    }
    return {
      html: '⚠️ VOC는 저장했지만 GitHub 이슈 생성에 실패했습니다: ' + esc(item.error || '알 수 없는 오류'),
      kind: 'bad',
    };
  }

  async function submitVoc(event) {
    event.preventDefault();
    const titleEl = $('vocTitleInput');
    const bodyEl = $('vocBodyInput');
    const categoryEl = $('vocCategoryInput');
    const includeCtx = $('vocIncludeContext');
    const submitBtn = $('vocSubmitBtn');
    const title = (titleEl ? titleEl.value : '').trim();
    const text = (bodyEl ? bodyEl.value : '').trim();
    if (!title) { setFormNote('제목을 입력해 주세요.', 'bad'); if (titleEl) titleEl.focus(); return; }
    if (!text) { setFormNote('내용을 입력해 주세요.', 'bad'); if (bodyEl) bodyEl.focus(); return; }

    const payload = {
      category: categoryEl ? categoryEl.value : 'other',
      title,
      body: text,
    };
    if (!includeCtx || includeCtx.checked) payload.context = screenContext();

    setFormNote('등록하는 중...');
    setResult('');
    if (submitBtn) submitBtn.disabled = true;
    try {
      const resp = await fetch('/api/voc', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await readJson(resp);
      if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
      const item = data.item || data;
      const result = describeResult(item);
      setResult(result.html, result.kind);
      setFormNote('');
      if (titleEl) titleEl.value = '';
      if (bodyEl) bodyEl.value = '';
      loadVocList();
    } catch (e) {
      setFormNote('❌ ' + e.message, 'bad');
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  }

  // ---- Settings 탭 목록 ----
  function statusBadge(item) {
    const st = item.github_status || 'pending';
    if (st === 'created') {
      const label = item.issue_number != null ? `이슈 생성됨 #${esc(item.issue_number)}` : '이슈 생성됨';
      if (/^https:\/\/github\.com\//.test(String(item.issue_url || ''))) {
        return `<a class="voc-badge created" href="${esc(item.issue_url)}" target="_blank" rel="noopener noreferrer">✅ ${label} ↗</a>`;
      }
      return `<span class="voc-badge created">✅ ${label}</span>`;
    }
    if (st === 'failed') return '<span class="voc-badge failed">⚠️ 등록 실패</span>';
    return '<span class="voc-badge pending">⏳ 대기</span>';
  }

  function renderVocList(items) {
    const list = $('vocList');
    if (!list) return;
    if (!items || !items.length) {
      list.innerHTML = '<p class="sub">아직 등록된 VOC가 없습니다.</p>';
      return;
    }
    const admin = isAdminUi();
    list.innerHTML = items.map((item) => {
      const meta = [CATEGORY_NAMES[item.category] || '기타', fmtTime(item.created_at)];
      if (admin && (item.author_name || item.author_username)) {
        const name = esc(item.author_name || item.author_username);
        const handle = item.author_username ? ` (@${esc(item.author_username)})` : '';
        meta.push(name + handle);
      }
      const error = (item.github_status === 'failed' && item.error)
        ? `<div class="voc-item-error">오류: ${esc(item.error)}</div>` : '';
      const retry = (admin && (item.github_status === 'failed' || item.github_status === 'pending'))
        ? `<div class="voc-item-actions"><button type="button" class="voc-retry-btn" data-voc-retry="${esc(item.id)}">🔄 GitHub 이슈로 다시 등록</button></div>` : '';
      return `<div class="voc-item">
        <div class="voc-item-head"><span class="voc-item-title">${esc(item.title)}</span>${statusBadge(item)}</div>
        <div class="voc-item-meta">${meta.join(' · ')}</div>
        <details><summary>내용 보기</summary><div class="voc-item-body">${esc(item.body)}</div></details>
        ${error}${retry}
      </div>`;
    }).join('');
  }

  async function loadVocList() {
    const list = $('vocList');
    if (!list) return;
    const statusLine = $('vocStatusLine');
    try {
      const resp = await fetch('/api/voc', { credentials: 'same-origin', cache: 'no-store' });
      const data = await readJson(resp);
      if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
      const items = data.items || [];
      renderVocList(items);
      if (statusLine) {
        statusLine.classList.remove('bad');
        statusLine.textContent = `최근 ${Number(data.count != null ? data.count : items.length)}건`;
      }
    } catch (e) {
      if (statusLine) {
        statusLine.textContent = 'VOC 목록을 불러오지 못했습니다: ' + e.message;
        statusLine.classList.add('bad');
      }
    }
  }

  async function retryVoc(vocId, button) {
    if (button) button.disabled = true;
    const send = () => fetch(`/api/voc/${encodeURIComponent(vocId)}/retry`, {
      method: 'POST', credentials: 'same-origin',
    });
    try {
      let resp = await send();
      let data = await readJson(resp);
      if (resp.status === 403 && data.code === 'admin_required') {
        window.dashboardAdminAuthenticated = false;
        if (!(await ensureAdmin('VOC를 다시 등록하려면 관리자 로그인이 필요합니다.'))) {
          throw new Error('관리자 로그인이 필요합니다.');
        }
        resp = await send();
        data = await readJson(resp);
      }
      if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
      loadVocList();
    } catch (e) {
      alert('다시 등록하지 못했습니다: ' + e.message);
    } finally {
      if (button) button.disabled = false;
    }
  }

  // ---- 관리자 전용 GitHub 연동 설정 ----
  function setConfigNote(text, kind) {
    const el = $('vocConfigNote');
    if (!el) return;
    el.textContent = text || '';
    el.classList.toggle('bad', kind === 'bad');
    el.classList.toggle('ok', kind === 'ok');
  }

  function tokenSourceLabel(data) {
    const source = data.token_source || 'none';
    if (source === 'env') return '토큰 설정됨 (환경변수)';
    if (source === 'config') return '토큰 설정됨 (config.json)';
    if (source === 'gh') return '토큰 미설정 · gh CLI로 동작';
    return '토큰 미설정';
  }

  function renderVocConfig(data) {
    if ($('vocRepoInput')) $('vocRepoInput').value = data.repo || '';
    if ($('vocEnabledInput')) $('vocEnabledInput').checked = Boolean(data.enabled);
    if ($('vocTokenInput')) $('vocTokenInput').value = '';
    if ($('vocClearToken')) $('vocClearToken').checked = false;
    const badge = $('vocTokenBadge');
    if (badge) {
      const source = data.token_source || 'none';
      badge.textContent = tokenSourceLabel(data);
      badge.className = 'voc-badge ' + (source === 'none' ? 'failed' : 'created');
    }
    const ghBadge = $('vocGhBadge');
    if (ghBadge) {
      ghBadge.textContent = data.gh_available ? 'gh CLI 사용 가능' : 'gh CLI 없음';
      ghBadge.className = 'voc-badge ' + (data.gh_available ? 'created' : 'pending');
    }
  }

  async function loadVocConfig() {
    if (!$('vocConfigBox')) return;
    try {
      const resp = await fetch('/api/voc/config', { credentials: 'same-origin', cache: 'no-store' });
      const data = await readJson(resp);
      if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
      renderVocConfig(data);
    } catch (e) {
      setConfigNote('설정을 불러오지 못했습니다: ' + e.message, 'bad');
    }
  }

  async function saveVocConfig() {
    if (!$('vocConfigBox')) return;
    const repoInput = $('vocRepoInput');
    const enabledInput = $('vocEnabledInput');
    const tokenInput = $('vocTokenInput');
    const clearInput = $('vocClearToken');
    const saveBtn = $('vocConfigSaveBtn');
    const body = {
      repo: (repoInput ? repoInput.value : '').trim(),
      enabled: Boolean(enabledInput && enabledInput.checked),
    };
    const token = (tokenInput ? tokenInput.value : '').trim();
    if (clearInput && clearInput.checked) body.clear_token = true;
    else if (token) body.token = token;

    if (saveBtn) saveBtn.disabled = true;
    setConfigNote('저장하는 중...');
    const send = () => fetch('/api/voc/config', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    try {
      let resp = await send();
      let data = await readJson(resp);
      if (resp.status === 403 && data.code === 'admin_required') {
        window.dashboardAdminAuthenticated = false;
        if (!(await ensureAdmin('VOC GitHub 연동 설정을 저장하려면 관리자 로그인이 필요합니다.'))) {
          throw new Error('관리자 로그인이 필요합니다.');
        }
        resp = await send();
        data = await readJson(resp);
      }
      if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
      renderVocConfig(data);
      setConfigNote('💾 저장했습니다.', 'ok');
    } catch (e) {
      setConfigNote('❌ ' + e.message, 'bad');
    } finally {
      if (saveBtn) saveBtn.disabled = false;
    }
  }

  function bind() {
    const form = $('vocForm');
    if (form) form.addEventListener('submit', submitVoc);
    const modal = $('vocModal');
    if (modal) modal.addEventListener('click', (event) => { if (event.target === modal) closeVocModal(); });
    document.addEventListener('keydown', (event) => { if (event.key === 'Escape') closeVocModal(); });
    const list = $('vocList');
    if (list) {
      list.addEventListener('click', (event) => {
        const btn = event.target && event.target.closest ? event.target.closest('[data-voc-retry]') : null;
        if (btn) retryVoc(btn.getAttribute('data-voc-retry'), btn);
      });
    }
    const saveBtn = $('vocConfigSaveBtn');
    if (saveBtn) saveBtn.addEventListener('click', saveVocConfig);
  }

  window.openVocModal = openVocModal;
  window.closeVocModal = closeVocModal;
  window.loadVocList = loadVocList;
  window.vocPanel = {
    open: () => { loadVocList(); loadVocConfig(); },
    refresh: () => { loadVocList(); loadVocConfig(); },
  };

  bind();
})();
