// 📱 아이폰 앱 QR 연결 (관리자 전용)
// 버튼을 누르면 POST /api/phone/pairing/create 로 5분짜리 1회용 페어링 코드를 받아
// QR(SVG)과 남은 시간을 보여 줍니다. 서버는 코드의 해시만 저장하고 응답에도 토큰 원문이 없습니다.
(function () {
  'use strict';

  let countdownTimer = null;
  let expiresAtEpoch = 0;

  function byId(id) { return document.getElementById(id); }

  function csrf() {
    return (typeof window.csrfToken === 'function' && window.csrfToken()) || '';
  }

  function stopCountdown() {
    if (countdownTimer) {
      clearInterval(countdownTimer);
      countdownTimer = null;
    }
  }

  function renderRemaining() {
    const el = byId('phonePairingCountdown');
    const expired = byId('phonePairingExpired');
    const left = Math.max(0, Math.ceil(expiresAtEpoch - Date.now() / 1000));
    const mm = String(Math.floor(left / 60)).padStart(1, '0');
    const ss = String(left % 60).padStart(2, '0');
    if (el) el.textContent = `${mm}:${ss}`;
    if (left <= 0) {
      stopCountdown();
      if (expired) expired.hidden = false;
    }
  }

  function startCountdown(epoch) {
    stopCountdown();
    expiresAtEpoch = Number(epoch) || 0;
    const expired = byId('phonePairingExpired');
    if (expired) expired.hidden = true;
    if (!expiresAtEpoch) return;
    renderRemaining();
    if (expiresAtEpoch > Date.now() / 1000) {
      countdownTimer = setInterval(renderRemaining, 1000);
    }
  }

  function setNote(text) {
    const note = byId('phonePairingNote');
    if (note) note.textContent = text || '';
    const cardNote = byId('phonePairingCardNote');
    if (cardNote) cardNote.textContent = text || '';
  }

  window.openPhonePairing = function openPhonePairing() {
    const modal = byId('phonePairingModal');
    if (!modal) return;
    modal.hidden = false;
    window.createPhonePairing();
  };

  window.closePhonePairing = function closePhonePairing() {
    const modal = byId('phonePairingModal');
    if (modal) modal.hidden = true;
    stopCountdown();
  };

  window.createPhonePairing = async function createPhonePairing() {
    const btn = byId('phonePairingNewBtn');
    const qr = byId('phonePairingQr');
    if (btn) btn.disabled = true;
    if (qr) qr.innerHTML = '<span class="phone-pair-qr-loading">QR 코드를 만드는 중…</span>';
    setNote('');
    try {
      const token = csrf();
      const headers = { 'Content-Type': 'application/json' };
      if (token) headers['X-CSRF-Token'] = token;
      const send = () => fetch('/api/phone/pairing/create', {
        method: 'POST', credentials: 'same-origin', cache: 'no-store',
        headers, body: '{}'
      });
      let resp = await send();
      let data = await resp.json().catch(() => ({}));
      // 관리자 세션이 만료된 사이라면 로그인 창을 띄우고 한 번 다시 시도합니다 (대시보드 공용 함수).
      if (resp.status === 403 && data.code === 'admin_required' && typeof window.adminLogin === 'function') {
        if (await window.adminLogin('관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요.')) {
          resp = await send();
          data = await resp.json().catch(() => ({}));
        }
      }
      if (!resp.ok) {
        throw new Error(data.error || `HTTP ${resp.status}`);
      }
      if (qr) qr.innerHTML = data.qr_svg || '';
      const lan = byId('phonePairingLan');
      const ext = byId('phonePairingExt');
      if (lan) lan.textContent = data.lan_url || '–';
      if (ext) ext.textContent = data.external_url || '–';
      // PC 앱(MyAgentUploader) 에서 '페어링 코드로 연결' 할 때 입력하는 1회용 코드입니다 (QR 과 같은 값).
      const codeEl = byId('phonePairingCode');
      if (codeEl) codeEl.textContent = data.code || '–';
      startCountdown(data.expires_at_epoch);
      setNote('QR 코드가 준비되었습니다. 아이폰 앱에서 찍거나 PC 앱에 코드를 입력해 주세요.');
    } catch (e) {
      if (qr) qr.innerHTML = '<span class="phone-pair-qr-loading">QR 코드를 만들지 못했습니다</span>';
      setNote(e && e.message ? e.message : 'QR 코드를 만들지 못했습니다');
    } finally {
      if (btn) btn.disabled = false;
    }
  };

  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') {
      const modal = byId('phonePairingModal');
      if (modal && !modal.hidden) window.closePhonePairing();
    }
  });
})();
