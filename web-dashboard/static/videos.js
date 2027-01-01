/* =========================================================
   🎬 동영상 탭 (dashboard.html #tab-videos)
   - 📺 일반 플레이어(추천안 A): 메인 <video> + 오른쪽 "다음 동영상" 큐,
     자동 재생 · 셔플 · 반복 · ±10초 · 이어보기(localStorage videoResume)
   - 📱 쇼츠(확장안 C): 세로 9:16 카드 스와이프(터치·휠·키보드·우측 버튼)
     현재 1개만 src 를 장착하고 이전/다음 1개는 포스터만 미리 준비합니다.
   기존 API(/api/photos?type=video · /api/photos/<id> · /video · /video/compat ·
   /subtitle.vtt · /image)만 재사용하고 민감/숨김·allowed_tags 권한은 서버 규칙을 그대로 따릅니다.
   ========================================================= */
(function () {
  'use strict';

  var LS_AUTO = 'videoAutoPlay';
  var LS_REPEAT = 'videoRepeat';
  var LS_RESUME = 'videoResume';
  var LS_MUTED = 'videoShortsMuted';
  var PER_PAGE = 24;
  var PLAYABLE_FORMATS = ['mp4', 'mov', 'm4v', 'webm'];
  var CODEC_TYPES = { hevc: 'video/mp4; codecs="hvc1.1.6.L93.B0"', h264: 'video/mp4; codecs="avc1.42E01E"' };

  function byId(id) { return document.getElementById(id); }
  function lsGet(k, fallback) { try { var v = localStorage.getItem(k); return v == null ? fallback : v; } catch (e) { return fallback; } }
  function lsSet(k, v) { try { localStorage.setItem(k, v); } catch (e) {} }

  function loadResumeMap() {
    try {
      var o = JSON.parse(lsGet(LS_RESUME, '{}') || '{}');
      return o && typeof o === 'object' ? o : {};
    } catch (e) { return {}; }
  }

  function escapeHtml(text) {
    return String(text == null ? '' : text)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function fmtDuration(sec) {
    if (sec == null || !isFinite(sec) || sec <= 0) return '';
    var s = Math.round(sec), h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = String(s % 60).padStart(2, '0');
    return h ? (h + ':' + String(m).padStart(2, '0') + ':' + r) : (m + ':' + r);
  }

  function fmtClock(sec) {
    var s = Math.max(0, Math.floor(sec || 0));
    var m = Math.floor(s / 60), r = String(s % 60).padStart(2, '0');
    if (m >= 60) return Math.floor(m / 60) + ':' + String(m % 60).padStart(2, '0') + ':' + r;
    return String(m).padStart(2, '0') + ':' + r;
  }

  function fmtDate(taken) {
    if (!taken) return '날짜 없음';
    var t = String(taken).replace('T', ' ');
    return t.length >= 16 ? t.slice(0, 16) : t;
  }

  function fmtSize(bytes) {
    var n = Number(bytes) || 0;
    if (n <= 0) return '';
    if (n >= 1073741824) return (n / 1073741824).toFixed(2) + 'GB';
    return Math.max(1, Math.round(n / 1e6)) + 'MB';
  }

  function isPortrait(it) { return (Number(it.height) || 0) > (Number(it.width) || 0); }
  function isPlayable(it) { return !!it && it.has_live_file !== false && !it.disconnected; }

  var V = {
    mode: 'player',
    initialized: false,
    loading: false,
    loadToken: 0,
    items: [],
    byId: new Map(),
    total: null,
    hasMore: false,
    page: 0,
    filters: { q: '', year: '', tag: '', sort: 'taken_desc', orientation: '' },
    seed: Math.floor(Math.random() * 2147483647),
    admin: false,
    sensitive: false,
    hidden: false,
    currentId: null,
    autoPlay: lsGet(LS_AUTO, '1') !== '0',
    repeat: (function () { var r = lsGet(LS_REPEAT, 'off'); return (r === 'all' || r === 'one') ? r : 'off'; })(),
    muted: lsGet(LS_MUTED, '0') === '1',
    shortsSub: true,
    detailCache: new Map(),
    compatToken: 0,
    resume: loadResumeMap(),
    resumeTarget: null,
    lastResumeSaveAt: 0,
    overlayFn: null,
    mainNeedsMount: true,
    shortsNeedsMount: true,
    shortsIndex: 0,
    wheelAt: 0,
    touchY: null,
    touchX: null
  };

  // ------------------------------------------------------------ URL helpers
  function sensQuery() { return (V.admin && V.sensitive) ? '&show_sensitive=1' : ''; }
  function videoUrl(it) { return '/api/photos/' + it.id + '/video?x=1' + sensQuery(); }
  // H.264 변환본 URL. &s=<sha 앞 16자> 를 붙여 자르기로 내용(해시)이 바뀌면 URL 이 달라지게 합니다
  // (브라우저가 옛 변환본을 캐시에서 재생하지 않도록 — /video 와 같은 패턴)
  function compatUrl(it) {
    var sha = it.sha256 ? '&s=' + encodeURIComponent(String(it.sha256).slice(0, 16)) : '';
    return '/api/photos/' + it.id + '/video/compat?x=1' + sensQuery() + sha;
  }
  function posterUrl(it) { return '/api/photos/' + it.id + '/image?size=l' + sensQuery(); }
  function thumbUrl(it) { return '/api/photos/' + it.id + '/image?size=s' + sensQuery(); }
  function subUrl(it) { return '/api/photos/' + it.id + '/subtitle.vtt?x=1' + sensQuery(); }
  function downloadUrl(it) { return '/api/photos/' + it.id + '/video?download=1' + sensQuery(); }

  function canDirectPlay(videoEl, it) {
    var playable = PLAYABLE_FORMATS.indexOf(String(it.format || '').toLowerCase()) >= 0;
    if (!playable) return false;
    var codecType = CODEC_TYPES[it.video_codec];
    return !(codecType && !videoEl.canPlayType(codecType));
  }

  function addSubtitleTrack(videoEl, it, enabled) {
    var old = videoEl.querySelectorAll('track');
    for (var i = 0; i < old.length; i++) old[i].remove();
    if (!it.has_subtitle) return;
    var track = document.createElement('track');
    track.kind = 'subtitles';
    track.label = '음성 인식';
    track.srclang = 'ko';
    track.src = subUrl(it);
    track.default = true;
    videoEl.appendChild(track);
    try { if (track.track) track.track.mode = enabled ? 'showing' : 'hidden'; } catch (e) {}
  }

  // ------------------------------------------------------------ 관리자 상태
  function dashAdmin() {
    try { if (typeof photoState !== 'undefined' && photoState) return !!photoState.admin; } catch (e) {}
    return !!window.dashboardAdminAuthenticated;
  }
  function dashAdminCheckedAt() {
    try { if (typeof photoState !== 'undefined' && photoState) return photoState.adminCheckedAt || 0; } catch (e) {}
    return 0;
  }

  async function syncAdmin() {
    var before = V.admin;
    try {
      if (typeof refreshPhotoAdmin === 'function') {
        if (!window._adminStatusLoaded || Date.now() - dashAdminCheckedAt() > 30000) {
          await refreshPhotoAdmin({ skipViews: true });
        }
      }
    } catch (e) {}
    V.admin = dashAdmin();
    if (!V.admin) { V.sensitive = false; V.hidden = false; }
    updateAdminUi();
    return before !== V.admin;
  }

  function updateAdminUi() {
    var sb = byId('videoSensitiveBtn'), hb = byId('videoHiddenBtn');
    if (sb) {
      sb.hidden = !V.admin;
      sb.setAttribute('aria-pressed', V.sensitive ? 'true' : 'false');
      sb.classList.toggle('active', !!(V.admin && V.sensitive));
    }
    if (hb) {
      hb.hidden = !V.admin;
      hb.setAttribute('aria-pressed', V.hidden ? 'true' : 'false');
      hb.classList.toggle('active', !!(V.admin && V.hidden));
    }
  }

  // ------------------------------------------------------------ 목록 불러오기
  function buildParams(page) {
    var p = new URLSearchParams();
    var f = V.filters;
    p.set('type', 'video');
    p.set('per_page', String(PER_PAGE));
    p.set('page', String(page));
    if (f.q) p.set('q', f.q);
    if (f.year) p.set('year', f.year);
    if (f.tag) p.set('tag', f.tag);
    p.set('sort', f.sort || 'taken_desc');
    if (f.orientation) p.set('orientation', f.orientation);
    if (V.admin && V.sensitive) p.set('show_sensitive', '1');
    if (V.admin && V.hidden) p.set('show_hidden', '1');
    if (f.sort === 'random') p.set('seed', String(V.seed));
    return p;
  }

  function readControlsIntoFilters() {
    var f = V.filters;
    var q = byId('videoQ'); f.q = q ? q.value.trim() : '';
    var y = byId('videoYear'); f.year = y ? y.value : '';
    var t = byId('videoTag'); f.tag = t ? t.value : '';
    var s = byId('videoSort'); f.sort = s ? (s.value || 'taken_desc') : 'taken_desc';
    var o = byId('videoOrientation'); f.orientation = o ? o.value : '';
  }

  async function loadFacets() {
    try {
      var resp = await fetch('/api/photos/facets?type=video', { cache: 'no-store', credentials: 'same-origin' });
      if (!resp.ok) return;
      var d = await resp.json();
      fillSelect(byId('videoYear'), d.years || [], '모든 연도', function (v) { return v === 'none' ? '날짜 없음' : (v + '년'); });
      fillSelect(byId('videoTag'), d.tags || [], '모든 태그', function (v) { return v; });
      if (d.videos != null) {
        var sum = byId('videoSummary');
        if (sum) sum.textContent = '동영상 ' + Number(d.videos).toLocaleString() + '개 — 이어서 보고, 세로 영상은 쇼츠처럼 넘겨 봅니다.';
      }
    } catch (e) { /* facets 는 있어도 그만 있어도 됩니다 */ }
  }

  function fillSelect(sel, opts, firstLabel, labelFn) {
    if (!sel) return;
    var keep = sel.value;
    var html = '<option value="">' + escapeHtml(firstLabel) + '</option>';
    for (var i = 0; i < opts.length; i++) {
      var v = String(opts[i].value);
      var text = labelFn(v) + (opts[i].count != null ? ' (' + opts[i].count + ')' : '');
      html += '<option value="' + escapeHtml(v) + '">' + escapeHtml(text) + '</option>';
    }
    sel.innerHTML = html;
    if (keep && sel.querySelector('option[value="' + (window.CSS && CSS.escape ? CSS.escape(keep) : keep) + '"]')) sel.value = keep;
  }

  async function loadList(opts) {
    opts = opts || {};
    var append = !!opts.append;
    var token = ++V.loadToken;
    var page = append ? V.page + 1 : 1;
    var oldLen = V.items.length;
    V.loading = true;
    var data;
    try {
      var resp = await fetch('/api/photos?' + buildParams(page).toString(), { cache: 'no-store', credentials: 'same-origin' });
      data = await resp.json().catch(function () { return {}; });
      if (!resp.ok) throw new Error(data.error || ('HTTP ' + resp.status));
    } catch (e) {
      if (token !== V.loadToken) return;
      V.loading = false;
      if (!append) {
        V.items = []; V.byId.clear(); V.hasMore = false; V.total = 0; V.page = 0;
        renderQueue(); updateQueueCount();
        if (V.mode === 'shorts') { renderShortsTrack(); updateShortsControls(); }
        else clearMain(e && e.message ? ('동영상을 불러오지 못했습니다: ' + e.message) : '동영상을 불러오지 못했습니다.');
      }
      return;
    }
    if (token !== V.loadToken) return;
    var list = (data.items || []).filter(function (it) { return it && it.media_type === 'video'; });
    if (!append) { V.items = []; V.byId.clear(); }
    for (var i = 0; i < list.length; i++) {
      if (!V.byId.has(list[i].id)) V.items.push(list[i]);
      V.byId.set(list[i].id, list[i]);
    }
    V.page = page;
    V.total = data.total;
    V.hasMore = !!data.has_more;
    V.loading = false;

    if (append) {
      if (V.mode === 'shorts') appendShortsTrack(oldLen);
      renderQueue();
      updateQueueCount();
      return;
    }
    renderQueue();
    updateQueueCount();
    if (V.mode === 'shorts') {
      renderShortsTrack();
      var idx = V.items.findIndex(function (x) { return x.id === V.currentId; });
      V.shortsIndex = idx >= 0 ? idx : 0;
      if (V.items.length) shortsGo(V.shortsIndex, { autoplay: !!opts.autoplay });
      else updateShortsControls();
    } else {
      settlePlayer(!!opts.autoplay);
    }
  }

  function reload(opts) {
    opts = opts || {};
    return loadList({ append: false, autoplay: !!opts.autoplay });
  }

  async function loadMore() {
    if (V.loading || !V.hasMore) return 0;
    var before = V.items.length;
    await loadList({ append: true });
    return V.items.length - before;
  }

  function applyFilters() {
    readControlsIntoFilters();
    if (V.filters.sort === 'random') V.seed = Math.floor(Math.random() * 2147483647);
    return reload({ autoplay: false });
  }

  function shuffle() {
    V.seed = Math.floor(Math.random() * 2147483647);
    var sel = byId('videoSort');
    if (sel) sel.value = 'random';
    V.filters.sort = 'random';
    readControlsIntoFilters();
    return reload({ autoplay: false });
  }

  // ------------------------------------------------------------ 📺 일반 플레이어
  function mainVideo() { return byId('videoMain'); }

  function showMainOverlay(label, fn) {
    var el = byId('videoOverlay'), btn = byId('videoOverlayBtn');
    if (!el || !btn) return;
    V.overlayFn = fn || null;
    if (label) btn.textContent = label;
    el.hidden = false;
  }
  function hideMainOverlay() {
    var el = byId('videoOverlay');
    if (el) el.hidden = true;
    V.overlayFn = null;
  }
  function overlayAction() {
    var fn = V.overlayFn;
    V.overlayFn = null;
    hideMainOverlay();
    if (typeof fn === 'function') fn();
  }
  function showMainNote(msg) {
    var el = byId('videoNote');
    if (!el) return;
    el.textContent = msg || '';
    el.hidden = !msg;
  }
  function hideMainNote() { var el = byId('videoNote'); if (el) el.hidden = true; }
  function hideResumeBar() { var el = byId('videoResumeBar'); if (el) el.hidden = true; V.resumeTarget = null; }

  function saveResume(id, t) {
    if (id == null) return;
    V.resume[String(id)] = Math.round(t * 10) / 10;
    lsSet(LS_RESUME, JSON.stringify(V.resume));
  }
  function deleteResume(id) {
    if (id == null) return;
    var k = String(id);
    if (Object.prototype.hasOwnProperty.call(V.resume, k)) {
      delete V.resume[k];
      lsSet(LS_RESUME, JSON.stringify(V.resume));
    }
  }

  function curItem() { return V.currentId != null ? (V.byId.get(V.currentId) || null) : null; }

  function clearMain(msg) {
    V.compatToken++;
    V.currentId = null;
    var v = mainVideo();
    if (v) {
      v.pause(); v.removeAttribute('src'); v.querySelectorAll('track').forEach(function (t) { t.remove(); }); v.removeAttribute('poster'); v.load();
    }
    byId('videoStage').classList.remove('portrait');
    byId('videoTitle').textContent = '동영상을 골라 주세요';
    byId('videoMeta').innerHTML = '';
    byId('videoDesc').textContent = '';
    byId('videoTags').innerHTML = '';
    hideMainNote(); hideMainOverlay(); hideResumeBar();
    var empty = byId('videoStageEmpty');
    empty.textContent = msg || '동영상이 없습니다.';
    empty.hidden = false;
    highlightQueue();
  }

  function settlePlayer(autoplay) {
    var cur = curItem();
    if (!cur || !isPlayable(cur)) cur = V.items.find(isPlayable) || null;
    if (cur) selectMain(cur.id, { autoplay: !!autoplay });
    else clearMain(V.items.length ? '재생할 수 있는 동영상이 없습니다 (원본이 있는 매체가 연결되어 있지 않습니다).' : '조건에 맞는 동영상이 없습니다.');
  }

  function selectMain(id, opts) {
    opts = opts || {};
    var it = V.byId.get(id);
    if (!it || !isPlayable(it)) return;
    V.currentId = it.id;
    V.compatToken++;
    V.mainNeedsMount = false;
    var v = mainVideo();
    v.pause();
    v.removeAttribute('src');
    v.querySelectorAll('track').forEach(function (t) { t.remove(); });
    v.dataset.compat = '';
    v.poster = posterUrl(it);
    v.load();
    hideMainNote(); hideMainOverlay(); hideResumeBar();
    var empty = byId('videoStageEmpty'); if (empty) empty.hidden = true;
    byId('videoStage').classList.toggle('portrait', isPortrait(it));
    addSubtitleTrack(v, it, true);
    renderMainInfo(it);
    highlightQueue();
    mountMain(it, !!opts.autoplay);
    fillDetail(it);
  }

  function mountMain(it, auto) {
    var v = mainVideo();
    var token = V.compatToken;
    if (!canDirectPlay(v, it)) { startMainCompat(it, token, auto); return; }
    v.dataset.compat = '';
    v.src = videoUrl(it);
    v.load();
    if (auto) tryPlayMain(token);
  }

  function tryPlayMain(token) {
    if (token != null && token !== V.compatToken) return;
    var v = mainVideo();
    var p = null;
    try { p = v.play(); } catch (e) { p = null; }
    if (p && typeof p.then === 'function') {
      p.catch(function (err) {
        if (token != null && token !== V.compatToken) return;
        if (err && err.name === 'NotAllowedError') {
          showMainOverlay('다음 동영상 ▶', function () { tryPlayMain(V.compatToken); });
        }
      });
    }
  }

  async function startMainCompat(it, token, auto) {
    var v = mainVideo();
    v.dataset.compat = '1';
    var base = '/api/photos/' + it.id + '/video/compat';
    var retry = '';
    showMainNote('이 브라우저에서 재생할 수 있는 형식으로 바꾸는 중…');
    for (;;) {
      if (token !== V.compatToken) return;
      var s;
      try {
        var resp = await fetch(base + '/status?x=1' + sensQuery() + retry, { cache: 'no-store', credentials: 'same-origin' });
        s = await resp.json();
      } catch (e) { s = { state: 'error', error: e.message }; }
      retry = '';
      if (token !== V.compatToken) return;
      if (s.ready) {
        hideMainNote();
        v.src = compatUrl(it);
        v.load();
        if (auto) tryPlayMain(token);
        return;
      }
      if (s.state === 'error') { showMainNote('변환하지 못했습니다: ' + (s.error || '알 수 없는 오류')); return; }
      var pct = Math.round((s.progress || 0) * 100);
      showMainNote(s.state === 'queued' ? '다른 동영상 변환을 기다리는 중…' : ('이 브라우저용으로 변환하는 중… ' + pct + '%'));
      await new Promise(function (r) { setTimeout(r, 1500); });
    }
  }

  function onMainError() {
    var it = curItem(), v = mainVideo();
    if (!it || !v) return;
    if (!v.getAttribute('src')) return;
    if (v.dataset.compat === '1') {
      showMainNote('이 동영상을 재생하지 못했습니다. ⬇ 내려받기로 원본을 받아 볼 수 있습니다.');
      return;
    }
    startMainCompat(it, V.compatToken, false);
  }

  function onMainLoadedMetadata() {
    var v = mainVideo(), it = curItem();
    if (!it || !v) return;
    var track = v.querySelector('track[kind="subtitles"]');
    if (track && track.track) { try { track.track.mode = 'showing'; } catch (e) {} }
    if (V.mode !== 'player') return;
    var saved = V.resume[String(it.id)];
    if (saved != null && isFinite(v.duration) && v.duration > 0 && saved >= 5 && saved < v.duration - 10) {
      V.resumeTarget = saved;
      var txt = byId('videoResumeText');
      if (txt) txt.textContent = '이어보기 ' + fmtClock(saved);
      var bar = byId('videoResumeBar');
      if (bar) bar.hidden = false;
    } else {
      hideResumeBar();
      if (saved != null) deleteResume(it.id);
    }
  }

  function onMainTimeUpdate() {
    var v = mainVideo(), it = curItem();
    if (!it || !v || !v.duration || !isFinite(v.duration)) return;
    if (V.mode !== 'player') return;
    if (v.currentTime < 5 || v.currentTime >= v.duration - 10) { deleteResume(it.id); return; }
    var now = Date.now();
    if (now - V.lastResumeSaveAt < 1000) return;
    V.lastResumeSaveAt = now;
    saveResume(it.id, v.currentTime);
  }

  async function onMainEnded() {
    if (V.mode !== 'player') return;
    var v = mainVideo(), it = curItem();
    if (!it) return;
    deleteResume(it.id);
    if (V.repeat === 'one') {
      try { v.currentTime = 0; } catch (e) {}
      tryPlayMain(V.compatToken);
      return;
    }
    if (!V.autoPlay) return;
    var next = await findPlayable(it.id, 1, { wrap: V.repeat === 'all' });
    if (next && V.currentId === it.id) selectMain(next.id, { autoplay: true });
  }

  function resumePlay() {
    var v = mainVideo();
    if (V.resumeTarget != null) { try { v.currentTime = V.resumeTarget; } catch (e) {} }
    hideResumeBar();
    tryPlayMain(V.compatToken);
  }
  function restartPlay() {
    var v = mainVideo();
    deleteResume(V.currentId);
    try { v.currentTime = 0; } catch (e) {}
    hideResumeBar();
    tryPlayMain(V.compatToken);
  }

  function skip(sec) {
    var v = mainVideo();
    if (!v || !v.getAttribute('src')) return;
    var dur = isFinite(v.duration) ? v.duration : Infinity;
    try { v.currentTime = Math.max(0, Math.min(dur, (v.currentTime || 0) + sec)); } catch (e) {}
  }

  async function findPlayable(fromId, step, opts) {
    opts = opts || {};
    var idx = V.items.findIndex(function (x) { return x.id === fromId; });
    var i = idx < 0 ? (step > 0 ? -1 : V.items.length) : idx;
    var wrapped = false;
    var guard = 0;
    while (guard++ < 20000) {
      i += step;
      if (i < 0 || i >= V.items.length) {
        if (step > 0 && V.hasMore) {
          var added = await loadMore();
          if (added > 0 && i < V.items.length) continue;
        }
        if (opts.wrap && !wrapped) {
          wrapped = true;
          i = step > 0 ? -1 : V.items.length;
          continue;
        }
        return null;
      }
      if (isPlayable(V.items[i])) return V.items[i];
    }
    return null;
  }

  async function next() {
    var cur = curItem();
    var nextIt = cur ? await findPlayable(cur.id, 1, { wrap: V.repeat === 'all' }) : (V.items.find(isPlayable) || null);
    if (nextIt) selectMain(nextIt.id, { autoplay: true });
  }

  async function prev() {
    var cur = curItem();
    if (!cur) { var first = V.items.find(isPlayable); if (first) selectMain(first.id, { autoplay: true }); return; }
    var prevIt = await findPlayable(cur.id, -1, { wrap: V.repeat === 'all' });
    if (prevIt) selectMain(prevIt.id, { autoplay: true });
  }

  // ------------------------------------------------------------ 큐 렌더
  function renderQueue() {
    var box = byId('videoQueue');
    if (!box) return;
    var frag = document.createDocumentFragment();
    V.items.forEach(function (it) {
      var row = document.createElement('button');
      row.type = 'button';
      row.className = 'video-queue-item' + (it.id === V.currentId ? ' current' : '') + (isPlayable(it) ? '' : ' unavailable');
      row.dataset.id = String(it.id);
      var title = it.title || it.file_name || ('동영상 #' + it.id);
      var sub = fmtDate(it.taken_at) + (it.width && it.height ? (isPortrait(it) ? ' · 세로' : ' · 가로') : '');
      row.innerHTML =
        '<span class="video-queue-thumb"><img loading="lazy" alt="" src="' + escapeHtml(thumbUrl(it)) + '">' +
        (it.duration ? '<span class="video-queue-dur">' + escapeHtml(fmtDuration(it.duration)) + '</span>' : '') +
        (it.has_subtitle ? '<span class="video-queue-cc">CC</span>' : '') + '</span>' +
        '<span class="video-queue-text"><strong>' + escapeHtml(title) + '</strong>' +
        '<span class="video-queue-sub">' + escapeHtml(sub) + '</span></span>';
      row.addEventListener('click', function () {
        if (V.mode !== 'player') return;
        if (!isPlayable(it)) return;
        selectMain(it.id, { autoplay: true });
      });
      frag.appendChild(row);
    });
    box.replaceChildren(frag);
  }

  function updateQueueCount() {
    var c = byId('videoQueueCount');
    if (c) c.textContent = V.total != null ? ('(' + V.items.length + '/' + V.total + ')') : ('(' + V.items.length + ')');
    var more = byId('videoQueueMoreBtn');
    if (more) more.hidden = !V.hasMore;
  }

  function highlightQueue() {
    var box = byId('videoQueue');
    if (!box) return;
    var cur = null;
    var rows = box.querySelectorAll('.video-queue-item');
    for (var i = 0; i < rows.length; i++) {
      var on = rows[i].dataset.id === String(V.currentId);
      rows[i].classList.toggle('current', on);
      if (on) cur = rows[i];
    }
    if (cur && typeof cur.scrollIntoView === 'function') {
      try { cur.scrollIntoView({ block: 'nearest' }); } catch (e) {}
    }
  }

  // ------------------------------------------------------------ 상세(설명·태그)
  function detailKey(it) { return it.id + (V.admin && V.sensitive ? ':s' : ''); }

  async function getDetail(it) {
    var key = detailKey(it);
    if (V.detailCache.has(key)) return V.detailCache.get(key);
    var resp = await fetch('/api/photos/' + it.id + '?x=1' + sensQuery(), { cache: 'no-store', credentials: 'same-origin' });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    var d = await resp.json();
    V.detailCache.set(key, d);
    return d;
  }

  function detailTags(d) {
    var out = [];
    function add(t) { if (t && out.indexOf(t) < 0) out.push(t); }
    (d.user_tags || []).forEach(add);
    if (d.ai && Array.isArray(d.ai.tags)) d.ai.tags.forEach(add);
    (d.tag_items || []).forEach(function (t) { add(t && t.tag); });
    return out;
  }

  function detailDesc(d) {
    var lines = [];
    if (d.ai && d.ai.caption) lines.push(d.ai.caption);
    if (d.ai && d.ai.location) lines.push('📍 ' + d.ai.location);
    if (d.note) lines.push('📝 ' + d.note);
    return lines.join('\n');
  }

  function renderMainInfo(it) {
    var title = it.title || it.file_name || ('동영상 #' + it.id);
    byId('videoTitle').textContent = title;
    var chips = [];
    chips.push('<span class="video-chip">📅 ' + escapeHtml(fmtDate(it.taken_at)) + '</span>');
    if (it.duration) chips.push('<span class="video-chip">⏱ ' + escapeHtml(fmtDuration(it.duration)) + '</span>');
    if (it.width && it.height) chips.push('<span class="video-chip">' + (isPortrait(it) ? '📱 세로 ' : '🖥 가로 ') + it.width + '×' + it.height + '</span>');
    if (it.size_bytes) chips.push('<span class="video-chip">' + escapeHtml(fmtSize(it.size_bytes)) + '</span>');
    if (it.has_subtitle) chips.push('<span class="video-chip cc">💬 자막</span>');
    byId('videoMeta').innerHTML = chips.join('');
    var dl = byId('videoDownloadLink');
    if (dl) dl.href = downloadUrl(it);
    var cached = V.detailCache.get(detailKey(it));
    byId('videoDesc').textContent = cached ? detailDesc(cached) : '';
    var tagBox = byId('videoTags');
    var tags = cached ? detailTags(cached) : [];
    tagBox.innerHTML = tags.map(function (t) { return '<span class="video-tag">#' + escapeHtml(t) + '</span>'; }).join('');
  }

  function fillDetail(it) {
    getDetail(it).then(function (d) {
      if (V.mode !== 'player' || V.currentId !== it.id) return;
      byId('videoDesc').textContent = detailDesc(d);
      var tags = detailTags(d);
      byId('videoTags').innerHTML = tags.map(function (t) { return '<span class="video-tag">#' + escapeHtml(t) + '</span>'; }).join('');
    }).catch(function () {});
  }

  // ------------------------------------------------------------ 📱 쇼츠
  function slideFor(id) {
    var track = byId('videoShortsTrack');
    if (!track) return null;
    var slides = track.querySelectorAll('.video-shorts-slide');
    for (var i = 0; i < slides.length; i++) if (slides[i].dataset.id === String(id)) return slides[i];
    return null;
  }
  function currentSlide() {
    if (!V.items[V.shortsIndex]) return null;
    return slideFor(V.items[V.shortsIndex].id);
  }
  function slideVideo(slide) { return slide ? slide.querySelector('.video-shorts-video') : null; }

  function showTap(slide) {
    if (!slide) return;
    var tap = slide.querySelector('.video-shorts-tap');
    if (tap) tap.hidden = false;
  }
  function hideTap(slide) {
    if (!slide) return;
    var tap = slide.querySelector('.video-shorts-tap');
    if (tap) tap.hidden = true;
  }
  function showSlideNote(slide, msg) {
    if (!slide) return;
    var el = slide.querySelector('.video-shorts-note');
    if (!el) return;
    el.textContent = msg || '';
    el.hidden = !msg;
  }
  function hideSlideNote(slide) { showSlideNote(slide, ''); }

  function buildShortsSlide(it, i) {
    var slide = document.createElement('article');
    slide.className = 'video-shorts-slide';
    slide.dataset.id = String(it.id);
    slide.dataset.index = String(i);
    slide.style.top = (i * 100) + '%';
    var title = it.title || it.file_name || ('동영상 #' + it.id);
    var metaBits = [fmtDate(it.taken_at)];
    if (it.duration) metaBits.push(fmtDuration(it.duration));
    if (it.has_subtitle) metaBits.push('💬 자막');
    metaBits.push(isPortrait(it) ? '세로' : '가로');
    slide.innerHTML =
      '<img class="video-shorts-poster" alt="" decoding="async">' +
      '<video class="video-shorts-video" playsinline webkit-playsinline preload="none"></video>' +
      '<button type="button" class="video-shorts-tap" hidden aria-label="재생">▶</button>' +
      '<div class="video-shorts-note" hidden role="status" aria-live="polite"></div>' +
      '<div class="video-shorts-overlay">' +
      '<div class="video-shorts-title">' + escapeHtml(title) + '</div>' +
      '<div class="video-shorts-meta">' + escapeHtml(metaBits.join(' · ')) + ' · <span class="video-shorts-mute-state">' + (V.muted ? '🔇 음소거' : '🔊 소리') + '</span></div>' +
      '<div class="video-shorts-tags"></div>' +
      '</div>';
    var v = slide.querySelector('.video-shorts-video');
    v.addEventListener('ended', function () {
      var cur = V.items[V.shortsIndex];
      if (V.mode === 'shorts' && cur && cur.id === it.id) onShortsEnded();
    });
    v.addEventListener('error', function () { onShortsVideoError(slide, it); });
    v.addEventListener('play', function () {
      slide.classList.add('is-playing');
      hideTap(slide);
    });
    v.addEventListener('pause', function () {
      slide.classList.remove('is-playing');
      if (V.mode === 'shorts' && !v.ended && v.getAttribute('src')) showTap(slide);
    });
    slide.addEventListener('click', function (e) {
      if (e.target && e.target.closest && e.target.closest('.video-shorts-tap')) return;
      toggleShortsPlay(slide, it);
    });
    slide.querySelector('.video-shorts-tap').addEventListener('click', function (e) {
      e.stopPropagation();
      playShortsSlide(slide, it);
    });
    return slide;
  }

  function renderShortsTrack() {
    var track = byId('videoShortsTrack');
    if (!track) return;
    var frag = document.createDocumentFragment();
    for (var i = 0; i < V.items.length; i++) frag.appendChild(buildShortsSlide(V.items[i], i));
    track.replaceChildren(frag);
    updateShortsEmpty();
    positionShortsTrack();
    updateShortsControls();
  }

  function appendShortsTrack(fromIndex) {
    var track = byId('videoShortsTrack');
    if (!track) return;
    var frag = document.createDocumentFragment();
    for (var i = fromIndex; i < V.items.length; i++) frag.appendChild(buildShortsSlide(V.items[i], i));
    track.appendChild(frag);
    updateShortsEmpty();
  }

  function updateShortsEmpty() {
    var el = byId('videoShortsEmpty');
    if (!el) return;
    if (V.items.length > 0) { el.hidden = true; el.innerHTML = ''; return; }
    el.hidden = false;
    el.innerHTML = '<div>세로 동영상이 없습니다.<br>방향 필터를 <b>전체</b>로 바꾸거나 다른 조건을 지워 보세요.</div>' +
      '<button type="button" id="videoShortsShowAllBtn">가로 영상도 보기</button>';
    var btn = byId('videoShortsShowAllBtn');
    if (btn) btn.addEventListener('click', shortsShowAll);
  }

  function positionShortsTrack() {
    var track = byId('videoShortsTrack');
    if (!track) return;
    track.style.transform = 'translateY(-' + (V.shortsIndex * 100) + '%)';
  }

  function prepareShortsNeighbors() {
    var track = byId('videoShortsTrack');
    if (!track) return;
    var slides = track.querySelectorAll('.video-shorts-slide');
    for (var d = -1; d <= 1; d++) {
      var i = V.shortsIndex + d;
      if (i < 0 || i >= V.items.length) continue;
      var slide = slides[i];
      if (!slide) continue;
      var img = slide.querySelector('.video-shorts-poster');
      if (img && !img.getAttribute('src')) img.src = posterUrl(V.items[i]);
    }
  }

  function unmountOtherShorts(keepIdx) {
    var track = byId('videoShortsTrack');
    if (!track) return;
    var slides = track.querySelectorAll('.video-shorts-slide');
    for (var i = 0; i < slides.length; i++) {
      if (i === keepIdx) continue;
      var v = slideVideo(slides[i]);
      if (v) {
        v.pause();
        v.removeAttribute('src');
        v.querySelectorAll('track').forEach(function (t) { t.remove(); });
        try { v.load(); } catch (e) {}
      }
      slides[i].classList.remove('is-playing');
      hideSlideNote(slides[i]);
    }
  }

  function updateShortsControls() {
    var ab = byId('videoShortsAutoBtn');
    if (ab) ab.setAttribute('aria-pressed', V.autoPlay ? 'true' : 'false');
    var mb = byId('videoShortsMuteBtn');
    if (mb) {
      mb.setAttribute('aria-pressed', V.muted ? 'true' : 'false');
      mb.textContent = V.muted ? '🔇 음소거' : '🔊 소리';
    }
    var sb = byId('videoShortsSubBtn');
    if (sb) sb.setAttribute('aria-pressed', V.shortsSub ? 'true' : 'false');
    var hint = byId('videoSummary');
    if (hint && V.mode === 'shorts') {
      var cur = V.items[V.shortsIndex];
      if (cur) hint.textContent = '쇼츠 ' + (V.shortsIndex + 1) + ' / ' + (V.total != null ? V.total : V.items.length) + ' — 위·아래로 넘기거나 ↓/j · ↑/k';
    }
  }

  function fillShortsTags(it, slide) {
    var box = slide ? slide.querySelector('.video-shorts-tags') : null;
    if (!box) return;
    function paint(d) {
      var tags = detailTags(d);
      box.textContent = tags.slice(0, 8).map(function (t) { return '#' + t; }).join(' ');
    }
    var key = detailKey(it);
    if (V.detailCache.has(key)) { paint(V.detailCache.get(key)); return; }
    box.textContent = '';
    getDetail(it).then(function (d) {
      if (V.mode === 'shorts' && V.items[V.shortsIndex] && V.items[V.shortsIndex].id === it.id) paint(d);
      else paint(d);   // 슬라이드는 id 로 고정되어 있어 다른 항목이어도 같은 영상 정보입니다
    }).catch(function () {});
  }

  function shortsGo(idx, opts) {
    opts = opts || {};
    if (!V.items.length) { updateShortsControls(); return; }
    idx = Math.max(0, Math.min(V.items.length - 1, idx));
    V.shortsIndex = idx;
    V.compatToken++;
    V.shortsNeedsMount = true;
    var it = V.items[idx];
    V.currentId = it.id;
    unmountOtherShorts(idx);
    positionShortsTrack();
    prepareShortsNeighbors();
    updateShortsControls();
    var slide = slideFor(it.id);
    if (!slide) return;
    fillShortsTags(it, slide);
    if (!isPlayable(it)) {
      showSlideNote(slide, '원본 파일이 있는 매체가 연결되어 있지 않습니다');
      return;
    }
    attachShortsVideo(slide, it, opts.autoplay !== false);
  }

  function attachShortsVideo(slide, it, autoplay) {
    var v = slideVideo(slide);
    if (!v) return;
    v.pause();
    v.removeAttribute('src');
    v.querySelectorAll('track').forEach(function (t) { t.remove(); });
    try { v.load(); } catch (e) {}
    v.muted = V.muted;
    v.playsInline = true;
    v.setAttribute('playsinline', '');
    v.setAttribute('webkit-playsinline', '');
    v.dataset.compat = '';
    v.poster = posterUrl(it);
    if (it.has_subtitle) addSubtitleTrack(v, it, V.shortsSub);
    hideSlideNote(slide);
    slide.classList.remove('is-playing');
    var token = V.compatToken;
    V.shortsNeedsMount = false;
    if (!canDirectPlay(v, it)) { startShortsCompat(slide, it, token, autoplay); return; }
    v.src = videoUrl(it);
    v.load();
    if (autoplay) shortsTryPlay(slide, v, token);
    else showTap(slide);
  }

  function shortsTryPlay(slide, v, token) {
    if (token !== V.compatToken) return;
    var p = null;
    try { p = v.play(); } catch (e) { p = null; }
    if (p && typeof p.then === 'function') {
      p.catch(function (err) {
        if (token !== V.compatToken) return;
        if (err && err.name === 'NotAllowedError') showTap(slide);
      });
    }
  }

  async function startShortsCompat(slide, it, token, autoplay) {
    var v = slideVideo(slide);
    if (!v) return;
    v.dataset.compat = '1';
    var base = '/api/photos/' + it.id + '/video/compat';
    var retry = '';
    showSlideNote(slide, '이 브라우저에서 재생할 수 있는 형식으로 바꾸는 중…');
    for (;;) {
      if (token !== V.compatToken) return;
      var s;
      try {
        var resp = await fetch(base + '/status?x=1' + sensQuery() + retry, { cache: 'no-store', credentials: 'same-origin' });
        s = await resp.json();
      } catch (e) { s = { state: 'error', error: e.message }; }
      retry = '';
      if (token !== V.compatToken) return;
      if (s.ready) {
        hideSlideNote(slide);
        v.src = compatUrl(it);
        v.load();
        if (autoplay) shortsTryPlay(slide, v, token);
        return;
      }
      if (s.state === 'error') { showSlideNote(slide, '변환하지 못했습니다: ' + (s.error || '알 수 없는 오류')); return; }
      var pct = Math.round((s.progress || 0) * 100);
      showSlideNote(slide, s.state === 'queued' ? '다른 동영상 변환을 기다리는 중…' : ('이 브라우저용으로 변환하는 중… ' + pct + '%'));
      await new Promise(function (r) { setTimeout(r, 1500); });
    }
  }

  function onShortsVideoError(slide, it) {
    if (V.mode !== 'shorts') return;
    var cur = V.items[V.shortsIndex];
    if (!cur || cur.id !== it.id) return;
    var v = slideVideo(slide);
    if (!v || !v.getAttribute('src')) return;
    if (v.dataset.compat === '1') { showSlideNote(slide, '이 동영상을 재생하지 못했습니다'); return; }
    startShortsCompat(slide, it, V.compatToken, V.autoPlay);
  }

  async function shortsFindNext() {
    var idx = V.shortsIndex;
    for (var i = idx + 1; i < V.items.length; i++) if (isPlayable(V.items[i])) return i;
    if (V.hasMore) {
      var added = await loadMore();
      if (added > 0) {
        for (var j = idx + 1; j < V.items.length; j++) if (isPlayable(V.items[j])) return j;
      }
    }
    return -1;
  }

  async function onShortsEnded() {
    var it = V.items[V.shortsIndex];
    if (!it) return;
    if (V.repeat === 'one') {
      var slide = slideFor(it.id), v = slideVideo(slide);
      if (v) { try { v.currentTime = 0; } catch (e) {} shortsTryPlay(slide, v, V.compatToken); }
      return;
    }
    if (!V.autoPlay) { showTap(slideFor(it.id)); return; }
    var idxBefore = V.shortsIndex;
    var nextIdx = await shortsFindNext();
    if (V.shortsIndex !== idxBefore) return;
    if (nextIdx >= 0) shortsGo(nextIdx, { autoplay: true });
    else if (V.repeat === 'all' && V.items.length) shortsGo(0, { autoplay: true });
  }

  async function shortsNext() {
    if (!V.items.length) return;
    var idx = V.shortsIndex;
    if (idx >= V.items.length - 1) {
      if (V.hasMore) {
        var added = await loadMore();
        if (V.shortsIndex !== idx) return;
        if (added > 0 && idx + 1 < V.items.length) { shortsGo(idx + 1, { autoplay: true }); return; }
      }
      if (V.repeat === 'all' && V.items.length > 1) shortsGo(0, { autoplay: true });
      return;
    }
    shortsGo(idx + 1, { autoplay: true });
  }

  function shortsPrev() {
    if (!V.items.length) return;
    if (V.shortsIndex <= 0) return;
    shortsGo(V.shortsIndex - 1, { autoplay: true });
  }

  function toggleShortsPlay(slide, it) {
    var idx = Number(slide.dataset.index);
    if (idx !== V.shortsIndex) { shortsGo(idx, { autoplay: true }); return; }
    var v = slideVideo(slide);
    if (!v) return;
    if (!v.getAttribute('src')) { shortsGo(idx, { autoplay: true }); return; }
    if (v.paused) {
      var p = null;
      try { p = v.play(); } catch (e) { p = null; }
      if (p && typeof p.catch === 'function') p.catch(function () { showTap(slide); });
    } else {
      v.pause();
      showTap(slide);
    }
  }

  function playShortsSlide(slide, it) {
    var idx = Number(slide.dataset.index);
    if (idx !== V.shortsIndex) { shortsGo(idx, { autoplay: true }); return; }
    var v = slideVideo(slide);
    if (!v || !v.getAttribute('src')) { shortsGo(idx, { autoplay: true }); return; }
    var p = null;
    try { p = v.play(); } catch (e) { p = null; }
    if (p && typeof p.catch === 'function') p.catch(function () { showTap(slide); });
  }

  function toggleMute() {
    V.muted = !V.muted;
    lsSet(LS_MUTED, V.muted ? '1' : '0');
    var videos = document.querySelectorAll('.video-shorts-video');
    for (var i = 0; i < videos.length; i++) videos[i].muted = V.muted;
    var states = document.querySelectorAll('.video-shorts-mute-state');
    for (var j = 0; j < states.length; j++) states[j].textContent = V.muted ? '🔇 음소거' : '🔊 소리';
    updateShortsControls();
  }

  function toggleSubtitles() {
    V.shortsSub = !V.shortsSub;
    var slide = currentSlide();
    var v = slideVideo(slide);
    if (v) {
      var track = v.querySelector('track[kind="subtitles"]');
      if (track && track.track) { try { track.track.mode = V.shortsSub ? 'showing' : 'hidden'; } catch (e) {} }
    }
    updateShortsControls();
  }

  function shortsShowAll() {
    V.filters.orientation = '';
    var sel = byId('videoOrientation');
    if (sel) sel.value = '';
    return reload({ autoplay: V.autoPlay });
  }

  // ------------------------------------------------------------ 공통 (모드·자동재생·반복)
  function updateAutoUi() {
    var ab = byId('videoAutoBtn');
    if (ab) ab.setAttribute('aria-pressed', V.autoPlay ? 'true' : 'false');
    var sb = byId('videoShortsAutoBtn');
    if (sb) sb.setAttribute('aria-pressed', V.autoPlay ? 'true' : 'false');
    var rep = byId('videoRepeat');
    if (rep) rep.value = V.repeat;
  }

  function toggleAutoPlay() {
    V.autoPlay = !V.autoPlay;
    lsSet(LS_AUTO, V.autoPlay ? '1' : '0');
    updateAutoUi();
  }

  function setRepeat(value) {
    V.repeat = (value === 'all' || value === 'one') ? value : 'off';
    lsSet(LS_REPEAT, V.repeat);
    updateAutoUi();
  }

  function toggleSensitive() {
    if (!V.admin) return;
    V.sensitive = !V.sensitive;
    updateAdminUi();
    reload({ autoplay: false });
  }

  function toggleHidden() {
    if (!V.admin) return;
    V.hidden = !V.hidden;
    updateAdminUi();
    reload({ autoplay: false });
  }

  function updateModeButtons() {
    var pb = byId('videoModePlayerBtn'), sb = byId('videoModeShortsBtn');
    if (pb) pb.classList.toggle('active', V.mode === 'player');
    if (sb) sb.classList.toggle('active', V.mode === 'shorts');
  }

  function showView() {
    var shorts = V.mode === 'shorts';
    var pv = byId('videoPlayerView'), sv = byId('videoShortsView');
    if (pv) pv.hidden = shorts;
    if (sv) sv.hidden = !shorts;
    updateModeButtons();
  }

  function stopAllVideos() {
    V.compatToken++;
    var v = mainVideo();
    if (v) {
      v.pause();
      v.removeAttribute('src');
      v.querySelectorAll('track').forEach(function (t) { t.remove(); });
      try { v.load(); } catch (e) {}
    }
    V.mainNeedsMount = true;
    var svs = document.querySelectorAll('.video-shorts-video');
    for (var i = 0; i < svs.length; i++) {
      svs[i].pause();
      svs[i].removeAttribute('src');
      svs[i].querySelectorAll('track').forEach(function (t) { t.remove(); });
      try { svs[i].load(); } catch (e) {}
    }
    var slides = document.querySelectorAll('.video-shorts-slide');
    for (var j = 0; j < slides.length; j++) {
      slides[j].classList.remove('is-playing');
      hideSlideNote(slides[j]);
    }
    V.shortsNeedsMount = true;
    hideMainOverlay();
    hideMainNote();
    hideResumeBar();
  }

  async function setMode(mode) {
    if (mode !== 'player' && mode !== 'shorts') return;
    if (V.mode === mode) { showView(); return; }
    V.mode = mode;
    stopAllVideos();
    showView();
    if (mode === 'shorts') {
      if (!V.filters.orientation) {
        V.filters.orientation = 'portrait';
        var sel = byId('videoOrientation');
        if (sel) sel.value = 'portrait';
        await reload({ autoplay: V.autoPlay });
        return;
      }
      renderShortsTrack();
      if (!V.items.length) { updateShortsControls(); return; }
      var idx = V.items.findIndex(function (x) { return x.id === V.currentId; });
      V.shortsIndex = idx >= 0 ? idx : 0;
      shortsGo(V.shortsIndex, { autoplay: V.autoPlay });
    } else {
      var it = V.items[V.shortsIndex] || curItem();
      if (!it || !isPlayable(it)) it = V.items.find(isPlayable) || null;
      if (it) selectMain(it.id, { autoplay: V.autoPlay });
      else clearMain('재생할 수 있는 동영상이 없습니다.');
      highlightQueue();
    }
  }

  async function open() {
    var tab = byId('tab-videos');
    if (!tab || !tab.classList.contains('active')) return;
    var changed = await syncAdmin();
    if (!V.initialized) {
      V.initialized = true;
      updateAutoUi();
      showView();
      await loadFacets();
      await reload({ autoplay: false });
      return;
    }
    if (changed) {
      await loadFacets();
      await reload({ autoplay: false });
      return;
    }
    if (V.mode === 'player') {
      if ((V.mainNeedsMount || !V.currentId) && V.items.length) {
        var cur = curItem();
        if (!cur || !isPlayable(cur)) cur = V.items.find(isPlayable) || null;
        if (cur) selectMain(cur.id, { autoplay: false });
      }
    } else if (V.shortsNeedsMount && V.items.length) {
      shortsGo(V.shortsIndex, { autoplay: V.autoPlay });
    }
  }

  function close() {
    if (!V.initialized) return;
    stopAllVideos();
  }

  function openInPhotoViewer() {
    if (V.currentId == null) return;
    if (typeof openPhotoViewer === 'function') {
      try {
        var p = openPhotoViewer(V.currentId);
        if (p && typeof p.catch === 'function') p.catch(function () {});
      } catch (e) {}
    }
  }

  // ------------------------------------------------------------ 이벤트 연결
  function bindEvents() {
    var v = mainVideo();
    if (v) {
      v.addEventListener('ended', onMainEnded);
      v.addEventListener('timeupdate', onMainTimeUpdate);
      v.addEventListener('loadedmetadata', onMainLoadedMetadata);
      v.addEventListener('error', onMainError);
      v.addEventListener('play', function () { hideMainOverlay(); hideResumeBar(); });
    }
    var track = byId('videoShortsTrack');
    if (track) {
      track.addEventListener('touchstart', function (e) {
        if (V.mode !== 'shorts' || !e.touches || e.touches.length !== 1) return;
        V.touchY = e.touches[0].clientY;
        V.touchX = e.touches[0].clientX;
      }, { passive: true });
      track.addEventListener('touchmove', function (e) {
        if (V.mode !== 'shorts') return;
        if (e.cancelable) e.preventDefault();
      }, { passive: false });
      track.addEventListener('touchend', function (e) {
        if (V.mode !== 'shorts' || V.touchY == null) return;
        var t = e.changedTouches && e.changedTouches[0];
        if (!t) { V.touchY = null; return; }
        var dy = t.clientY - V.touchY, dx = t.clientX - V.touchX;
        V.touchY = null;
        if (Math.abs(dy) < 45 || Math.abs(dy) < Math.abs(dx)) return;
        if (dy < 0) shortsNext(); else shortsPrev();
      }, { passive: true });
    }
    var stage = document.querySelector('.video-shorts-stage');
    if (stage) {
      stage.addEventListener('wheel', function (e) {
        if (V.mode !== 'shorts') return;
        if (e.cancelable) e.preventDefault();
        var now = Date.now();
        if (now - V.wheelAt < 450) return;
        if (Math.abs(e.deltaY) < 12) return;
        V.wheelAt = now;
        if (e.deltaY > 0) shortsNext(); else shortsPrev();
      }, { passive: false });
    }
    document.addEventListener('keydown', function (e) {
      if (V.mode !== 'shorts') return;
      var tab = byId('tab-videos');
      if (!tab || !tab.classList.contains('active')) return;
      var t = e.target;
      var tag = (t && t.tagName ? t.tagName : '').toUpperCase();
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (t && t.isContentEditable)) return;
      var k = e.key;
      if (k === 'ArrowDown' || k === 'j' || k === 'J') { e.preventDefault(); shortsNext(); }
      else if (k === 'ArrowUp' || k === 'k' || k === 'K') { e.preventDefault(); shortsPrev(); }
    }, { passive: false });
    document.addEventListener('visibilitychange', function () {
      if (document.visibilityState !== 'hidden') return;
      var mv = mainVideo();
      if (mv) { try { mv.pause(); } catch (e) {} }
      var svs = document.querySelectorAll('.video-shorts-video');
      for (var i = 0; i < svs.length; i++) { try { svs[i].pause(); } catch (e) {} }
    });
  }

  function init() {
    bindEvents();
    updateAutoUi();
    updateAdminUi();
    showView();
  }

  window.videosTab = {
    open: open,
    close: close,
    setMode: setMode,
    applyFilters: applyFilters,
    shuffle: shuffle,
    loadMore: loadMore,
    toggleSensitive: toggleSensitive,
    toggleHidden: toggleHidden,
    toggleAutoPlay: toggleAutoPlay,
    setRepeat: setRepeat,
    prev: prev,
    next: next,
    skip: skip,
    resumePlay: resumePlay,
    restartPlay: restartPlay,
    overlayAction: overlayAction,
    openInPhotoViewer: openInPhotoViewer,
    shortsPrev: shortsPrev,
    shortsNext: shortsNext,
    shortsShowAll: shortsShowAll,
    toggleMute: toggleMute,
    toggleSubtitles: toggleSubtitles,
    // 테스트·디버그용 상태 (읽기 전용처럼 다뤄 주세요)
    _state: V
  };

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
