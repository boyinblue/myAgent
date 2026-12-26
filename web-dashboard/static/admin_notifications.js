// 🔔 관리자 전용 알림 토스트 (관리자 화면에만 로드됩니다)
// GET /api/admin/notifications 를 60초마다(화면이 보일 때만) 읽어, 닫지 않은 새 알림만
// 오른쪽 아래 토스트로 띄웁니다. 닫은 알림 id 는 localStorage 에 기억해 다시 띄우지 않습니다.
// 알림을 누르면 해당 설정 카드·탭으로 바로 이동합니다.
(function () {
  'use strict';

  const DISMISS_KEY = 'adminNotifyDismissed';
  const POLL_MS = 60 * 1000;
  const AUTO_HIDE_MS = 9000;
  const MAX_DISMISSED = 200;

  const stack = document.getElementById('adminToastStack');
  if (!stack) return;

  function loadDismissed() {
    try {
      const raw = localStorage.getItem(DISMISS_KEY);
      const list = raw ? JSON.parse(raw) : [];
      return new Set(Array.isArray(list) ? list.map(String) : []);
    } catch (e) {
      return new Set();
    }
  }

  function saveDismissed(set) {
    try {
      localStorage.setItem(DISMISS_KEY, JSON.stringify(Array.from(set).slice(-MAX_DISMISSED)));
    } catch (e) { /* 저장 못 해도 이번 화면에서는 동작 */ }
  }

  const dismissed = loadDismissed();
  const live = new Map();   // id -> { el, timer }

  function updateClearAll() {
    const btn = stack.querySelector('.admin-toast-clear');
    if (btn) btn.hidden = live.size === 0;
  }

  function removeToast(id) {
    const entry = live.get(id);
    if (!entry) return;
    if (entry.timer) clearTimeout(entry.timer);
    entry.el.remove();
    live.delete(id);
    updateClearAll();
  }

  function dismiss(id) {
    dismissed.add(String(id));
    saveDismissed(dismissed);
    removeToast(id);
  }

  function clearAll() {
    live.forEach((entry, id) => {
      dismissed.add(String(id));
      if (entry.timer) clearTimeout(entry.timer);
      entry.el.remove();
    });
    live.clear();
    saveDismissed(dismissed);
    updateClearAll();
  }

  function goTo(target) {
    if (!target) return;
    // 카드 안의 특정 보기까지 여는 알림 (대시보드에 있는 정해진 함수만)
    if (target.open === 'openSamePictureView' && typeof window.openSamePictureView === 'function') {
      window.openSamePictureView();
      return;
    }
    if (target.open === 'openHeicPairsCheckView' && typeof window.openHeicPairsCheckView === 'function') {
      window.openHeicPairsCheckView();
      return;
    }
    if (target.open === 'openSimilarListView' && typeof window.openSimilarListView === 'function') {
      window.openSimilarListView();
      return;
    }
    if (target.tab && typeof window.switchTab === 'function') window.switchTab(target.tab);
    if (target.card && typeof window.openSettingsDetail === 'function') {
      // 설정 탭이 열린 다음 카드를 엽니다
      setTimeout(() => window.openSettingsDetail(target.card), 150);
    }
  }

  function showToast(n) {
    if (!n || !n.id) return;
    const id = String(n.id);
    if (dismissed.has(id) || live.has(id)) return;

    const item = document.createElement('div');
    item.className = 'admin-toast ' + (n.level || 'info');
    item.dataset.id = id;
    item.setAttribute('role', 'status');

    const icon = document.createElement('span');
    icon.className = 'admin-toast-icon';
    icon.textContent = n.icon || '🔔';

    const body = document.createElement('div');
    body.className = 'admin-toast-body';
    const title = document.createElement('div');
    title.className = 'admin-toast-title';
    title.textContent = n.title || '';
    body.appendChild(title);
    if (n.detail) {
      const detail = document.createElement('div');
      detail.className = 'admin-toast-detail';
      detail.textContent = n.detail;
      body.appendChild(detail);
    }

    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'admin-toast-close';
    close.setAttribute('aria-label', '알림 닫기');
    close.textContent = '×';
    close.addEventListener('click', (ev) => {
      ev.stopPropagation();
      dismiss(id);
    });

    item.append(icon, body, close);
    item.addEventListener('click', () => {
      dismiss(id);
      goTo(n.target);
    });
    stack.appendChild(item);

    const entry = { el: item, timer: null };
    if (!n.sticky) entry.timer = setTimeout(() => dismiss(id), AUTO_HIDE_MS);
    live.set(id, entry);
    updateClearAll();
  }

  function ensureClearAll() {
    if (stack.querySelector('.admin-toast-clear')) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'admin-toast-clear';
    btn.textContent = '모두 닫기';
    btn.hidden = true;
    btn.addEventListener('click', clearAll);
    stack.appendChild(btn);
  }

  async function poll() {
    if (document.hidden) return;
    try {
      const resp = await fetch('/api/admin/notifications', { headers: { 'Accept': 'application/json' } });
      if (!resp.ok) return;
      const data = await resp.json();
      const items = (data && data.notifications) || [];
      // 최근 알림이 위로 오도록 역순으로 붙입니다 (새 알림 id 만)
      items.slice().reverse().forEach(showToast);
    } catch (e) { /* 다음 주기에 다시 시도 */ }
  }

  ensureClearAll();
  poll();
  setInterval(poll, POLL_MS);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) poll();
  });
})();
