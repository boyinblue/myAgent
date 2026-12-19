// Settings 탭의 ⚡ PC 깨우기 (Wake-on-LAN). dashboard.html 의 공용 함수(readApiJson, ensureAdmin)를 씁니다.
// - GET  /api/settings/wol       불러오기 (로그인한 사람 누구나)
// - PUT  /api/settings/wol       저장 (관리자)
// - POST /api/settings/wol/wake  지금 깨우기 — 저장된(또는 입력칸에 적은) MAC 으로 매직 패킷 발송 (관리자)

(() => {
  const $ = (id) => document.getElementById(id);

  const note = (text, kind = '') => {
    const el = $('wolNote');
    el.textContent = text;
    el.classList.toggle('bad', kind === 'bad');
    el.classList.toggle('ok', kind === 'ok');
  };

  function render(data) {
    $('wolEnabled').checked = Boolean(data.enabled);
    $('wolMac').value = data.mac || '';
    $('wolBroadcast').value = data.broadcast || '255.255.255.255';
    $('wolPort').value = data.port ?? 9;
    $('wolWait').value = data.wait_seconds ?? 45;
    const state = $('wolState');
    const configured = Boolean(data.mac);
    state.textContent = !configured
      ? 'MAC 주소를 입력하고 저장하면 자동 깨우기가 동작합니다.'
      : data.enabled ? `자동 깨우기 켜짐 · ${data.mac}` : `자동 깨우기 꺼짐 · ${data.mac}`;
    state.classList.toggle('on', configured && Boolean(data.enabled));
  }

  // 관리자가 아니면 ensureAdmin() 로 로그인 창을 띄우고, 로그인에 성공하면 같은 요청을 이어서 보냅니다.
  async function request(method, path = '', body, adminText) {
    const send = () => fetch(`/api/settings/wol${path}`, body === undefined ? { method } : {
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

  async function load() {
    try {
      render(await request('GET'));
    } catch (e) {
      note(e.message, 'bad');
    }
  }

  async function save() {
    const body = {
      enabled: $('wolEnabled').checked,
      mac: $('wolMac').value.trim(),
      broadcast: $('wolBroadcast').value.trim() || '255.255.255.255',
      port: Number($('wolPort').value || 9),
      wait_seconds: Number($('wolWait').value || 45),
    };
    note('저장하는 중...');
    try {
      const data = await request('PUT', '', body,
        'PC 깨우기 설정을 저장하려면 관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요.');
      render(data);
      note(data.mac ? '💾 저장했습니다.' : '💾 저장했습니다. MAC 주소가 비어 있어 자동 깨우기가 해제됐습니다.', 'ok');
    } catch (e) {
      note('❌ ' + e.message, 'bad');
    }
  }

  async function wakeNow() {
    const body = {};
    const typedMac = $('wolMac').value.trim();
    if (typedMac) body.mac = typedMac;
    const broadcast = $('wolBroadcast').value.trim();
    if (broadcast) body.broadcast = broadcast;
    const port = Number($('wolPort').value);
    if (port) body.port = port;
    note('⚡ 매직 패킷을 보내는 중...');
    try {
      const data = await request('POST', '/wake', body,
        'PC를 깨우려면 관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요.');
      note(`⚡ 매직 패킷을 보냈습니다 (${data.mac} → ${data.broadcast}:${data.port}, ${data.packet_bytes}바이트)`, 'ok');
    } catch (e) {
      note('❌ ' + e.message, 'bad');
    }
  }

  $('wolSaveBtn').addEventListener('click', save);
  $('wolWakeBtn').addEventListener('click', wakeNow);
  $('wolEnabled').addEventListener('change', () => note('변경한 내용은 💾 저장을 눌러야 반영됩니다.'));
  $('wolMac').addEventListener('input', () => note('변경한 내용은 💾 저장을 눌러야 반영됩니다.'));

  window.wolPanel = { open: () => load() };
})();
