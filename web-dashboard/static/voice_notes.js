// 🎙️ 음성 메모 카드 (관리자 화면에만 로드됩니다)
// 아이폰 MyAgentPhotos 앱 녹음 탭에서 올라온 음성 파일(.runtime/voice_notes/)을 듣고,
// 전사 글을 보고 복사하고, 관리자가 지웁니다. dashboard.html 의 공용 함수(adminSend, escapeHtml)를 씁니다.
(function () {
  'use strict';
  if (!SERVER_IS_ADMIN) return;   // 비관리자 화면에는 이 스크립트가 내려가지 않지만 한 번 더 막습니다

  const $ = (id) => document.getElementById(id);
  const EMPTY_TEXT = '아직 올라온 음성 메모가 없습니다. 아이폰 MyAgentPhotos 앱의 녹음 탭에서 녹음하면 여기에 나타납니다.';
  const POLL_MS = 3000;
  const MAX_POLL_ROUNDS = 40;     // 전사 대기 중 자동 새로 고침 횟수 상한 (약 2분)
  const LONG_TRANSCRIPT = 180;

  const state = { items: [], total: 0, token: 0, pollTimer: null, pollRounds: 0, loaded: false };
  const expanded = new Set();     // '펼쳐 보기'로 펼쳐 둔 항목 id

  const pad = (n) => String(n).padStart(2, '0');

  function formatDateTime(value) {
    const d = new Date(value);
    if (!value || Number.isNaN(d.getTime())) return value || '-';
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function formatDuration(sec) {
    const total = Number(sec);
    if (!Number.isFinite(total) || total < 0) return '';
    const s = Math.round(total);
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const rest = s % 60;
    return h ? `${h}:${pad(m)}:${pad(rest)}` : `${m}:${pad(rest)}`;
  }

  function formatSize(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n) || n < 0) return '';
    if (n < 1024) return `${n}B`;
    if (n < 1024 * 1024) return `${Math.round(n / 1024)}KB`;
    return `${(n / 1024 / 1024).toFixed(1)}MB`;
  }

  function statusInfo(status) {
    if (status === 'done') return { cls: 'is-done', label: '전사 완료' };
    if (status === 'failed') return { cls: 'is-failed', label: '전사 실패' };
    return { cls: 'is-pending', label: '전사 대기' };
  }

  function metaText(item) {
    const parts = [];
    if (item.recorded_at) parts.push(`🕒 ${formatDateTime(item.recorded_at)}`);
    const dur = formatDuration(item.duration_sec);
    if (dur) parts.push(`⏱ ${dur}`);
    const size = formatSize(item.size_bytes);
    if (size) parts.push(size);
    if (item.original_name) parts.push(item.original_name);
    return parts.join(' · ');
  }

  function audioUrl(id) {
    return `/api/voice/${encodeURIComponent(id)}/audio`;
  }

  function findCard(id) {
    const list = $('voiceNoteList');
    if (!list) return null;
    return [...list.querySelectorAll('.voice-item')].find((card) => card.dataset.id === id) || null;
  }

  function stopAudio(card) {
    const audio = card && card.querySelector('audio');
    if (!audio) return;
    try {
      audio.pause();
      audio.removeAttribute('src');
      audio.load();
    } catch (e) { /* 무시 */ }
  }

  // ---- 한 항목 그리기 ----

  function renderTranscript(box, item) {
    box.textContent = '';
    const text = (item.transcript || '').trim();
    if (item.stt_status === 'failed') {
      const err = document.createElement('p');
      err.className = 'voice-transcript-error';
      err.textContent = `⚠️ 전사하지 못했습니다${item.stt_error ? ': ' + item.stt_error : ''}. ‘🔄 재전사’로 다시 시도해 보세요.`;
      box.appendChild(err);
    } else if (item.stt_status === 'pending') {
      const wait = document.createElement('p');
      wait.className = 'voice-transcript-empty';
      wait.textContent = '⏳ 음성을 글로 옮기는 중입니다... 끝나면 저절로 나타납니다.';
      box.appendChild(wait);
    }
    if (text) {
      const p = document.createElement('p');
      p.className = 'voice-transcript-text';
      if (text.length > LONG_TRANSCRIPT && !expanded.has(item.id)) p.classList.add('is-clamped');
      p.textContent = text;
      box.appendChild(p);
      if (text.length > LONG_TRANSCRIPT) {
        const toggle = document.createElement('button');
        toggle.type = 'button';
        toggle.className = 'voice-toggle';
        toggle.dataset.act = 'toggle';
        toggle.textContent = expanded.has(item.id) ? '접기' : '펼쳐 보기';
        box.appendChild(toggle);
      }
    } else if (item.stt_status !== 'pending' && item.stt_status !== 'failed') {
      const none = document.createElement('p');
      none.className = 'voice-transcript-empty';
      none.textContent = '전사된 글이 없습니다. ‘🔄 재전사’를 눌러 다시 옮겨 볼 수 있습니다.';
      box.appendChild(none);
    }
  }

  function renderActions(box, item) {
    box.textContent = '';
    const hasText = Boolean((item.transcript || '').trim());
    const pending = item.stt_status === 'pending';
    const add = (act, label, cls, disabled) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = cls;
      btn.dataset.act = act;
      btn.textContent = label;
      btn.disabled = Boolean(disabled);
      box.appendChild(btn);
    };
    if (hasText) add('copy', '📋 복사', 'voice-btn');
    add('transcribe', pending ? '⏳ 전사 중' : '🔄 재전사', 'voice-btn', pending);
    add('delete', '🗑️ 삭제', 'voice-btn voice-btn-danger');
  }

  function updateCard(card, item) {
    const sig = JSON.stringify([item.title, item.original_name, item.duration_sec, item.size_bytes,
      item.recorded_at, item.stt_status, item.transcript, item.stt_error]);
    if (card.dataset.sig === sig) return;
    card.dataset.sig = sig;

    const h4 = card.querySelector('.voice-item-title h4');
    if (h4) h4.textContent = item.title || item.original_name || '음성 메모';
    const meta = card.querySelector('.voice-item-meta');
    if (meta) meta.textContent = metaText(item);

    const badge = card.querySelector('.voice-badge');
    if (badge) {
      const info = statusInfo(item.stt_status);
      badge.className = `voice-badge ${info.cls}`;
      badge.textContent = info.label;
    }
    const transcriptBox = card.querySelector('.voice-transcript');
    if (transcriptBox) renderTranscript(transcriptBox, item);
    const actions = card.querySelector('.voice-item-actions');
    if (actions) renderActions(actions, item);
  }

  function buildCard(item) {
    const card = document.createElement('article');
    card.className = 'voice-item';
    card.dataset.id = item.id;

    const head = document.createElement('div');
    head.className = 'voice-item-head';

    const titleBox = document.createElement('div');
    titleBox.className = 'voice-item-title';
    const h4 = document.createElement('h4');
    const meta = document.createElement('div');
    meta.className = 'voice-item-meta';
    titleBox.append(h4, meta);

    const badge = document.createElement('span');
    badge.className = 'voice-badge';
    head.append(titleBox, badge);

    const audio = document.createElement('audio');
    audio.className = 'voice-audio';
    audio.controls = true;
    audio.preload = 'metadata';
    audio.src = audioUrl(item.id);

    const transcriptBox = document.createElement('div');
    transcriptBox.className = 'voice-transcript';

    const actions = document.createElement('div');
    actions.className = 'voice-item-actions';

    card.append(head, audio, transcriptBox, actions);
    updateCard(card, item);
    return card;
  }

  function emptyElement(text) {
    const p = document.createElement('p');
    p.className = 'voice-empty';
    p.dataset.empty = '1';
    p.textContent = text;
    return p;
  }

  // 목록을 제자리에서 맞춥니다 — 이미 있는 항목은 카드(와 재생기)를 그대로 두고 바뀐 부분만 고칩니다
  function syncList(items) {
    const list = $('voiceNoteList');
    if (!list) return;
    list.querySelectorAll('[data-empty]').forEach((el) => el.remove());
    const ids = new Set(items.map((item) => item.id));
    [...list.querySelectorAll('.voice-item')].forEach((card) => {
      if (!ids.has(card.dataset.id)) {
        stopAudio(card);
        card.remove();
      }
    });
    if (!items.length) {
      list.appendChild(emptyElement(EMPTY_TEXT));
      return;
    }
    items.forEach((item, index) => {
      let card = findCard(item.id);
      if (card) updateCard(card, item);
      else card = buildCard(item);
      const atIndex = list.children[index];
      if (atIndex !== card) list.insertBefore(card, atIndex || null);
    });
  }

  function renderCount() {
    const el = $('voiceCount');
    if (!el) return;
    const pending = state.items.filter((item) => item.stt_status === 'pending').length;
    el.textContent = `${state.total || state.items.length}개` + (pending ? ` · 전사 대기 ${pending}개` : '');
  }

  function setNote(text, isError = false) {
    const el = $('voiceNoteStatus');
    if (!el) return;
    el.textContent = text || '';
    el.classList.toggle('is-error', Boolean(isError));
  }

  // ---- 전사 대기 중 자동 새로 고침 ----

  function hasPending() {
    return state.items.some((item) => item.stt_status === 'pending');
  }

  function panelVisible() {
    const tab = $('tab-settings');
    const detail = $('settingsDetail');
    const card = $('settingsCardVoiceNotes');
    return Boolean(tab && tab.classList.contains('active') && detail && !detail.hidden
      && card && card.classList.contains('is-settings-active'));
  }

  function schedulePoll() {
    clearTimeout(state.pollTimer);
    if (!hasPending()) { state.pollRounds = 0; return; }
    if (!panelVisible() || state.pollRounds >= MAX_POLL_ROUNDS) return;   // 다시 열면 load() 가 이어서 읽습니다
    state.pollRounds += 1;
    state.pollTimer = setTimeout(() => { if (panelVisible()) load({ silent: true }); }, POLL_MS);
  }

  // ---- 서버 요청 ----

  async function load(options = {}) {
    clearTimeout(state.pollTimer);
    const token = ++state.token;
    if (!options.silent && !state.loaded) {
      const list = $('voiceNoteList');
      if (list && !list.querySelector('.voice-item')) {
        list.textContent = '';
        list.appendChild(emptyElement('음성 메모를 불러오는 중...'));
      }
    }
    try {
      const { resp, data } = await adminSend('/api/voice/list?limit=200');
      if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
      if (token !== state.token) return;
      state.items = Array.isArray(data.items) ? data.items : [];
      state.total = Number(data.total) || state.items.length;
      state.loaded = true;
      syncList(state.items);
      renderCount();
      if (!options.silent) setNote('');
      schedulePoll();
    } catch (e) {
      if (token !== state.token) return;
      setNote(`음성 메모를 불러오지 못했습니다: ${e.message}`, true);
      const list = $('voiceNoteList');
      if (list && !list.querySelector('.voice-item')) {
        list.textContent = '';
        list.appendChild(emptyElement('음성 메모를 불러오지 못했습니다.'));
      }
    }
  }

  async function copyText(text) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch (e) { /* 아래 대체 방법으로 */ }
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.top = '-1000px';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      ta.remove();
      return ok;
    } catch (e) {
      return false;
    }
  }

  async function copyItem(id) {
    const item = state.items.find((it) => it.id === id);
    if (!item || !(item.transcript || '').trim()) return;
    const ok = await copyText(item.transcript.trim());
    setNote(ok ? '📋 전사 글을 복사했습니다.' : '복사하지 못했습니다. 전사 글을 길게 눌러 선택해 복사해 주세요.', !ok);
  }

  function toggleExpand(card) {
    const id = card.dataset.id;
    if (expanded.has(id)) expanded.delete(id); else expanded.add(id);
    const item = state.items.find((it) => it.id === id);
    if (item) renderTranscript(card.querySelector('.voice-transcript'), item);
  }

  async function transcribe(id) {
    const item = state.items.find((it) => it.id === id);
    if (!item) return;
    try {
      const { resp, data } = await adminSend(`/api/voice/${encodeURIComponent(id)}/transcribe`, { method: 'POST' });
      if (resp.status === 409) {
        setNote('이미 전사 중입니다. 끝나면 저절로 나타납니다.');
        schedulePoll();
        return;
      }
      if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
      if (data.entry) {
        item.stt_status = data.entry.stt_status || 'pending';
        item.stt_error = data.entry.stt_error || null;
        const card = findCard(id);
        if (card) updateCard(card, item);
      }
      state.pollRounds = 0;
      setNote('⏳ 전사를 다시 시작했습니다. 끝나면 저절로 나타납니다.');
      schedulePoll();
    } catch (e) {
      setNote(`전사를 시작하지 못했습니다: ${e.message}`, true);
    }
  }

  async function remove(id) {
    const item = state.items.find((it) => it.id === id);
    if (!item) return;
    const title = item.title || item.original_name || '음성 메모';
    if (!confirm(`이 음성 메모를 삭제할까요?\n\n${title}\n\n녹음 파일과 전사 글이 함께 지워지며 되돌릴 수 없습니다.`)) return;
    const card = findCard(id);
    const btn = card && card.querySelector('[data-act="delete"]');
    if (btn) btn.disabled = true;
    try {
      const { resp, data } = await adminSend(`/api/voice/${encodeURIComponent(id)}`, { method: 'DELETE' });
      if (!resp.ok && resp.status !== 404) throw new Error(data.error || `HTTP ${resp.status}`);
      stopAudio(card);
      if (card) card.remove();
      state.items = state.items.filter((it) => it.id !== id);
      state.total = Math.max(0, (state.total || state.items.length + 1) - 1);
      renderCount();
      if (!state.items.length) syncList([]);
      setNote('🗑️ 음성 메모를 삭제했습니다.');
    } catch (e) {
      if (btn) btn.disabled = false;
      setNote(`음성 메모를 삭제하지 못했습니다: ${e.message}`, true);
    }
  }

  // ---- 이벤트 ----

  const list = $('voiceNoteList');
  if (list) {
    list.addEventListener('click', (event) => {
      const button = event.target.closest('[data-act]');
      const card = event.target.closest('.voice-item');
      if (!button || !card) return;
      const id = card.dataset.id;
      const act = button.dataset.act;
      if (act === 'toggle') toggleExpand(card);
      else if (act === 'copy') copyItem(id);
      else if (act === 'transcribe') transcribe(id);
      else if (act === 'delete') remove(id);
    });
  }
  const refreshBtn = $('voiceRefreshBtn');
  if (refreshBtn) refreshBtn.addEventListener('click', () => load());
  const detail = $('settingsDetail');
  if (detail) {
    // 다른 카드로 옮기거나 설정 홈으로 돌아가면 자동 새로 고침을 멈춥니다
    detail.addEventListener('click', () => {
      if (!panelVisible()) clearTimeout(state.pollTimer);
    });
  }

  // 관리자에서 내려오면 음성 메모 목록·재생기를 치웁니다
  function clear() {
    clearTimeout(state.pollTimer);
    state.token++;
    state.items = [];
    state.total = 0;
    state.loaded = false;
    state.pollRounds = 0;
    expanded.clear();
    const box = $('voiceNoteList');
    if (box) {
      box.querySelectorAll('.voice-item, audio').forEach((el) => { if (el.tagName === 'AUDIO') { try { el.pause(); } catch (e) {} } });
      box.querySelectorAll('.voice-item').forEach(stopAudio);
      box.textContent = '';
    }
    const count = $('voiceCount');
    if (count) count.textContent = '';
    setNote('');
  }

  window.voiceNotesPanel = { load: () => load(), reload: () => load(), clear };
})();
