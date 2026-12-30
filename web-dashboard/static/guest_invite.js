// 🔗 Settings › 초대 링크 (게스트) — PIN 필수 + 원본 다운로드 허용 URL 초대장 관리 (관리자 전용)
// dashboard.html 의 공용 함수(readApiJson, adminLogin)를 씁니다.
// 비관리자 HTML 에는 #guestInvitePanel 이 아예 없습니다 (그때는 아무것도 하지 않습니다).
(() => {
  const $ = (id) => document.getElementById(id);
  const panel = $('guestInvitePanel');
  if (!panel) {
    window.guestInvitePanel = { open: () => {} };
    return;
  }

  const state = { invites: [], loaded: false, busy: false, albums: null, lastUrl: '' };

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

  const note = (text, bad = false) => {
    const el = $('guestInviteNoteMsg');
    if (!el) return;
    el.textContent = text || '';
    el.classList.toggle('bad', !!bad);
  };

  // ---------------- 범위 입력 칸 표시/숨김

  function updateScopeFields() {
    const type = $('guestInviteScope').value;
    panel.querySelectorAll('[data-guest-scope]').forEach((label) => {
      label.classList.toggle('guest-invite-hidden', label.dataset.guestScope !== type);
    });
  }

  function buildScope() {
    const type = $('guestInviteScope').value;
    if (type === 'tags') {
      const tags = $('guestInviteTags').value.split(',').map((s) => s.trim().replace(/^#/, '')).filter(Boolean);
      return { type: 'tags', tags };
    }
    if (type === 'album') {
      const albumId = Number($('guestInviteAlbum').value);
      return { type: 'album', album_id: albumId };
    }
    if (type === 'date') {
      const scope = { type: 'date' };
      if ($('guestInviteFrom').value) scope.from = $('guestInviteFrom').value;
      if ($('guestInviteTo').value) scope.to = $('guestInviteTo').value;
      return scope;
    }
    if (type === 'photos') {
      const ids = $('guestInvitePhotoIds').value.split(/[,\s]+/).map((s) => Number(s.trim())).filter((n) => n > 0);
      return { type: 'photos', ids };
    }
    return { type: 'all' };
  }

  // ---------------- 앨범 목록 (주제 앨범 범위용)

  async function loadAlbums() {
    if (state.albums) return;
    try {
      const resp = await fetch('/api/photos/albums');
      const data = await readApiJson(resp);
      if (!resp.ok) return;
      state.albums = Array.isArray(data.topics) ? data.topics : [];
      const sel = $('guestInviteAlbum');
      sel.textContent = '';
      const none = document.createElement('option');
      none.value = '';
      none.textContent = state.albums.length ? '앨범을 고르세요' : '주제 앨범이 없습니다';
      sel.appendChild(none);
      state.albums.forEach((album) => {
        const opt = document.createElement('option');
        opt.value = String(album.key);
        opt.textContent = `${album.title} (사진 ${album.count}장)`;
        sel.appendChild(opt);
      });
    } catch (e) { /* 앨범 목록을 못 받아도 다른 범위는 됩니다 */ }
  }

  // ---------------- 생성

  async function createInvite() {
    if (state.busy) return;
    const pin = $('guestInvitePin').value.trim();
    if (!/^\d{4,6}$/.test(pin)) {
      note('PIN은 4~6자리 숫자로 꼭 넣어 주세요 (필수).', true);
      $('guestInvitePin').focus();
      return;
    }
    const days = Number($('guestInviteDays').value);
    if (!Number.isInteger(days) || days < 1 || days > 30) {
      note('만료일은 1~30일 사이로 넣어 주세요.', true);
      $('guestInviteDays').focus();
      return;
    }
    const scope = buildScope();
    if (scope.type === 'tags' && !scope.tags.length) { note('태그를 하나 이상 넣어 주세요.', true); return; }
    if (scope.type === 'album' && !scope.album_id) { note('앨범을 골라 주세요.', true); return; }
    if (scope.type === 'date' && !scope.from && !scope.to) { note('시작일이나 종료일 중 하나는 넣어 주세요.', true); return; }
    if (scope.type === 'photos' && !scope.ids.length) { note('사진 ID를 하나 이상 넣어 주세요.', true); return; }

    const body = {
      label: $('guestInviteLabel').value.trim(),
      scope,
      expires_days: days,
      pin,
      allow_download: $('guestInviteAllowDownload').checked,
      max_sessions: $('guestInviteOneTime').checked ? 1 : 0,
      note: $('guestInviteNote').value.trim(),
    };
    const btn = $('guestInviteCreateBtn');
    btn.disabled = true;
    state.busy = true;
    note('초대 링크를 만들고 있습니다…');
    try {
      const data = await sendJson('POST', '/api/admin/invites', body);
      state.lastUrl = data.url || '';
      $('guestInviteUrl').value = state.lastUrl;
      const inv = data.invite || {};
      $('guestInviteCreatedMeta').textContent =
        `${inv.scope_summary || ''} · 지금 이 범위의 사진 ${Number(inv.photo_count || 0)}장 · 만료 ${inv.expires_text || ''} · ` +
        `PIN 필수 · ${inv.allow_download ? '원본 다운로드 허용' : '다운로드 끔'}${inv.max_sessions === 1 ? ' · 1회용' : ''}`;
      $('guestInviteCreated').hidden = false;
      $('guestInvitePin').value = '';
      note('✅ 초대 링크를 만들었습니다. 링크는 지금 한 번만 보여 줍니다 — 복사해서 전달하세요.');
      await load(true);
    } catch (e) {
      note(e.message || '초대를 만들지 못했습니다.', true);
    } finally {
      btn.disabled = false;
      state.busy = false;
    }
  }

  async function copyLink() {
    const input = $('guestInviteUrl');
    const text = input.value || state.lastUrl;
    if (!text) return;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        input.focus();
        input.select();
        document.execCommand('copy');
      }
      note('📋 초대 링크를 복사했습니다.');
    } catch (e) {
      input.focus();
      input.select();
      note('복사 버튼을 누르지 못했습니다 — 링크를 길게 눌러 직접 복사해 주세요.', true);
    }
  }

  // ---------------- 목록

  const STATUS_TEXT = { active: '유효', expired: '만료됨', revoked: '폐기됨', exhausted: '사용됨' };

  function badge(text, cls) {
    const span = document.createElement('span');
    span.className = 'guest-invite-badge' + (cls ? ` ${cls}` : '');
    span.textContent = text;
    return span;
  }

  function itemButton(text, title, disabled, onClick) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = text;
    if (title) btn.title = title;
    btn.disabled = !!disabled;
    btn.addEventListener('click', onClick);
    return btn;
  }

  function renderInvites() {
    const list = $('guestInviteList');
    list.textContent = '';
    if (!state.invites.length) {
      const empty = document.createElement('div');
      empty.className = 'sub';
      empty.textContent = '아직 만든 초대 링크가 없습니다.';
      list.appendChild(empty);
      return;
    }
    state.invites.forEach((inv) => {
      const box = document.createElement('div');
      box.className = 'guest-invite-item';

      const head = document.createElement('div');
      head.className = 'guest-invite-item-head';
      const title = document.createElement('span');
      title.className = 'guest-invite-item-title';
      title.textContent = `#${inv.id} ${inv.label || '사진 초대장'}`;
      head.appendChild(title);
      head.appendChild(badge(STATUS_TEXT[inv.status] || inv.status, inv.status));
      head.appendChild(badge(inv.pin_set ? '🔐 PIN' : 'PIN 없음'));
      head.appendChild(badge(inv.allow_download ? '⤓ 다운로드 허용' : '다운로드 끔'));
      if (inv.max_sessions === 1) head.appendChild(badge('1회용'));
      if (inv.pin_locked) head.appendChild(badge('PIN 잠김', 'expired'));
      box.appendChild(head);

      const meta1 = document.createElement('div');
      meta1.className = 'guest-invite-item-meta';
      meta1.textContent = `범위: ${inv.scope_summary || ''} · 지금 볼 수 있는 사진 ${Number(inv.photo_count || 0)}장`;
      box.appendChild(meta1);

      const meta2 = document.createElement('div');
      meta2.className = 'guest-invite-item-meta';
      const parts = [
        `만료 ${inv.expires_text || ''}`,
        `열람 세션 ${Number(inv.session_count || 0)}${inv.max_sessions ? `/${inv.max_sessions}` : ''} (지금 유효 ${Number(inv.active_sessions || 0)})`,
        `접근 기록 ${Number(inv.access_count || 0)}건`,
      ];
      if (inv.last_access_text) parts.push(`마지막 접속 ${inv.last_access_text}${inv.last_ip ? ` (${inv.last_ip})` : ''}`);
      if (inv.revoked_at) parts.push(`폐기 ${new Date(Number(inv.revoked_at) * 1000).toLocaleString()}`);
      meta2.textContent = parts.join(' · ');
      box.appendChild(meta2);

      if (inv.note) {
        const meta3 = document.createElement('div');
        meta3.className = 'guest-invite-item-meta';
        meta3.textContent = `메모: ${inv.note}`;
        box.appendChild(meta3);
      }

      const actions = document.createElement('div');
      actions.className = 'guest-invite-item-actions';
      actions.appendChild(itemButton('⏱ 7일 연장', '만료를 7일 더 늘립니다 (최대 30일)', inv.revoked, () => patchInvite(inv, { expires_days: 7 }, '만료를 연장했습니다.')));
      actions.appendChild(itemButton(inv.allow_download ? '⤓ 다운로드 끄기' : '⤓ 다운로드 켜기', '원본 다운로드 허용을 바꿉니다', inv.revoked,
        () => patchInvite(inv, { allow_download: !inv.allow_download }, inv.allow_download ? '다운로드를 껐습니다.' : '다운로드를 허용했습니다.')));
      actions.appendChild(itemButton('🗑 폐기', '이 초대를 즉시 무효로 만듭니다 (되돌릴 수 없음)', inv.revoked, () => revokeInvite(inv)));
      box.appendChild(actions);

      list.appendChild(box);
    });
  }

  async function load(force = false) {
    if (!force && state.loaded) return;
    try {
      const data = await sendJson('GET', '/api/admin/invites');
      state.invites = Array.isArray(data.invites) ? data.invites : [];
      state.loaded = true;
      renderInvites();
    } catch (e) {
      note(e.message || '초대 목록을 불러오지 못했습니다.', true);
    }
  }

  async function patchInvite(inv, body, okText) {
    try {
      const data = await sendJson('PATCH', `/api/admin/invites/${Number(inv.id)}`, body);
      const idx = state.invites.findIndex((it) => it.id === inv.id);
      if (idx >= 0 && data.invite) state.invites[idx] = data.invite;
      renderInvites();
      note(`✅ ${okText}`);
    } catch (e) {
      note(e.message || '초대를 바꾸지 못했습니다.', true);
    }
  }

  async function revokeInvite(inv) {
    if (!confirm(`초대 #${inv.id} '${inv.label || '사진 초대장'}'을(를) 폐기할까요?\n\n폐기하면 지금 열려 있는 기기에서도 바로 볼 수 없게 됩니다.`)) return;
    try {
      const data = await sendJson('POST', `/api/admin/invites/${Number(inv.id)}/revoke`);
      const idx = state.invites.findIndex((it) => it.id === inv.id);
      if (idx >= 0 && data.invite) state.invites[idx] = data.invite;
      renderInvites();
      note('✅ 초대를 폐기했습니다.');
    } catch (e) {
      note(e.message || '초대를 폐기하지 못했습니다.', true);
    }
  }

  function open() {
    updateScopeFields();
    loadAlbums();
    load(true);
  }

  $('guestInviteScope').addEventListener('change', updateScopeFields);
  $('guestInviteCreateBtn').addEventListener('click', createInvite);
  $('guestInviteCopyBtn').addEventListener('click', copyLink);
  $('guestInviteReloadBtn').addEventListener('click', () => {
    state.loaded = false;
    note('');
    load(true);
  });

  window.guestInvitePanel = { open };
})();
