// ⬆️ 사진 탭 드래그&드롭 업로드 (관리자 전용)
// 사진·동영상 파일을 사진 탭 화면에 끌어다 놓거나 '⬆️ 업로드' 버튼으로 고르면
// 한 파일씩 POST /api/photos/upload (관리자 세션 + X-CSRF-Token) 로 올립니다.
// 서버가 sha256 중복·정리함(photo_trash) 차단을 판정하고 결과(saved·duplicate·deleted·error)를 돌려줍니다.
(function () {
  'use strict';

  const UPLOAD_URL = '/api/photos/upload';
  const ADMIN_REQUIRED = '관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요.';
  let busy = false;
  let dragDepth = 0;
  let panelHideTimer = null;

  function byId(id) { return document.getElementById(id); }

  function csrf() {
    return (typeof window.csrfToken === 'function' && window.csrfToken()) || '';
  }

  function fmtSize(bytes) {
    const n = Number(bytes) || 0;
    if (n >= 1024 * 1024 * 1024) return (n / (1024 * 1024 * 1024)).toFixed(2) + 'GB';
    if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + 'MB';
    if (n >= 1024) return Math.round(n / 1024) + 'KB';
    return n + 'B';
  }

  function photoTabActive() {
    const panel = byId('tab-photos');
    return !!panel && panel.classList.contains('active');
  }

  function showOverlay(on) {
    const overlay = byId('photoUploadOverlay');
    if (!overlay) return;
    overlay.hidden = !on;
    overlay.setAttribute('aria-hidden', on ? 'false' : 'true');
    document.body.classList.toggle('photo-upload-dragging', !!on);
  }

  function openPanel(title) {
    const panel = byId('photoUploadPanel');
    if (!panel) return;
    if (panelHideTimer) { clearTimeout(panelHideTimer); panelHideTimer = null; }
    panel.hidden = false;
    const t = byId('photoUploadTitle');
    if (t && title) t.textContent = title;
  }

  window.closePhotoUploadPanel = function closePhotoUploadPanel() {
    const panel = byId('photoUploadPanel');
    if (panel) panel.hidden = true;
    if (panelHideTimer) { clearTimeout(panelHideTimer); panelHideTimer = null; }
  };

  function setProgress(ratio) {
    const bar = byId('photoUploadProgressBar');
    if (bar) bar.style.width = Math.max(0, Math.min(100, Math.round(ratio * 100))) + '%';
  }

  function setStatus(text) {
    const el = byId('photoUploadStatus');
    if (el) el.textContent = text || '';
  }

  function setResult(text) {
    const el = byId('photoUploadResult');
    if (el) {
      el.textContent = text || '';
      el.hidden = !text;
    }
  }

  function setErrors(lines) {
    const ul = byId('photoUploadErrors');
    if (!ul) return;
    ul.innerHTML = '';
    (lines || []).slice(0, 8).forEach((line) => {
      const li = document.createElement('li');
      li.textContent = line;
      ul.appendChild(li);
    });
    if (lines && lines.length > 8) {
      const li = document.createElement('li');
      li.textContent = `… 외 ${lines.length - 8}건`;
      ul.appendChild(li);
    }
    ul.hidden = !(lines && lines.length);
  }

  // 서버 업로드 한 번 — XHR 로 보내 파일 하나의 진행률(upload.onprogress)을 받습니다.
  function xhrUpload(file, onProgress) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open('POST', UPLOAD_URL, true);
      xhr.withCredentials = true;
      const token = csrf();
      if (token) xhr.setRequestHeader('X-CSRF-Token', token);
      if (xhr.upload) {
        xhr.upload.onprogress = (ev) => {
          if (ev && ev.lengthComputable && typeof onProgress === 'function') onProgress(ev.loaded, ev.total);
        };
      }
      xhr.onload = () => {
        let data = {};
        try { data = JSON.parse(xhr.responseText || '{}'); } catch (e) { data = {}; }
        resolve({ status: xhr.status, data });
      };
      xhr.onerror = () => reject(new Error('서버에 연결하지 못했습니다'));
      xhr.ontimeout = () => reject(new Error('시간이 너무 오래 걸렸습니다'));
      const fd = new FormData();
      fd.append('files', file, file.name);
      xhr.send(fd);
    });
  }

  async function sendFile(file, onProgress) {
    let resp = await xhrUpload(file, onProgress);
    // 관리자 세션이 만료됐다면 로그인 창을 띄우고 한 번 다시 보냅니다 (대시보드 공용 함수).
    if (resp.status === 403 && resp.data && resp.data.code === 'admin_required'
        && typeof window.adminLogin === 'function') {
      if (await window.adminLogin(ADMIN_REQUIRED)) {
        resp = await xhrUpload(file, onProgress);
      }
    }
    return resp;
  }

  function overallErrorText(status, data) {
    if (data && data.error) return data.error;
    if (status === 401) return '로그인이 필요합니다. 관리자로 다시 로그인해 주세요.';
    if (status === 413) return '파일이 너무 큽니다 (서버가 받을 수 있는 크기를 넘었습니다).';
    if (status === 503) return '사진 저장 매체를 지금 쓸 수 없습니다. 잠시 후 다시 시도해 주세요.';
    return `업로드에 실패했습니다 (HTTP ${status})`;
  }

  async function startUpload(fileList) {
    const files = Array.from(fileList || []).filter((f) => f && f.size >= 0);
    if (!files.length) return;
    if (busy) {
      openPanel('⬆️ 사진 업로드');
      setStatus('이미 업로드 중입니다. 끝난 뒤 다시 시도해 주세요.');
      return;
    }
    busy = true;
    openPanel('⬆️ 사진 업로드 중');
    setErrors([]);
    setResult('');
    const summary = { saved: 0, duplicate: 0, deleted: 0, error: 0 };
    const errors = [];
    const totalBytes = files.reduce((sum, f) => sum + (f.size || 0), 0) || 1;
    let doneBytes = 0;
    let aborted = false;

    for (let i = 0; i < files.length; i += 1) {
      const file = files[i];
      if (aborted) { summary.error += 1; errors.push(`${file.name} — 업로드 중단`); continue; }
      setStatus(`${i + 1}/${files.length} · ${file.name} (${fmtSize(file.size)})`);
      setProgress(doneBytes / totalBytes);
      try {
        const resp = await sendFile(file, (loaded) => {
          setProgress((doneBytes + Math.min(loaded, file.size || loaded)) / totalBytes);
        });
        const data = resp.data || {};
        const result = Array.isArray(data.results) && data.results[0] ? data.results[0] : null;
        if (resp.status >= 400 || !data.ok || !result) {
          summary.error += 1;
          errors.push(`${file.name} — ${overallErrorText(resp.status, data)}`);
          if (resp.status === 401 || resp.status === 403 || resp.status === 503) aborted = true;
        } else if (result.status === 'saved') {
          summary.saved += 1;
        } else if (result.status === 'duplicate') {
          summary.duplicate += 1;
        } else if (result.status === 'deleted') {
          summary.deleted += 1;
        } else {
          summary.error += 1;
          errors.push(`${file.name} — ${result.error || '업로드하지 못했습니다'}`);
        }
      } catch (err) {
        summary.error += 1;
        errors.push(`${file.name} — ${(err && err.message) || '업로드하지 못했습니다'}`);
      }
      doneBytes += file.size || 0;
      setProgress(doneBytes / totalBytes);
    }

    setProgress(1);
    setStatus('');
    const title = byId('photoUploadTitle');
    if (title) title.textContent = '⬆️ 사진 업로드 완료';
    const parts = [];
    if (summary.saved) parts.push(`신규 저장 ${summary.saved}장`);
    if (summary.duplicate) parts.push(`중복 스킵 ${summary.duplicate}장`);
    if (summary.deleted) parts.push(`서버에서 삭제된 사진 제외 ${summary.deleted}장`);
    if (summary.error) parts.push(`실패 ${summary.error}장`);
    setResult(parts.length ? parts.join(' · ') : '올린 파일이 없습니다');
    setErrors(errors);
    busy = false;

    // 새 사진이 목록에 바로 보이도록 자동 새로고침합니다.
    if (summary.saved > 0 && typeof window.reloadPhotos === 'function') {
      try { window.reloadPhotos(); } catch (e) { /* 목록 새로고침 실패는 결과 표시를 막지 않습니다 */ }
    }
  }

  // ---- 버튼: '⬆️ 업로드' → 파일 선택 창 ----
  window.openPhotoUploadPicker = function openPhotoUploadPicker() {
    const input = byId('photoUploadInput');
    if (input) {
      input.value = '';
      input.click();
    }
  };

  function wireInput() {
    const input = byId('photoUploadInput');
    if (!input) return;
    input.addEventListener('change', () => {
      if (input.files && input.files.length) startUpload(input.files);
      input.value = '';
    });
  }

  // ---- 사진 탭에 파일 끌어다 놓기 ----
  function hasFiles(ev) {
    const dt = ev && ev.dataTransfer;
    if (!dt) return false;
    const types = dt.types;
    if (types) {
      for (let i = 0; i < types.length; i += 1) {
        if (types[i] === 'Files') return true;
      }
      return false;
    }
    return true;
  }

  function wireDrop() {
    const isOurDrag = (ev) => hasFiles(ev) && photoTabActive() && !!byId('photoUploadOverlay');

    document.addEventListener('dragenter', (ev) => {
      if (!isOurDrag(ev)) return;
      ev.preventDefault();
      dragDepth += 1;
      showOverlay(true);
    });

    document.addEventListener('dragover', (ev) => {
      if (!isOurDrag(ev)) return;
      ev.preventDefault();
      if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'copy';
    });

    document.addEventListener('dragleave', (ev) => {
      if (!hasFiles(ev)) return;
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) showOverlay(false);
    });

    document.addEventListener('drop', (ev) => {
      if (!isOurDrag(ev)) return;
      ev.preventDefault();
      dragDepth = 0;
      showOverlay(false);
      const files = ev.dataTransfer ? ev.dataTransfer.files : null;
      if (files && files.length) startUpload(files);
    });

    window.addEventListener('blur', () => { dragDepth = 0; showOverlay(false); });
  }

  function init() {
    if (!byId('photoUploadInput')) return;   // 관리자 화면이 아니면 업로드 UI 가 없습니다
    wireInput();
    wireDrop();
    document.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape') {
        const panel = byId('photoUploadPanel');
        if (panel && !panel.hidden && !busy) window.closePhotoUploadPanel();
      }
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
