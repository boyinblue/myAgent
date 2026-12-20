// Settings 탭의 💾 저장공간 부족 임시 저장 (오버플로). dashboard.html 의 공용 함수(readApiJson, ensureAdmin)를 씁니다.
// - GET  /api/storage/overflow          현재 설정 · 원래/보조 드라이브 여유 · 임시 저장 건수 · 최근 기록
// - POST /api/storage/overflow          설정 저장 (enabled, overflow_dir, min_free_gb, auto_migrate)
// - POST /api/storage/overflow/migrate  지금 바로 원래 매체로 옮기기
// 모두 관리자 전용입니다. 관리자가 아니면 ensureAdmin() 으로 로그인 창을 띄우고 같은 요청을 이어서 보냅니다.

(() => {
  const $ = (id) => document.getElementById(id);

  const esc = (value) => String(value == null ? '' : value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

  const note = (text, kind) => {
    const el = $('overflowNote');
    if (!el) return;
    el.textContent = text || '';
    el.classList.toggle('bad', kind === 'bad');
    el.classList.toggle('ok', kind === 'ok');
  };

  const fmtGb = (value) => {
    if (value === null || value === undefined || isNaN(Number(value))) return '—';
    return `${Number(value).toFixed(1)} GB`;
  };

  const fmtBytes = (value) => {
    const n = Number(value || 0);
    if (n >= 1024 ** 3) return `${(n / (1024 ** 3)).toFixed(2)} GB`;
    if (n >= 1024 ** 2) return `${(n / (1024 ** 2)).toFixed(1)} MB`;
    if (n >= 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${n} B`;
  };

  const fmtTime = (value) => {
    if (!value) return '';
    const date = new Date(String(value).replace(/([+-]\d{2})(\d{2})$/, '$1:$2'));
    if (isNaN(date.getTime())) return String(value);
    const p = (n) => String(n).padStart(2, '0');
    return `${date.getFullYear()}-${p(date.getMonth() + 1)}-${p(date.getDate())} ${p(date.getHours())}:${p(date.getMinutes())}`;
  };

  async function request(method, path, body, adminText) {
    const send = () => fetch(`/api/storage/overflow${path}`, body === undefined ? { method } : {
      method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    let resp = await send();
    let data = await readApiJson(resp, { authResync: false });
    if (resp.status === 403 && data.code === 'admin_required') {
      window.dashboardAdminAuthenticated = false;
      if (!(await ensureAdmin(adminText))) throw new Error('관리자 로그인이 필요합니다.');
      resp = await send();
      data = await readApiJson(resp, { authResync: false });
    }
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    return data;
  }

  function fillForm(data) {
    const s = (data && data.settings) || {};
    const enabled = $('overflowEnabled');
    const auto = $('overflowAutoMigrate');
    const dir = $('overflowDir');
    const min = $('overflowMinFree');
    if (enabled) enabled.checked = !!s.enabled;
    if (auto) auto.checked = s.auto_migrate !== false;
    if (dir) dir.value = s.overflow_dir || '';
    if (min) min.value = (s.min_free_gb === null || s.min_free_gb === undefined) ? 5 : s.min_free_gb;
  }

  function renderItems(items) {
    const ul = $('overflowItems');
    if (!ul) return;
    if (!items.length) {
      ul.innerHTML = '<li class="sub">기록이 없습니다.</li>';
      return;
    }
    ul.innerHTML = items.map((it) => {
      const st = it.status || '';
      const label = st === 'moved' ? '✅ 이동 완료' : (st === 'error' ? '⚠️ 오류' : '⏳ 임시 저장');
      const cls = st === 'error' ? 'bad' : (st === 'staged' ? 'warn' : '');
      const name = String(it.target_path || it.staging_path || '').split('/').pop();
      const err = it.error ? ` — ${esc(it.error)}` : '';
      return `<li class="${cls}">${label} · ${esc(name)} · ${esc(fmtBytes(it.size_bytes || 0))} · ${esc(fmtTime(it.created_at))}${err}</li>`;
    }).join('');
  }

  function renderStatus(data) {
    const s = (data && data.settings) || {};
    const badge = $('overflowBadge');
    const line = $('overflowStatusLine');
    const active = !!data.enabled;
    if (badge) {
      badge.textContent = active ? '켜짐' : (data.configured ? '꺼짐' : '경로 미설정');
      badge.classList.toggle('on', active);
      badge.classList.toggle('bad', !!data.configured && !data.overflow_usable);
    }
    if (line) {
      const parts = [];
      parts.push(`원래 매체 여유: <b>${esc(fmtGb(data.primary_free_gb))}</b>`);
      if (s.overflow_dir) parts.push(`임시 저장 경로 여유: <b>${esc(fmtGb(data.overflow_free_gb))}</b>`);
      parts.push(`기준 ${esc(Number(data.min_free_gb || 0).toFixed(1))} GB`);
      parts.push(`임시 저장 중 <b>${esc(Number(data.staged_count || 0))}건</b> (${esc(fmtBytes(data.staged_bytes || 0))})`);
      if (data.last_migrate_at) parts.push(`마지막 이동 ${esc(fmtTime(data.last_migrate_at))}`);
      line.innerHTML = parts.join(' · ');
    }
    renderItems(data.recent || []);
  }

  async function load(fill) {
    try {
      const data = await request('GET', '', undefined, '저장공간 임시 저장 설정은 관리자만 볼 수 있습니다.');
      if (fill) fillForm(data);
      renderStatus(data);
    } catch (e) {
      note(`불러오지 못했습니다: ${e.message}`, 'bad');
    }
  }

  async function save() {
    const minRaw = $('overflowMinFree') ? $('overflowMinFree').value : '5';
    const minFree = Number(minRaw === '' ? 5 : minRaw);
    if (!Number.isFinite(minFree) || minFree < 0) {
      note('최소 여유 공간은 0 이상의 숫자여야 합니다.', 'bad');
      return;
    }
    const body = {
      enabled: !!(($('overflowEnabled') || {}).checked),
      overflow_dir: (($('overflowDir') || {}).value || '').trim(),
      min_free_gb: minFree,
      auto_migrate: !!(($('overflowAutoMigrate') || {}).checked),
    };
    const btn = $('overflowSaveBtn');
    if (btn) btn.disabled = true;
    try {
      const data = await request('POST', '', body, '저장공간 임시 저장 설정을 바꾸려면 관리자 로그인이 필요합니다.');
      fillForm(data);
      renderStatus(data);
      note('저장했습니다.', 'ok');
    } catch (e) {
      note(`저장하지 못했습니다: ${e.message}`, 'bad');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function migrate() {
    const btn = $('overflowMigrateBtn');
    if (btn) btn.disabled = true;
    note('임시 저장된 파일을 옮기는 중...');
    try {
      const data = await request('POST', '/migrate', {}, '임시 저장 파일을 옮기려면 관리자 로그인이 필요합니다.');
      renderStatus(data);
      const r = data.result || {};
      if (r.migrated) note(`${r.migrated}건을 원래 매체로 옮겼습니다.`, 'ok');
      else if (r.reason === 'low_space') note('아직 원래 매체의 여유 공간이 부족합니다.');
      else if (r.reason === 'tick_busy') note('자동 이동이 이미 실행 중입니다. 잠시 뒤 다시 확인해 주세요.');
      else if (r.failed) note('옮기지 못한 항목이 있습니다. 아래 기록의 오류를 확인해 주세요.', 'bad');
      else note('옮길 항목이 없습니다.');
    } catch (e) {
      note(`옮기지 못했습니다: ${e.message}`, 'bad');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function bind() {
    const saveBtn = $('overflowSaveBtn');
    const migrateBtn = $('overflowMigrateBtn');
    const refreshBtn = $('overflowRefreshBtn');
    if (saveBtn) saveBtn.addEventListener('click', save);
    if (migrateBtn) migrateBtn.addEventListener('click', migrate);
    if (refreshBtn) refreshBtn.addEventListener('click', () => { note(''); load(true); });
  }

  window.storageOverflowPanel = {
    open: () => { note(''); load(true); },
    refresh: () => load(true),
  };

  if ($('storageOverflowPanel')) bind();
})();
