// Settings 탭의 Drive 백업·복원. 백업은 매일 자동으로 올리기만 하고, 복원은 여기서 직접 눌렀을 때만 합니다.
// dashboard.html 의 공용 함수(readApiJson, escapeHtml, adminLogin)를 씁니다.
// 이 화면은 관리자 전용이라 일반 사용자 HTML 에는 #backupPanel 이 아예 없습니다 (그때는 아무것도 하지 않습니다).

(() => {
  const $ = (id) => document.getElementById(id);
  const panel = $('backupPanel');
  if (!panel) {   // 비관리자 화면: 관리자 전용 백업 UI 가 렌더되지 않았습니다
    window.backupPanel = { open: () => {}, openConfig: () => {}, openExternalAlert: () => {} };
    return;
  }

  const DEFAULT_SETS = ['posts', 'images'];   // 글과 글 이미지는 보통 함께 되돌립니다
  const state = { data: null, timer: null, point: null, sets: null, preview: null, busy: false,
                  configLoaded: false, configBusy: false, config: null };

  // 공통 JSON 요청: 관리자 세션이 풀렸으면(403) 로그인 창을 띄우고 같은 요청을 한 번 더 보냅니다
  async function sendJson(method, url, body) {
    const send = () => fetch(url, body === undefined ? { method }
      : { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    let resp = await send();
    if (resp.status === 403) {   // 대시보드가 다시 시작되면 관리자 로그인이 풀릴 수 있습니다
      window.dashboardAdminAuthenticated = false;
      if (!(await adminLogin())) throw new Error('관리자 로그인이 필요합니다.');
      resp = await send();
    }
    const data = await readApiJson(resp);
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    return data;
  }

  const api = (path = '', body) => sendJson(body === undefined ? 'GET' : 'POST', `/api/backup${path}`, body);

  const visible = () => $('tab-settings').classList.contains('active') && !document.hidden;
  const when = (iso) => (iso || '').replace('T', ' ').slice(0, 16);
  const size = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(1)}GB` : n >= 1e6 ? `${(n / 1e6).toFixed(0)}MB` : `${Math.ceil(n / 1e3)}KB`);
  const note = (text, bad = false) => { $('backupNote').textContent = text; $('backupNote').classList.toggle('bad', bad); };
  const configNote = (text, kind = '') => {
    const el = $('backupConfigNote');
    if (!el) return;
    el.textContent = text;
    el.classList.toggle('bad', kind === 'bad');
    el.classList.toggle('ok', kind === 'ok');
  };

  async function load(refresh = false) {
    clearTimeout(state.timer);
    let running = false;
    try {
      const was = state.data?.status.state;
      state.data = await api(refresh ? '?refresh=1' : '');
      running = state.data.status.state === 'running';
      if (was === 'running' && !running) state.preview = null;   // 데이터가 바뀌었으니 다시 비교해야 합니다
      render();
    } catch (e) {
      // 복원 뒤 대시보드가 다시 시작되는 동안에는 잠깐 응답이 없습니다
      running = state.data?.status.state === 'running';
      if (running) note('대시보드가 다시 시작되기를 기다리는 중...');
      else note(e.message, true);
    }
    if (running && visible()) state.timer = setTimeout(load, 3000);
  }

  function render() {
    const { status: s, points, labels, undo, keep_days: keep } = state.data;
    const running = s.state === 'running';
    const job = { backup: '백업', restore: '복원', undo: '되돌리기' }[s.job] || '작업';
    const autoOff = state.data.auto_enabled === false ? ' <span class="sub">(자동 백업 꺼짐)</span>' : '';
    $('backupStatus').innerHTML = running
      ? `<b>⏳ ${job} 중</b> ${escapeHtml(s.step || '')}${s.percent != null ? `<progress max="100" value="${Number(s.percent)}"></progress> ${Number(s.percent)}%` : ''}
         ${s.transfer ? `<div class="sub">${escapeHtml(s.transfer)}</div>` : ''}`
      : `<b>${s.last_backup_at ? `✅ 마지막 백업 ${when(s.last_backup_at)}` : '아직 끝까지 마친 백업이 없습니다.'}</b>${autoOff}
         ${s.state === 'failed' ? `<div class="bad">❌ ${when(s.finished_at)} ${job} 실패: ${escapeHtml(s.message || '')}</div>` : ''}
         ${s.state === 'done' && s.job !== 'backup' ? `<div class="sub">${when(s.finished_at)} ${escapeHtml(s.message || '')}</div>` : ''}`;
    $('backupRun').disabled = running;
    $('backupRefresh').disabled = running;

    const point = points.find((p) => p.stamp === state.point) || points[0];
    const box = $('backupRestore');
    if (!point) {
      box.innerHTML = '<p class="sub">복원할 수 있는 백업이 없습니다. 새 PC라면 "목록 새로고침"을 눌러 Drive에서 찾아보세요.</p>';
      return;
    }
    state.point = point.stamp;
    state.sets = state.sets || new Set(DEFAULT_SETS);
    box.innerHTML = `
      <label>시점 <select id="backupPoint">${points.map((p) => `<option value="${p.stamp}"${p === point ? ' selected' : ''}>${when(p.at)}${Object.keys(p.errors).length ? ' (일부 실패)' : ''}</option>`).join('')}</select></label>
      <div class="backup-sets">${labels.map(([k, label]) => {
        const it = point.sets[k];
        const info = it ? [it.files ? `파일 ${it.files.toLocaleString()}개` : '', ...it.counts.map(([n, v]) => `${n} ${v.toLocaleString()}`), size(it.bytes)].filter(Boolean).join(' · ') : '이 시점에는 없음';
        return `<label><input type="checkbox" value="${k}"${it && state.sets.has(k) ? ' checked' : ''}${it ? '' : ' disabled'}>
          <span><b>${escapeHtml(label)}</b><span class="sub">${escapeHtml(info)}${point.errors[k] ? ' · 이 시점의 백업은 실패해 그 전 내용입니다' : ''}</span></span></label>`;
      }).join('')}</div>
      <div class="backup-buttons"><button type="button" data-act="preview"${running || state.busy ? ' disabled' : ''}>${state.busy ? '비교하는 중...' : '무엇이 바뀌는지 보기'}</button>
        ${undo ? `<button type="button" class="sub-btn" data-act="undo"${running ? ' disabled' : ''}>↩ ${when(undo.at)} 복원 되돌리기</button>` : ''}</div>
      ${state.preview ? previewHtml(running) : ''}
      <p class="sub">${keep}일 안의 시점으로 복원할 수 있습니다. 복원하면 지금 데이터는 이 PC의 backups/restore 에 보관되고, 되돌릴 수 있습니다.</p>`;
  }

  function previewHtml(running) {
    const rows = state.preview.map((c) => {
      const files = c.has_files ? `되살릴 파일 ${c.add.toLocaleString()}개 · 바뀔 파일 ${c.replace.toLocaleString()}개 · 빠질 파일 ${c.extra.toLocaleString()}개` : '';
      const db = c.db.map((d) => `${d.label} ${d.now == null ? '없음' : d.now.toLocaleString()} → ${d.then == null ? '?' : d.then.toLocaleString()}`).join(' · ');
      return `<li><b>${escapeHtml(c.label)}</b>${[files, db].filter(Boolean).map((t) => `<div>${escapeHtml(t)}</div>`).join('')}</li>`;
    }).join('');
    return `<div class="backup-preview"><ul>${rows}</ul><p>이 시점 뒤에 쓰거나 고친 내용은 사라집니다. (지금 → 복원 뒤)</p>
      <button type="button" class="danger" data-act="restore"${running ? ' disabled' : ''}>이 시점으로 복원</button></div>`;
  }

  async function act(name) {
    const choice = { point: state.point, sets: [...document.querySelectorAll('.backup-sets input:checked')].map((i) => i.value) };
    note('');
    try {
      if (name === 'preview') {
        if (!choice.sets.length) throw new Error('복원할 대상을 골라 주세요.');
        state.busy = true;
        render();
        const { changes } = await api('/preview', choice);
        // 비교하는 동안 다른 시점이나 대상을 골랐으면 버립니다
        state.preview = state.point === choice.point && choice.sets.every((k) => state.sets.has(k)) ? changes : null;
        return;
      }
      if (name === 'restore') {
        const at = when(state.data.points.find((p) => p.stamp === state.point).at);
        const sets = state.preview.map((c) => c.key);
        if (!confirm(`${at} 백업으로 복원할까요?\n\n대상: ${state.preview.map((c) => c.label).join(', ')}\n\n그 뒤에 쓰거나 고친 내용은 사라집니다.\n지금 데이터는 보관되며 '복원 되돌리기'로 되돌릴 수 있습니다.`)) return;
        await api('/restore', { point: state.point, sets });
      } else if (name === 'undo') {
        if (!confirm('마지막 복원을 되돌려 복원하기 전 데이터로 돌아갈까요?\n\n복원한 뒤에 새로 쓴 내용은 사라집니다.')) return;
        await api('/undo', {});
      } else if (name === 'run') {
        await api('/run', {});
      }
      note('시작했습니다.');
      state.preview = null;
      state.data.status = { ...state.data.status, state: 'running', job: name === 'run' ? 'backup' : name, step: '시작하는 중', percent: null, transfer: null };
      render();
      state.timer = setTimeout(() => { note(''); load(); }, 2500);
    } catch (e) {
      note(e.message, true);
    } finally {
      state.busy = false;
      if (state.data) render();
    }
  }

  // ---------------------------------------------------------------- ⚙️ 백업 드라이브 설정

  function renderConfig(backup, disk) {
    const cfg = (backup && backup.config) || {};
    $('backupRemote').value = cfg.remote || '';
    $('backupKeepDays').value = cfg.keep_days ?? '';
    $('backupKeepSafety').value = cfg.keep_safety ?? '';
    $('backupShrinkLimit').value = cfg.shrink_limit ?? '';
    $('backupPhoneQuiet').value = cfg.phone_quiet_min ?? '';
    $('backupEnabled').checked = Boolean(cfg.enabled);

    const list = $('backupRemoteList');
    const remotes = (backup && backup.remotes) || [];
    list.innerHTML = remotes.length
      ? `<option value="">리모트 선택 — 경로의 리모트 이름 바꾸기</option>` +
        remotes.map((r) => `<option value="${escapeHtml(r)}">${escapeHtml(r)}:</option>`).join('')
      : `<option value="">rclone 리모트 목록 없음 — 직접 입력</option>`;
    list.disabled = !remotes.length;
    $('backupRemoteListHint').textContent = remotes.length
      ? '고르면 경로의 리모트 이름만 바꿔 끼웁니다.'
      : ((backup && backup.rclone_available === false)
          ? '이 PC에 rclone 이 없어 목록을 읽지 못했습니다. 위 경로를 직접 입력하세요.'
          : '리모트 목록을 읽지 못했습니다. 위 경로를 직접 입력하세요.');

    if (disk && disk.config) {
      $('backupDiskLabel').value = disk.config.label || '';
      $('backupDiskPath').value = disk.config.path || '';
      $('backupDiskUuid').value = disk.config.fs_uuid || '';
    }
    const info = [];
    const overrides = Object.entries((backup && backup.env_overrides) || {});
    if (overrides.length) info.push(`⚠ 환경변수 우선 적용 중: ${overrides.map(([k, v]) => `${k} (${v})`).join(', ')}`);
    if (disk && disk.error) info.push(`Backup 디스크 설정을 읽지 못했습니다: ${disk.error}`);
    else if (disk && disk.config) info.push(disk.config.path ? `Backup 디스크 경로: ${disk.config.path}` : 'Backup 디스크 경로가 아직 설정되지 않았습니다.');
    configNote(info.join(' · '));
  }

  async function loadConfig() {
    if (state.configBusy) return;
    state.configBusy = true;
    configNote('불러오는 중...');
    try {
      const backup = await sendJson('GET', '/api/backup/config');
      let disk = null;
      try { disk = await sendJson('GET', '/api/disks/config'); }
      catch (e) { disk = { error: e.message }; }
      state.config = { backup, disk };
      state.configLoaded = true;
      renderConfig(backup, disk);
    } catch (e) {
      configNote('❌ ' + e.message, 'bad');
    } finally {
      state.configBusy = false;
    }
  }

  async function saveConfig() {
    const num = (id) => {
      const raw = $(id).value.trim();
      return raw === '' ? null : Number(raw);
    };
    const payload = {
      remote: $('backupRemote').value.trim(),
      keep_days: num('backupKeepDays'),
      keep_safety: num('backupKeepSafety'),
      shrink_limit: num('backupShrinkLimit'),
      phone_quiet_min: num('backupPhoneQuiet'),
      enabled: $('backupEnabled').checked,
    };
    const diskPayload = {
      label: $('backupDiskLabel').value.trim(),
      path: $('backupDiskPath').value.trim(),
      fs_uuid: $('backupDiskUuid').value.trim(),
    };
    configNote('저장하는 중...');
    try {
      const backup = await sendJson('PUT', '/api/backup/config', payload);
      let disk = null;
      let diskError = '';
      try { disk = await sendJson('PUT', '/api/disks/config', diskPayload); }
      catch (e) { diskError = e.message; }
      state.config = { backup, disk: disk || (state.config && state.config.disk) };
      state.configLoaded = true;
      renderConfig(backup, state.config.disk);
      if (diskError) configNote(`⚠ 백업 설정은 저장했지만 Backup 디스크 설정은 저장하지 못했습니다: ${diskError}`, 'bad');
      else configNote('💾 저장했습니다. 바로 적용됩니다.', 'ok');
      load();   // 복원 안내의 보관 일수(keep_days) 등도 새 설정으로 다시 그립니다
    } catch (e) {
      configNote('❌ ' + e.message, 'bad');
    }
  }

  $('backupRemoteList').addEventListener('change', (ev) => {
    const name = ev.target.value;
    if (!name) return;
    const current = $('backupRemote').value.trim() || 'gdrive:[Projects]/myAgent_archive';
    const colon = current.indexOf(':');
    const rest = colon >= 0 ? current.slice(colon + 1) : '[Projects]/myAgent_archive';
    $('backupRemote').value = `${name}:${rest}`;
  });
  $('backupConfigSaveBtn').addEventListener('click', saveConfig);
  $('backupConfigReloadBtn').addEventListener('click', loadConfig);
  $('backupConfigBox').addEventListener('toggle', (ev) => {
    if (ev.currentTarget.open && !state.configLoaded) loadConfig();
  });

  // ---------------------------------------------------------------- 📁 /mnt 드라이브 탐색 (읽기 전용)

  const browse = { data: null, busy: false };

  const browseNote = (text, bad = false) => {
    const el = $('backupDiskBrowseNote');
    if (!el) return;
    el.textContent = text;
    el.classList.toggle('bad', bad);
  };

  const formatBytes = (n) => {
    if (n == null) return '';
    if (n >= 1e12) return `${(n / 1e12).toFixed(1)}TB`;
    if (n >= 1e9) return `${(n / 1e9).toFixed(1)}GB`;
    if (n >= 1e6) return `${(n / 1e6).toFixed(0)}MB`;
    return `${Math.ceil(n / 1e3)}KB`;
  };

  // 드라이브 이름 옆의 매체 종류 배지 (SD · NVMe · SSD · HDD). 서버가 알려 주지 않으면 표시하지 않습니다.
  const diskMediaBadge = (kind, label) => {
    if (!kind) return '';
    const cls = String(kind).toLowerCase().replace(/[^a-z0-9_-]/g, '');
    const title = label || kind;
    return `<span class="disk-media-badge ${cls}" title="${escapeHtml(title)}" aria-label="${escapeHtml(title)}">${escapeHtml(kind)}</span>`;
  };

  async function loadBrowse(path) {
    if (browse.busy) return;
    browse.busy = true;
    browseNote('불러오는 중...');
    try {
      const query = path ? `?path=${encodeURIComponent(path)}` : '';
      browse.data = await sendJson('GET', `/api/disks/browse${query}`);
      renderBrowse();
    } catch (e) {
      browseNote('❌ ' + e.message, true);
    } finally {
      browse.busy = false;
    }
  }

  function renderBrowse() {
    const data = browse.data;
    if (!data) return;
    $('backupDiskBrowsePath').textContent = data.path;
    $('backupDiskBrowseUp').disabled = !data.parent;
    const list = $('backupDiskBrowseList');
    if (!data.entries.length) {
      list.innerHTML = '<li class="disk-browse-empty">하위 폴더가 없습니다.</li>';
    } else {
      list.innerHTML = data.entries.map((entry, i) => {
        const icon = entry.mounted ? '💽' : (entry.is_dir ? '📁' : '📄');
        const meta = [];
        if (entry.mounted) {
          if (entry.label) meta.push(`라벨 ${entry.label}`);
          if (entry.fstype) meta.push(entry.fstype);
          if (entry.size_bytes != null) meta.push(`크기 ${formatBytes(entry.size_bytes)}`);
          if (entry.free_bytes != null) meta.push(`여유 ${formatBytes(entry.free_bytes)}`);
          if (entry.fs_uuid) meta.push(`UUID ${entry.fs_uuid}`);
        }
        const sub = meta.length ? meta.join(' · ') : (entry.is_dir ? '폴더' : '파일');
        const badge = diskMediaBadge(entry.media_type, entry.media_label);
        const openBtn = entry.is_dir ? `<button type="button" class="sub-btn" data-browse-open="${i}">열기 ▸</button>` : '';
        return `<li><button type="button" class="disk-browse-main" data-browse-select="${i}" title="이 경로를 입력칸에 채웁니다">${icon} ${escapeHtml(entry.name)}${badge ? ` ${badge}` : ''}<span class="sub">${escapeHtml(sub)}</span></button>${openBtn}</li>`;
      }).join('');
    }
    browseNote(data.parent ? '이름을 누르면 입력칸에 채우고, “열기”로 한 단계 들어갑니다.' : '/mnt 시작입니다. 이름을 누르면 입력칸에 채워집니다.');
  }

  function selectBrowseEntry(index) {
    const entry = browse.data && browse.data.entries[Number(index)];
    if (!entry) return;
    $('backupDiskPath').value = entry.path;
    $('backupDiskLabel').value = entry.label || entry.name || '';
    $('backupDiskUuid').value = entry.fs_uuid || '';
    const parts = [`선택: ${entry.path}`];
    if (entry.label) parts.push(`라벨 ${entry.label}`);
    if (entry.media_label) parts.push(`매체 ${entry.media_label}`);
    if (entry.fs_uuid) parts.push(`UUID ${entry.fs_uuid}`);
    if (!entry.mounted) parts.push('아직 마운트되지 않은 경로입니다');
    browseNote(parts.join(' · ') + ' — 💾 설정 저장을 눌러 반영하세요.');
  }

  $('backupDiskBrowseBtn')?.addEventListener('click', () => {
    const box = $('backupDiskBrowse');
    if (!box) return;
    box.hidden = !box.hidden;
    if (!box.hidden) loadBrowse(browse.data?.path || '');
  });
  $('backupDiskBrowseUp')?.addEventListener('click', () => { if (browse.data?.parent) loadBrowse(browse.data.parent); });
  $('backupDiskBrowseRefresh')?.addEventListener('click', () => { if (browse.data?.path) loadBrowse(browse.data.path); });
  $('backupDiskBrowseList')?.addEventListener('click', (ev) => {
    const sel = ev.target.closest('[data-browse-select]');
    if (sel) { selectBrowseEntry(sel.dataset.browseSelect); return; }
    const open = ev.target.closest('[data-browse-open]');
    if (open) {
      const entry = browse.data?.entries[Number(open.dataset.browseOpen)];
      if (entry && entry.is_dir) loadBrowse(entry.path);
    }
  });

  // ---------------------------------------------------------------- 🌐 외부 접속 알림 설정

  const extNote = (text, kind = '') => {
    const el = $('extAlertNote');
    if (!el) return;
    el.textContent = text;
    el.classList.toggle('bad', kind === 'bad');
    el.classList.toggle('ok', kind === 'ok');
  };

  function renderExternalAlert(data) {
    const cfg = (data && data.config) || {};
    $('extAlertEnabled').checked = Boolean(cfg.enabled);
    $('extAlertInterval').value = cfg.interval_seconds ?? '';
    $('extAlertMode').value = cfg.mode || 'unauth_only';
    const bits = [];
    if (data && data.telegram_configured) bits.push('텔레그램 알림 발송이 설정되어 있습니다.');
    else bits.push('⚠ 텔레그램 토큰(TELEGRAM_BOT_TOKEN·TELEGRAM_CHAT_ID)이 없어 기록만 하고 발송하지 않습니다.');
    if (data && data.pending != null) bits.push(`대기 중 ${Number(data.pending)}건`);
    extNote(bits.join(' · '));
  }

  async function loadExternalAlert() {
    if (!$('externalAlertPanel')) return;
    extNote('불러오는 중...');
    try {
      const data = await sendJson('GET', '/api/external-alert/config');
      state.ext = data;
      renderExternalAlert(data);
    } catch (e) {
      extNote('❌ ' + e.message, 'bad');
    }
  }

  async function saveExternalAlert() {
    const io = $('extAlertInterval');
    const interval = Number((io && io.value || '').trim());
    if (!Number.isFinite(interval) || interval < 10 || interval > 3600) {
      extNote('알림 주기는 10~3600초 사이 숫자로 적어 주세요.', 'bad');
      return;
    }
    const payload = {
      enabled: $('extAlertEnabled').checked,
      interval_seconds: interval,
      mode: $('extAlertMode').value,
    };
    extNote('저장하는 중...');
    try {
      const data = await sendJson('PUT', '/api/external-alert/config', payload);
      state.ext = data;
      renderExternalAlert(data);
      extNote('💾 저장했습니다. 바로 적용됩니다.' + (data.telegram_configured ? '' : ' (텔레그램 토큰·Chat ID 가 없어 아직 발송되지 않습니다.)'), 'ok');
    } catch (e) {
      extNote('❌ ' + e.message, 'bad');
    }
  }

  $('extAlertSaveBtn')?.addEventListener('click', saveExternalAlert);
  $('extAlertReloadBtn')?.addEventListener('click', loadExternalAlert);

  // ---------------------------------------------------------------- 🛡️ IP 차단 · 스캔 경로 자동 차단

  const ipBlockNote = (id, text, kind = '') => {
    const el = $(id);
    if (!el) return;
    el.textContent = text;
    el.classList.toggle('bad', kind === 'bad');
    el.classList.toggle('ok', kind === 'ok');
  };

  const accessLogState = { view: 'summary', data: null };

  function ipBlockBadge(source) {
    const auto = source === 'auto';
    return `<span class="ip-block-badge ${auto ? 'auto' : 'manual'}">${auto ? '자동' : '수동'}</span>`;
  }

  function ipBanMeta(ban) {
    const expires = ban.permanent ? '영구' : `${ban.expires_at_text || '?'} 까지`;
    return `${expires} · ${Number(ban.hit_count || 0)}회 차단`;
  }

  function renderIpBlocks(data) {
    const cfg = (data && data.config) || {};
    if ($('ipBlockAutoEnabled')) $('ipBlockAutoEnabled').checked = Boolean(cfg.auto_block_enabled);
    if ($('ipBlockAutoHours')) $('ipBlockAutoHours').value = cfg.auto_block_hours ?? '';
    if ($('ipBlockNotify')) $('ipBlockNotify').checked = Boolean(cfg.notify_on_block);
    const bans = (data && data.bans) || [];
    const summary = (data && data.summary) || {};
    const sumEl = $('ipBlockSummary');
    if (sumEl) sumEl.textContent = bans.length ? `(${bans.length}개 · 자동 ${Number(summary.auto || 0)} · 수동 ${Number(summary.manual || 0)})` : '';
    const list = $('ipBlockList');
    if (!list) return;
    if (!bans.length) {
      list.innerHTML = '<div class="ip-block-empty">현재 차단된 IP 가 없습니다.</div>';
      return;
    }
    list.innerHTML = bans.map((ban) => `
      <div class="ip-block-row" data-ban-target="${escapeHtml(ban.target)}">
        <span class="ip-block-target">${escapeHtml(ban.target)}</span>
        ${ipBlockBadge(ban.source)}
        <span class="ip-block-meta">${escapeHtml(ipBanMeta(ban))}</span>
        <span class="ip-block-reason">${escapeHtml(ban.reason || '')}</span>
        <button type="button" class="sub-btn" data-ip-block-action="remove" data-target="${escapeHtml(ban.target)}">해제</button>
      </div>`).join('');
  }

  async function loadIpBlocks() {
    if (!$('ipBlockPanel')) return;
    try {
      const data = await sendJson('GET', '/api/ip-block/list');
      state.ipBlocks = data;
      renderIpBlocks(data);
    } catch (e) {
      ipBlockNote('ipBlockNote', '❌ ' + e.message, 'bad');
    }
  }

  async function saveIpBlockConfig() {
    const hours = Number(($('ipBlockAutoHours')?.value || '').trim());
    if (!Number.isFinite(hours) || !Number.isInteger(hours) || hours < 1 || hours > 8760) {
      ipBlockNote('ipBlockNote', '차단 시간은 1~8760시간 사이 정수로 적어 주세요.', 'bad');
      return;
    }
    ipBlockNote('ipBlockNote', '저장하는 중...');
    try {
      const data = await sendJson('PUT', '/api/ip-block/config', {
        auto_block_enabled: $('ipBlockAutoEnabled').checked,
        auto_block_hours: hours,
        notify_on_block: $('ipBlockNotify').checked,
      });
      state.ipBlocks = data;
      renderIpBlocks(data);
      ipBlockNote('ipBlockNote', '💾 저장했습니다. 바로 적용됩니다.', 'ok');
    } catch (e) {
      ipBlockNote('ipBlockNote', '❌ ' + e.message, 'bad');
    }
  }

  async function addIpBlock(target, reason, hours) {
    const payload = {
      target: String(target || '').trim(),
      reason: String(reason || ''),
      hours: (hours === '' || hours == null) ? null : Number(hours),
    };
    if (!payload.target) throw new Error('IP 또는 CIDR 을 입력해 주세요.');
    return sendJson('POST', '/api/ip-block/add', payload);
  }

  async function removeIpBlock(target) {
    return sendJson('POST', '/api/ip-block/remove', { target });
  }

  async function onAddIpBlock() {
    const target = ($('ipBlockTarget')?.value || '').trim();
    const reason = ($('ipBlockReason')?.value || '').trim();
    const hours = $('ipBlockHours')?.value ?? '24';
    if (!target) { ipBlockNote('ipBlockAddNote', 'IP 또는 CIDR 을 입력해 주세요.', 'bad'); return; }
    ipBlockNote('ipBlockAddNote', '차단 추가 중...');
    try {
      const data = await addIpBlock(target, reason, hours);
      state.ipBlocks = data;
      renderIpBlocks(data);
      if ($('ipBlockTarget')) $('ipBlockTarget').value = '';
      if ($('ipBlockReason')) $('ipBlockReason').value = '';
      ipBlockNote('ipBlockAddNote', `✅ ${target} 차단을 추가했습니다.`, 'ok');
      loadAccessLog();
    } catch (e) {
      ipBlockNote('ipBlockAddNote', '❌ ' + e.message, 'bad');
    }
  }

  // ---------------------------------------------------------------- 🕘 접속 시도 이력

  function outcomeBadge(outcome, label) {
    return `<span class="ip-block-badge ${escapeHtml(outcome)}">${escapeHtml(label || outcome)}</span>`;
  }

  function applyAccessLogView() {
    const view = accessLogState.view;
    const sumList = $('accessLogSummaryList');
    const detailList = $('accessLogDetailList');
    if (sumList) sumList.hidden = view !== 'summary';
    if (detailList) detailList.hidden = view !== 'detail';
    $('accessLogViewSummaryBtn')?.classList.toggle('is-active', view === 'summary');
    $('accessLogViewDetailBtn')?.classList.toggle('is-active', view === 'detail');
    $('accessLogViewSummaryBtn')?.setAttribute('aria-pressed', String(view === 'summary'));
    $('accessLogViewDetailBtn')?.setAttribute('aria-pressed', String(view === 'detail'));
  }

  function renderAccessLog(data) {
    const events = (data && data.events) || [];
    const summary = (data && data.summary) || [];
    const sumList = $('accessLogSummaryList');
    const detailList = $('accessLogDetailList');
    if (sumList) {
      sumList.innerHTML = summary.length ? summary.map((row) => {
        const top = (row.paths || []).map((p) => `${p.path} (${p.count})`).join(', ');
        const banBtn = row.banned
          ? `<button type="button" class="sub-btn" data-access-action="unblock" data-target="${escapeHtml(row.ban_target || row.ip)}">해제</button>`
          : `<button type="button" class="sub-btn" data-access-action="block" data-target="${escapeHtml(row.ip)}">차단</button>`;
        return `<div class="ip-block-row access-log-row" data-ip="${escapeHtml(row.ip)}">
          <span class="ip-block-target">${escapeHtml(row.ip)}</span>
          ${row.banned ? '<span class="ip-block-badge auto">차단중</span>' : ''}
          <span class="ip-block-meta">${Number(row.count)}건 · 최근 ${escapeHtml(row.last_seen_text || '')}</span>
          <span class="ip-block-reason" title="${escapeHtml(top)}">${escapeHtml(top)}</span>
          ${banBtn}
        </div>`;
      }).join('') : '<div class="ip-block-empty">저장된 접속 시도 이력이 없습니다.</div>';
    }
    if (detailList) {
      detailList.innerHTML = events.length ? events.map((ev) => `
        <div class="ip-block-row access-log-row">
          <span class="ip-block-meta">${escapeHtml(ev.ts_text || '')}</span>
          <span class="ip-block-target">${escapeHtml(ev.ip)}</span>
          <span class="ip-block-meta">${escapeHtml(ev.method)} ${escapeHtml(ev.path)}</span>
          <span class="ip-block-meta">HTTP ${Number(ev.status_code || 0)}</span>
          ${outcomeBadge(ev.outcome, ev.outcome_label || ev.outcome)}
          <span class="ip-block-reason">${escapeHtml(ev.note || '')}</span>
          <span class="access-log-ua" title="${escapeHtml(ev.user_agent || '')}">${escapeHtml(ev.user_agent || '')}</span>
        </div>`).join('') : '<div class="ip-block-empty">조건에 맞는 접속 시도 이력이 없습니다.</div>';
    }
    const bits = [`표시 ${events.length}건 / 저장 ${Number((data || {}).total_stored || 0)}건`, `IP ${summary.length}개`];
    if (data && data.filters && data.filters.ip) bits.push(`IP 검색: ${data.filters.ip}`);
    ipBlockNote('accessLogNote', bits.join(' · '));
    applyAccessLogView();
  }

  async function loadAccessLog() {
    if (!$('accessLogPanel')) return;
    const params = new URLSearchParams();
    params.set('limit', '200');
    const outcome = $('accessLogOutcome')?.value || 'all';
    const ip = ($('accessLogIp')?.value || '').trim();
    if (outcome && outcome !== 'all') params.set('outcome', outcome);
    if (ip) params.set('ip', ip);
    try {
      const data = await sendJson('GET', '/api/external-access/history?' + params.toString());
      accessLogState.data = data;
      renderAccessLog(data);
    } catch (e) {
      ipBlockNote('accessLogNote', '❌ ' + e.message, 'bad');
    }
  }

  async function clearAccessLog() {
    const ip = ($('accessLogIp')?.value || '').trim();
    const msg = ip ? `${ip} 의 접속 시도 이력을 지울까요?` : '접속 시도 이력을 모두 비울까요? (되돌릴 수 없습니다)';
    if (!window.confirm(msg)) return;
    try {
      const data = await sendJson('POST', '/api/external-access/history/clear', ip ? { ip } : {});
      ipBlockNote('accessLogNote', `🧹 ${Number(data.cleared || 0)}건의 이력을 비웠습니다.`, 'ok');
      await loadAccessLog();
    } catch (e) {
      ipBlockNote('accessLogNote', '❌ ' + e.message, 'bad');
    }
  }

  async function actOnIpFromHistory(action, target) {
    const ip = String(target || '').trim();
    if (!ip) return;
    try {
      if (action === 'block') {
        const hours = $('ipBlockHours')?.value ?? '24';
        const data = await addIpBlock(ip, '접속 이력에서 차단', hours);
        state.ipBlocks = data;
        renderIpBlocks(data);
        ipBlockNote('accessLogNote', `🛡️ ${ip} 차단을 추가했습니다.`, 'ok');
      } else {
        const data = await removeIpBlock(ip);
        state.ipBlocks = data;
        renderIpBlocks(data);
        ipBlockNote('accessLogNote', `🔓 ${ip} 차단을 해제했습니다.`, 'ok');
      }
      await loadAccessLog();
    } catch (e) {
      ipBlockNote('accessLogNote', '❌ ' + e.message, 'bad');
    }
  }

  $('ipBlockConfigSaveBtn')?.addEventListener('click', saveIpBlockConfig);
  $('ipBlockReloadBtn')?.addEventListener('click', () => { loadIpBlocks(); loadAccessLog(); });
  $('ipBlockAddBtn')?.addEventListener('click', onAddIpBlock);
  $('ipBlockList')?.addEventListener('click', async (ev) => {
    const btn = ev.target.closest('[data-ip-block-action="remove"]');
    if (!btn) return;
    try {
      const data = await removeIpBlock(btn.dataset.target);
      state.ipBlocks = data;
      renderIpBlocks(data);
      ipBlockNote('ipBlockAddNote', `🔓 ${btn.dataset.target} 차단을 해제했습니다.`, 'ok');
      loadAccessLog();
    } catch (e) {
      ipBlockNote('ipBlockAddNote', '❌ ' + e.message, 'bad');
    }
  });
  $('accessLogRefreshBtn')?.addEventListener('click', loadAccessLog);
  $('accessLogClearBtn')?.addEventListener('click', clearAccessLog);
  $('accessLogOutcome')?.addEventListener('change', loadAccessLog);
  $('accessLogIp')?.addEventListener('keydown', (ev) => { if (ev.key === 'Enter') loadAccessLog(); });
  $('accessLogViewSummaryBtn')?.addEventListener('click', () => { accessLogState.view = 'summary'; applyAccessLogView(); });
  $('accessLogViewDetailBtn')?.addEventListener('click', () => { accessLogState.view = 'detail'; applyAccessLogView(); });
  $('accessLogSummaryList')?.addEventListener('click', (ev) => {
    const btn = ev.target.closest('[data-access-action]');
    if (btn) actOnIpFromHistory(btn.dataset.accessAction, btn.dataset.target);
  });

  panel.addEventListener('click', (ev) => {
    const b = ev.target.closest('[data-act]');
    if (!b) return;
    if (b.dataset.act === 'refresh') { note('Drive에서 목록을 받는 중...'); load(true).then(() => { if (!$('backupNote').classList.contains('bad')) note(''); }); }
    else act(b.dataset.act);
  });
  panel.addEventListener('change', (ev) => {
    if (ev.target.id === 'backupPoint') state.point = ev.target.value;
    else if (ev.target.closest('.backup-sets')) {
      if (ev.target.checked) state.sets.add(ev.target.value);
      else state.sets.delete(ev.target.value);
    } else return;   // ⚙️ 설정 입력칸 변경은 여기서 다시 그리지 않습니다
    state.preview = null;
    render();
  });
  document.addEventListener('visibilitychange', () => { if (visible() && state.data) load(); });

  window.backupPanel = { open: () => { load(); loadExternalAlert(); loadIpBlocks(); loadAccessLog(); }, openConfig: () => { if (!state.configLoaded) loadConfig(); },
                         openExternalAlert: () => { loadExternalAlert(); loadIpBlocks(); loadAccessLog(); } };
})();
