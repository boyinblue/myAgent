// 🔐 URL 초대장 — 게스트 전용 경량 뷰어
// · PIN 을 /api/guest/redeem 에서 교환해 받은 myagent_guest 쿠키(HttpOnly)로만 API 를 부릅니다.
// · 서버가 준 문자열은 전부 textContent 로만 화면에 넣습니다 (innerHTML 미사용 → XSS 방지).
// · 동영상은 <video controls playsinline> 로 재생하고, 기기가 코덱을 못 읽으면 compat(H.264 변환)로 폴백합니다.
(function () {
  'use strict';

  var state = {
    session: null,
    items: [],
    total: 0,
    page: 0,
    perPage: 60,
    hasMore: false,
    sort: 'taken_desc',
    loading: false,
    lastDay: null,
    viewer: { open: false, index: -1, token: 0, compatTimer: null }
  };

  function $(id) { return document.getElementById(id); }

  var els = {};

  function make(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function apiGet(url) {
    return fetch(url, { credentials: 'same-origin', cache: 'no-store' });
  }

  function readJson(resp) {
    return resp.json().catch(function () { return {}; }).then(function (data) {
      return { resp: resp, data: data || {} };
    });
  }

  function formatDateTime(text) {
    if (!text) return '';
    return String(text).replace('T', ' ').slice(0, 16);
  }

  function formatDuration(sec) {
    var n = Number(sec);
    if (!isFinite(n) || n <= 0) return '';
    n = Math.round(n);
    var m = Math.floor(n / 60);
    var s = n % 60;
    return m + ':' + (s < 10 ? '0' + s : s);
  }

  function dayKey(takenAt) {
    var s = String(takenAt || '');
    return /^\d{4}-\d{2}-\d{2}/.test(s) ? s.slice(0, 10) : '';
  }

  function dayLabel(key) {
    if (!key) return '날짜 없음';
    var p = key.split('-');
    if (p.length !== 3) return key;
    return p[0] + '년 ' + Number(p[1]) + '월 ' + Number(p[2]) + '일';
  }

  function photoUrl(id, suffix) {
    return '/api/guest/photos/' + encodeURIComponent(id) + (suffix || '');
  }

  // ---------------- 상태 표시

  function showNotice(text, bad) {
    els.notice.textContent = text || '';
    els.notice.classList.toggle('g-notice-bad', !!bad);
  }

  function setViewerStatus(text) {
    els.viewerStatus.textContent = text || '';
  }

  function showExpired(title) {
    stopCompatTimer();
    clearMedia();
    els.viewer.hidden = true;
    document.body.classList.remove('g-viewer-open');
    els.expiredTitle.textContent = title || '초대가 종료되었습니다';
    els.expired.hidden = false;
    els.grid.setAttribute('aria-hidden', 'true');
  }

  // ---------------- 세션·목록

  function loadSession() {
    apiGet('/api/guest/session').then(readJson).then(function (r) {
      if (r.resp.status === 401) { showExpired('초대가 종료되었거나 세션이 만료되었습니다'); return; }
      if (!r.resp.ok) throw new Error(r.data.error || ('오류 (' + r.resp.status + ')'));
      state.session = r.data;
      els.label.textContent = r.data.label || '사진 초대장';
      updateMeta();
      loadMore(true);
    }).catch(function (err) {
      showNotice((err && err.message) || '초대 정보를 불러오지 못했습니다.', true);
    });
  }

  function updateMeta() {
    var s = state.session || {};
    var parts = ['사진 ' + (state.total || Number(s.photo_count) || 0) + '장'];
    if (s.expires_text) parts.push('초대 만료 ' + s.expires_text);
    els.meta.textContent = parts.join(' · ');
  }

  function loadMore(reset) {
    if (state.loading) return Promise.resolve();
    if (!reset && !state.hasMore) return Promise.resolve();
    state.loading = true;
    els.moreBtn.disabled = true;
    els.moreBtn.textContent = '불러오는 중…';
    var page = reset ? 1 : state.page + 1;
    var url = '/api/guest/photos?page=' + page + '&per_page=' + state.perPage + '&sort=' + encodeURIComponent(state.sort);
    return apiGet(url).then(readJson).then(function (r) {
      if (r.resp.status === 401) {
        state.loading = false;
        showExpired('초대가 종료되었거나 세션이 만료되었습니다');
        return;
      }
      if (!r.resp.ok) throw new Error(r.data.error || ('오류 (' + r.resp.status + ')'));
      var data = r.data;
      if (reset) {
        state.items = [];
        state.lastDay = null;
        els.grid.textContent = '';
      }
      state.page = page;
      state.total = Number(data.total || 0);
      state.hasMore = !!data.has_more;
      appendItems(data.items || []);
      state.loading = false;
      updateMeta();
      renderMore();
      if (state.total === 0) showNotice('이 초대에 볼 수 있는 사진이 없습니다.');
      else showNotice('');
    }).catch(function (err) {
      state.loading = false;
      els.moreBtn.disabled = false;
      els.moreBtn.textContent = '더 보기';
      els.moreBtn.hidden = false;
      showNotice((err && err.message) || '사진을 불러오지 못했습니다.', true);
    });
  }

  function renderMore() {
    els.moreBtn.hidden = !state.hasMore;
    els.moreBtn.disabled = false;
    els.moreBtn.textContent = '더 보기';
  }

  function appendItems(items) {
    for (var i = 0; i < items.length; i++) {
      var item = items[i];
      var key = dayKey(item.taken_at);
      if (key !== state.lastDay) {
        state.lastDay = key;
        els.grid.appendChild(make('div', 'g-day', dayLabel(key)));
      }
      var index = state.items.length;
      state.items.push(item);
      els.grid.appendChild(createThumb(item, index));
    }
  }

  function createThumb(item, index) {
    var btn = make('button', 'g-thumb');
    btn.type = 'button';
    btn.setAttribute('aria-label', (dayLabel(dayKey(item.taken_at))) + (item.media_type === 'video' ? ' 동영상' : ' 사진'));
    var img = document.createElement('img');
    img.loading = 'lazy';
    img.decoding = 'async';
    img.alt = '';
    img.src = photoUrl(item.id, '/image?size=s');
    img.addEventListener('error', function () {
      if (img.parentNode === btn) btn.replaceChild(make('span', 'g-thumb-missing', '미리보기 없음'), img);
    });
    btn.appendChild(img);
    if (item.media_type === 'video') {
      var dur = formatDuration(item.duration);
      btn.appendChild(make('span', 'g-badge', '▶' + (dur ? ' ' + dur : '')));
    }
    btn.addEventListener('click', function () { openViewer(index); });
    return btn;
  }

  // ---------------- 뷰어

  function clearMedia() {
    var kids = els.viewerMedia.querySelectorAll('video');
    for (var i = 0; i < kids.length; i++) {
      try {
        kids[i].pause();
        kids[i].removeAttribute('src');
        kids[i].load();
      } catch (e) { /* ignore */ }
    }
    els.viewerMedia.textContent = '';
  }

  function stopCompatTimer() {
    if (state.viewer.compatTimer) {
      clearTimeout(state.viewer.compatTimer);
      state.viewer.compatTimer = null;
    }
  }

  function openViewer(index) {
    if (index < 0 || index >= state.items.length) return;
    state.viewer.open = true;
    state.viewer.index = index;
    state.viewer.token += 1;
    els.viewer.hidden = false;
    document.body.classList.add('g-viewer-open');
    renderViewer();
  }

  function closeViewer() {
    stopCompatTimer();
    state.viewer.token += 1;
    state.viewer.open = false;
    state.viewer.index = -1;
    clearMedia();
    els.viewer.hidden = true;
    document.body.classList.remove('g-viewer-open');
  }

  function moveViewer(delta) {
    var next = state.viewer.index + delta;
    if (next < 0) return;
    if (next >= state.items.length) {
      if (state.hasMore) {
        loadMore(false).then(function () {
          if (next < state.items.length) openViewer(next);
        });
      }
      return;
    }
    openViewer(next);
  }

  function renderViewer() {
    stopCompatTimer();
    clearMedia();
    var token = state.viewer.token;
    var item = state.items[state.viewer.index];
    if (!item) return;
    var isVideo = item.media_type === 'video';

    els.viewerPos.textContent = (state.viewer.index + 1) + ' / ' + Math.max(state.total || 0, state.items.length);
    els.viewerPrev.disabled = state.viewer.index <= 0;
    els.viewerNext.disabled = (state.viewer.index >= state.items.length - 1) && !state.hasMore;
    els.viewerCaption.textContent = [formatDateTime(item.taken_at), isVideo ? '동영상' : '사진'].filter(Boolean).join(' · ');
    setViewerStatus('');

    if (state.session && state.session.allow_download) {
      els.viewerDownload.hidden = false;
      els.viewerDownload.href = photoUrl(item.id, '/download');
      els.viewerDownload.setAttribute('download', '');
      els.viewerDownload.textContent = '⤓ 원본 저장';
    } else {
      els.viewerDownload.hidden = true;
      els.viewerDownload.removeAttribute('href');
    }

    if (isVideo) {
      var video = document.createElement('video');
      video.controls = true;
      video.playsInline = true;
      video.setAttribute('playsinline', '');
      video.setAttribute('webkit-playsinline', '');
      video.preload = 'metadata';
      video.src = photoUrl(item.id, '/video');
      var compatStarted = false;
      video.addEventListener('error', function () {
        if (token !== state.viewer.token || compatStarted) return;
        compatStarted = true;
        startCompatFallback(token, item, video);
      });
      els.viewerMedia.appendChild(video);
    } else {
      var img = document.createElement('img');
      img.alt = '';
      img.decoding = 'async';
      img.src = photoUrl(item.id, '/image?size=l');
      img.addEventListener('error', function () {
        if (token !== state.viewer.token) return;
        setViewerStatus('사진을 불러오지 못했습니다. 원본이 있는 매체가 연결되어 있지 않을 수 있습니다.');
      });
      els.viewerMedia.appendChild(img);
    }

    // 선택 정보(제목·태그) — 실패해도 뷰어는 그대로 동작합니다
    apiGet(photoUrl(item.id, '')).then(readJson).then(function (r) {
      if (token !== state.viewer.token || !r.resp.ok) return;
      var info = r.data || {};
      var extra = [];
      if (info.title) extra.push(info.title);
      if (info.tags && info.tags.length) extra.push(info.tags.join(' · '));
      if (extra.length) els.viewerCaption.textContent = els.viewerCaption.textContent + '\n' + extra.join('\n');
    }).catch(function () { /* ignore */ });
  }

  function setVideoSrc(videoEl, url) {
    try {
      videoEl.src = url;
      videoEl.load();
      var p = videoEl.play();
      if (p && p.catch) p.catch(function () { /* 자동 재생이 막히면 사용자가 눌러 재생 */ });
    } catch (e) { /* ignore */ }
  }

  function startCompatFallback(token, item, videoEl) {
    if (token !== state.viewer.token) return;
    setViewerStatus('이 기기에서 바로 재생할 수 없는 형식이라 변환을 준비하고 있습니다…');
    var tries = 0;
    function poll() {
      if (token !== state.viewer.token) return;
      state.viewer.compatTimer = null;
      apiGet(photoUrl(item.id, '/video/compat/status')).then(readJson).then(function (r) {
        if (token !== state.viewer.token) return;
        if (r.resp.status === 401) { showExpired('초대가 종료되었거나 세션이 만료되었습니다'); return; }
        if (r.resp.status === 429) {
          state.viewer.compatTimer = setTimeout(poll, 3000);
          return;
        }
        if (!r.resp.ok) throw new Error('변환 상태를 확인하지 못했습니다.');
        var d = r.data || {};
        if (d.ready || d.state === 'ready') {
          setViewerStatus('');
          setVideoSrc(videoEl, photoUrl(item.id, '/video/compat'));
          return;
        }
        if (d.state === 'error') {
          setViewerStatus('이 동영상은 재생할 수 없습니다.' + (d.error ? ' (' + d.error + ')' : ''));
          return;
        }
        tries += 1;
        if (tries > 150) {
          setViewerStatus('변환이 오래 걸리고 있습니다. 잠시 뒤 다시 열어 주세요.');
          return;
        }
        var pct = (typeof d.progress === 'number' && d.progress > 0) ? ' ' + Math.round(d.progress * 100) + '%' : '';
        setViewerStatus('동영상을 변환하고 있습니다…' + pct);
        state.viewer.compatTimer = setTimeout(poll, 2000);
      }).catch(function (err) {
        if (token !== state.viewer.token) return;
        setViewerStatus((err && err.message) || '변환 상태를 확인하지 못했습니다.');
      });
    }
    poll();
  }

  // ---------------- 이벤트

  function toggleSort() {
    state.sort = state.sort === 'taken_desc' ? 'taken_asc' : 'taken_desc';
    els.sortBtn.textContent = state.sort === 'taken_desc' ? '최신순 ▾' : '오래된순 ▾';
    if (state.items.length) loadMore(true);
  }

  function logout() {
    fetch('/api/guest/logout', { method: 'POST', credentials: 'same-origin' })
      .catch(function () { return null; })
      .then(function () { window.location.replace('/i'); });
  }

  function bindEvents() {
    els.moreBtn.addEventListener('click', function () { loadMore(false); });
    els.sortBtn.addEventListener('click', toggleSort);
    els.logoutBtn.addEventListener('click', logout);
    els.viewerClose.addEventListener('click', closeViewer);
    els.viewerPrev.addEventListener('click', function () { moveViewer(-1); });
    els.viewerNext.addEventListener('click', function () { moveViewer(1); });

    document.addEventListener('keydown', function (ev) {
      if (!state.viewer.open) return;
      if (ev.key === 'Escape') closeViewer();
      else if (ev.key === 'ArrowLeft') moveViewer(-1);
      else if (ev.key === 'ArrowRight') moveViewer(1);
    });

    // 좌우 스와이프 (뷰어)
    var touchX = null;
    var touchY = null;
    els.viewerStage.addEventListener('touchstart', function (ev) {
      if (!ev.touches || ev.touches.length !== 1) return;
      touchX = ev.touches[0].clientX;
      touchY = ev.touches[0].clientY;
    }, { passive: true });
    els.viewerStage.addEventListener('touchend', function (ev) {
      if (touchX === null || !ev.changedTouches || !ev.changedTouches.length) return;
      var dx = ev.changedTouches[0].clientX - touchX;
      var dy = ev.changedTouches[0].clientY - touchY;
      touchX = null;
      touchY = null;
      if (Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy) * 1.5) moveViewer(dx < 0 ? 1 : -1);
    }, { passive: true });

    // 무한 스크롤 (IntersectionObserver 지원 시)
    if ('IntersectionObserver' in window) {
      var io = new IntersectionObserver(function (entries) {
        for (var i = 0; i < entries.length; i++) {
          if (entries[i].isIntersecting && state.hasMore && !state.loading) loadMore(false);
        }
      }, { rootMargin: '400px 0px' });
      io.observe(els.sentinel);
    }
  }

  function init() {
    els.label = $('gLabel');
    els.meta = $('gMeta');
    els.sortBtn = $('gSortBtn');
    els.logoutBtn = $('gLogoutBtn');
    els.notice = $('gNotice');
    els.grid = $('gGrid');
    els.moreBtn = $('gMoreBtn');
    els.sentinel = $('gSentinel');
    els.viewer = $('gViewer');
    els.viewerPos = $('gViewerPos');
    els.viewerClose = $('gViewerClose');
    els.viewerStage = $('gViewerStage');
    els.viewerPrev = $('gViewerPrev');
    els.viewerNext = $('gViewerNext');
    els.viewerMedia = $('gViewerMedia');
    els.viewerCaption = $('gViewerCaption');
    els.viewerStatus = $('gViewerStatus');
    els.viewerDownload = $('gViewerDownload');
    els.expired = $('gExpired');
    els.expiredTitle = $('gExpiredTitle');
    if (!els.grid) return;
    bindEvents();
    loadSession();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
