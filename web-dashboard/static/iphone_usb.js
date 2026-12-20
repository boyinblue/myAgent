// Settings 탭의 📱 iPhone USB 자동 복사. dashboard.html 의 공용 함수(readApiJson, ensureAdmin)를 씁니다.
// - GET  /api/iphone-usb/status            진행 상태 · 연결된 기기 · 등록된 기기 · 최근 기록 · 전역 설정
// - POST /api/iphone-usb/devices/<udid>    기기 별칭 · 저장 하위 폴더 · 자동 복사 설정 저장
// - POST /api/iphone-usb/sync              지금 복사 / 미리보기(dry-run)
// - POST /api/iphone-usb/config            전역 설정(enabled, auto_sync_default)
// 모두 관리자 전용입니다. 관리자가 아니면 ensureAdmin() 으로 로그인 창을 띄우고 같은 요청을 이어서 보냅니다.

(() => {
  const $ = (id) => document.getElementById(id);
  const POLL_MS = 4000;
  let pollTimer = null;
  let lastSignature = '';
  let lastData = null;
  let busy = false;

  const esc = (value) => String(value == null ? '' : value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

  const note = (text, kind) => {
    const el = $('usbNote');
    if (!el) return;
    el.textContent = text || '';
    el.classList.toggle('bad', kind === 'bad');
    el.classList.toggle('ok', kind === 'ok');
  };

  const fmtTime = (value) => {
    if (!value) return '';
    const date = new Date(String(value).replace(/([+-]\d{2})(\d{2})$/, '$1:$2'));
    if (isNaN(date.getTime())) return String(value);
    const p = (n) => String(n).padStart(2, '0');
    return `${date.getFullYear()}-${p(date.getMonth() + 1)}-${p(date.getDate())} ${p(date.getHours())}:${p(date.getMinutes())}`;
  };

  async function request(method, path, body, adminText) {
    const send = () => fetch(`/api/iphone-usb${path}`, body === undefined ? { method } : {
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

  function deviceMeta(d) {
    const parts = [];
    if (d.last_sync_at) {
      parts.push(`마지막 복사 ${fmtTime(d.last_sync_at)} · 새 ${d.last_copied || 0}개` +
        ((d.last_skipped || 0) ? ` · 건너뜀 ${d.last_skipped || 0}개` : '') +
        ((d.last_failed || 0) ? ` · 실패 ${d.last_failed || 0}개` : ''));
    } else if (d.last_seen) {
      parts.push(`마지막 연결 ${fmtTime(d.last_seen)} · 아직 복사 기록 없음`);
    } else if (d.connected) {
      parts.push('연결됨 · 아직 복사 기록 없음');
    } else {
      parts.push('아직 복사 기록이 없습니다');
    }
    let html = `<div class="usb-device-meta">${esc(parts.join(''))}</div>`;
    if (d.last_error) html += `<div class="usb-device-meta bad">⚠️ ${esc(d.last_error)}</div>`;
    return html;
  }

  function deviceHtml(d) {
    const name = d.alias || d.device_name || `iPhone ${d.udid_short}`;
    const placeholder = d.device_name || '예: 세진 iPhone, 와이프 iPhone';
    const chips = [];
    chips.push(`<span class="usb-chip ${d.connected ? 'on' : 'off'}">${d.connected ? '연결됨' : '연결 안 됨'}</span>`);
    if (!d.registered) chips.push('<span class="usb-chip new">새 기기</span>');
    if (!d.auto_sync) chips.push('<span class="usb-chip off">자동 복사 꺼짐</span>');
    const disabled = d.connected ? '' : 'disabled title="아이폰을 USB로 연결했을 때 복사할 수 있습니다"';
    return `
      <div class="usb-device${d.connected ? ' connected' : ''}" data-udid="${esc(d.udid)}">
        <div class="usb-device-head">
          <strong class="usb-device-name">${esc(name)}</strong>
          <span class="usb-chips">${chips.join('')}</span>
          <code class="usb-udid" title="${esc(d.udid)}">UDID ${esc(d.udid_short)}</code>
        </div>
        <div class="usb-device-grid">
          <label>별칭<input type="text" data-field="alias" value="${esc(d.alias)}" placeholder="${esc(placeholder)}" maxlength="60" autocomplete="off"></label>
          <label>저장 하위 폴더<input type="text" data-field="subfolder" value="${esc(d.subfolder)}" maxlength="60" autocomplete="off" autocapitalize="none" spellcheck="false"></label>
          <label class="usb-toggle usb-auto"><input type="checkbox" data-field="auto_sync"${d.auto_sync ? ' checked' : ''}> 자동 복사</label>
        </div>
        ${deviceMeta(d)}
        <div class="usb-device-actions">
          <button type="button" data-act="save" class="usb-save">💾 저장</button>
          <button type="button" data-act="sync" class="usb-sync-one" ${disabled}>지금 복사</button>
          <button type="button" data-act="dry" class="usb-dry" ${disabled}>미리보기</button>
        </div>
      </div>`;
  }

  function signatureOf(data) {
    const devices = data.devices || [];
    return devices.map((d) => [
      d.udid, d.connected ? 1 : 0, d.registered ? 1 : 0, d.alias || '', d.subfolder || '',
      d.auto_sync ? 1 : 0, d.device_name || '', d.last_sync_at || '', d.last_copied || 0,
      d.last_skipped || 0, d.last_failed || 0, d.last_error || '',
    ].join('|')).join('||');
  }

  function renderDevices(data, force) {
    const box = $('usbDevices');
    if (!box) return;
    const devices = data.devices || [];
    const signature = signatureOf(data);
    if (!force && signature === lastSignature) return;
    // 다른 입력칸(별칭 등)을 고치는 중이면 글자가 지워지지 않게 다시 그리지 않습니다
    if (!force && box.contains(document.activeElement) && document.activeElement.tagName === 'INPUT') return;
    lastSignature = signature;
    if (!devices.length) {
      box.innerHTML = '<p class="sub">등록되거나 연결된 아이폰이 없습니다. 아이폰을 USB로 연결하면 기기가 여기에 나타납니다.</p>';
      return;
    }
    box.innerHTML = devices.map(deviceHtml).join('');
  }

  function renderStatus(data) {
    const st = data.status || {};
    const missing = data.missing_tools || [];
    const scriptOk = Boolean(data.script && data.script.exists);
    const connected = data.connected_devices || [];
    const badge = $('usbBadge');
    const hint = $('usbInstallHint');
    const line = $('usbStatusLine');

    if (badge) {
      badge.className = 'usb-badge';
      const active = Boolean(data.running) && Boolean(st.active);
      if (missing.length || !scriptOk) {
        badge.textContent = missing.length ? 'libimobiledevice 미설치' : '복사 스크립트 없음';
        badge.classList.add('bad');
      } else if (active && st.state === 'copying') {
        const done = (st.copied || 0) + (st.skipped || 0) + (st.failed || 0);
        badge.textContent = st.total > 0 ? `복사 중 · ${done}/${st.total}장` : '복사 중';
        badge.classList.add('working');
      } else if (active && st.state === 'mounting') {
        badge.textContent = '복사 준비 중';
        badge.classList.add('working');
      } else if (active && st.state === 'indexing') {
        badge.textContent = '인덱싱 중';
        badge.classList.add('working');
      } else if (st.state === 'waiting') {
        badge.textContent = '기기 확인 중';
        badge.classList.add('working');
      } else if (connected.length) {
        badge.textContent = `연결됨 · ${connected.length}대`;
        badge.classList.add('on');
      } else {
        badge.textContent = '연결 안 됨';
      }
    }

    if (hint) {
      if (missing.length) {
        hint.style.display = '';
        hint.innerHTML = 'USB 자동 복사를 쓰려면 라즈베리파이에서 한 번 설치하세요.<br>' +
          `<code>${esc(data.install_hint || '')}</code><br>` +
          '<code>sudo bash scripts/linux/iphone-usb-sync/install.sh</code>' +
          `<span class="sub"> (없는 도구: ${esc(missing.join(', '))})</span>`;
      } else if (!scriptOk) {
        hint.style.display = '';
        hint.innerHTML = `복사 스크립트를 찾을 수 없습니다: <code>${esc(data.script ? data.script.path : '')}</code>`;
      } else {
        hint.style.display = 'none';
        hint.innerHTML = '';
      }
    }

    if (line) {
      const bits = [];
      const active = Boolean(data.running) && Boolean(st.active);
      if (active) {
        const name = st.alias || st.device_name || '';
        if (st.state === 'copying') {
          bits.push(`USB 복사 중${name ? ` (${name})` : ''}${st.current_file ? ` · ${st.current_file}` : ''}`);
        } else if (st.state === 'indexing') {
          bits.push('사진 인덱스 실행 중...');
        } else if (st.state === 'mounting') {
          bits.push(`아이폰 연결 준비 중${name ? ` (${name})` : ''}...`);
        } else {
          bits.push('기기를 찾는 중...');
        }
      } else if (st.last_sync_at) {
        const name = st.alias || st.device_name || '';
        bits.push(`마지막 복사 ${fmtTime(st.last_sync_at)}${name ? ` · ${name}` : ''} · 새 파일 ${st.copied || 0}개` +
          ((st.skipped || 0) ? `, 건너뜀 ${st.skipped || 0}개` : ''));
      } else if (connected.length) {
        bits.push(`USB 아이폰 연결됨 (${connected.map((d) => d.alias || d.device_name || d.udid_short).join(', ')})`);
      } else {
        bits.push('USB로 연결된 아이폰이 없습니다.');
      }
      if (st.last_error && !active) bits.push(`⚠️ ${st.last_error}`);
      line.textContent = bits.join(' · ');
      line.classList.toggle('bad', Boolean(st.last_error) && !active);
    }

    const enabledEl = $('usbEnabled');
    const autoEl = $('usbAutoDefault');
    if (enabledEl) enabledEl.checked = Boolean(data.config && data.config.enabled);
    if (autoEl) autoEl.checked = Boolean(data.config && data.config.auto_sync_default);

    const syncAll = $('usbSyncAllBtn');
    if (syncAll) {
      const canSync = scriptOk && !missing.length && connected.length > 0 && !data.running &&
        Boolean(data.config && data.config.enabled);
      syncAll.disabled = !canSync;
      syncAll.title = canSync ? '' : (!connected.length ? '연결된 아이폰이 없습니다' : '지금은 복사할 수 없습니다');
    }

    const recentEl = $('usbRecent');
    if (recentEl) {
      const items = data.recent_log || [];
      if (!items.length) {
        recentEl.innerHTML = '<li class="sub">최근 기록이 없습니다.</li>';
      } else {
        recentEl.innerHTML = items.slice(0, 12).map((item) => {
          const level = (item.level || 'INFO').toUpperCase();
          return `<li class="${level === 'ERROR' ? 'bad' : (level === 'WARN' ? 'warn' : '')}">` +
            `<span class="sub">${esc(fmtTime(item.at))}</span> ${esc(item.message || '')}</li>`;
        }).join('');
      }
    }
  }

  function render(data, force) {
    lastData = data;
    renderStatus(data);
    renderDevices(data, force);
  }

  async function load(force) {
    try {
      const data = await request('GET', '/status', undefined);
      render(data, Boolean(force));
    } catch (e) {
      note(e.message, 'bad');
    }
  }

  async function saveDevice(udid, body, okText) {
    note('저장하는 중...');
    try {
      await request('POST', `/devices/${encodeURIComponent(udid)}`, body,
        'iPhone USB 설정을 저장하려면 관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요.');
      note(okText || '💾 저장했습니다.', 'ok');
      lastSignature = '';
      await load(true);
      return true;
    } catch (e) {
      note('❌ ' + e.message, 'bad');
      return false;
    }
  }

  function rowFor(el) {
    return el && el.closest ? el.closest('.usb-device') : null;
  }

  function valuesOf(row) {
    const val = (field) => {
      const input = row.querySelector(`[data-field="${field}"]`);
      return input ? input.value.trim() : '';
    };
    const toggle = row.querySelector('[data-field="auto_sync"]');
    return {
      alias: val('alias'),
      subfolder: val('subfolder'),
      auto_sync: toggle ? toggle.checked : true,
    };
  }

  async function startSync(udid, dryRun, label) {
    if (busy) return;
    busy = true;
    note(dryRun ? '🧪 미리보기를 시작하는 중...' : '🔄 복사를 시작하는 중...');
    try {
      await request('POST', '/sync', udid ? { udid, dry_run: Boolean(dryRun) } : { dry_run: Boolean(dryRun) },
        'USB 복사를 시작하려면 관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요.');
      note(`${dryRun ? '🧪 미리보기' : '🔄 복사'}를 시작했습니다${label ? ` — ${label}` : ''}. 결과는 아래 기록에 보입니다.`, 'ok');
      setTimeout(() => load(true), 800);
      setTimeout(() => load(false), 2500);
    } catch (e) {
      note('❌ ' + e.message, 'bad');
    } finally {
      busy = false;
    }
  }

  async function saveConfig(patch) {
    note('설정을 저장하는 중...');
    try {
      await request('POST', '/config', patch,
        'iPhone USB 설정을 바꾸려면 관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요.');
      note('💾 설정을 저장했습니다.', 'ok');
      await load(true);
    } catch (e) {
      note('❌ ' + e.message, 'bad');
      await load(false);
    }
  }

  function bind() {
    const devices = $('usbDevices');
    if (devices) {
      devices.addEventListener('click', async (event) => {
        const btn = event.target.closest('button[data-act]');
        if (!btn) return;
        const row = rowFor(btn);
        if (!row) return;
        const udid = row.getAttribute('data-udid');
        const act = btn.getAttribute('data-act');
        const values = valuesOf(row);
        if (act === 'save') {
          await saveDevice(udid, { alias: values.alias, subfolder: values.subfolder, auto_sync: values.auto_sync },
            '💾 기기 설정을 저장했습니다.');
        } else if (act === 'sync') {
          await startSync(udid, false, values.alias || '');
        } else if (act === 'dry') {
          await startSync(udid, true, values.alias || '');
        }
      });
      devices.addEventListener('change', (event) => {
        const input = event.target;
        if (!input || input.getAttribute('data-field') !== 'auto_sync') return;
        const row = rowFor(input);
        if (!row) return;
        const udid = row.getAttribute('data-udid');
        saveDevice(udid, { auto_sync: Boolean(input.checked) },
          input.checked ? '자동 복사를 켰습니다.' : '자동 복사를 껐습니다.');
      });
    }

    const enabledEl = $('usbEnabled');
    if (enabledEl) enabledEl.addEventListener('change', () => saveConfig({ enabled: Boolean(enabledEl.checked) }));
    const autoEl = $('usbAutoDefault');
    if (autoEl) autoEl.addEventListener('change', () => saveConfig({ auto_sync_default: Boolean(autoEl.checked) }));
    const syncAll = $('usbSyncAllBtn');
    if (syncAll) syncAll.addEventListener('click', () => startSync('', false, '전체'));
  }

  function pollTick() {
    if (document.hidden) return;
    const section = $('tab-settings');
    if (!section || !section.classList.contains('active')) return;
    if (busy) return;
    load(false);
  }

  function startPolling() {
    if (pollTimer) return;
    pollTimer = setInterval(pollTick, POLL_MS);
  }

  window.iphoneUsbPanel = {
    open: () => {
      lastSignature = '';
      load(true);
      startPolling();
    },
    refresh: () => load(true),
  };

  if ($('iphoneUsbPanel')) bind();
})();
