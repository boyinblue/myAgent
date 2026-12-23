// 📋 날짜별 로그 · 몸무게 · 운동 · 꼬몽과의 대화 (관리자 화면에만 로드됩니다)
// - 날짜 페이지(하루 보기)의 '📋 오늘의 로그 · 몸무게 · 운동 · 대화' 카드가 부릅니다.
// - 모든 API(/api/life-logs...) 는 관리자 전용입니다. 저장·삭제는 adminSend() 로 보내
//   세션이 끝난 사이 403 admin_required 가 오면 관리자 로그인 창부터 띄웁니다.
(function () {
  'use strict';

  var state = { day: null, data: null };
  var CATEGORY_LABELS = {
    general: '일상', health: '건강', work: '업무', family: '가족',
    money: '지출', idea: '아이디어', other: '기타'
  };

  function el(id) { return document.getElementById(id); }

  function esc(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function fmtNum(value) {
    var n = Number(value);
    if (!isFinite(n)) return String(value == null ? '' : value);
    return String(Math.round(n * 100) / 100);
  }

  function categoryLabel(value) {
    var key = String(value || 'general');
    return CATEGORY_LABELS[key] || key;
  }

  function nowHm() {
    var d = new Date();
    return ('0' + d.getHours()).slice(-2) + ':' + ('0' + d.getMinutes()).slice(-2);
  }

  function safeList(items) {
    return Array.isArray(items) ? items : [];
  }

  // ---------------- 렌더 ----------------

  function renderWeightList(items) {
    var box = el('lifeWeightList');
    if (!box) return;
    if (!items.length) {
      box.innerHTML = '<li class="life-log-empty">아직 기록된 몸무게가 없습니다.</li>';
      return;
    }
    box.innerHTML = items.map(function (w) {
      var metas = [];
      if (w.measured_at) metas.push(esc(w.measured_at));
      if (w.body_fat_pct != null) metas.push('체지방 ' + esc(fmtNum(w.body_fat_pct)) + '%');
      if (w.memo) metas.push(esc(w.memo));
      return '<li class="life-log-item"><div class="life-log-item-main">' +
        '<span class="life-log-chip">⚖️ ' + esc(fmtNum(w.weight_kg)) + ' kg</span>' +
        (metas.length ? '<span class="life-log-meta">' + metas.join(' · ') + '</span>' : '') +
        '</div><button type="button" class="life-log-del" title="삭제" aria-label="몸무게 기록 삭제" ' +
        'onclick="deleteLifeLog(\'weight\',' + Number(w.id) + ')">✕</button></li>';
    }).join('');
  }

  function renderWorkoutList(items) {
    var box = el('lifeWorkoutList');
    if (!box) return;
    if (!items.length) {
      box.innerHTML = '<li class="life-log-empty">아직 기록된 운동이 없습니다.</li>';
      return;
    }
    box.innerHTML = items.map(function (w) {
      var parts = [];
      if (w.duration_min != null) parts.push(fmtNum(w.duration_min) + '분');
      if (w.distance_km != null) parts.push(fmtNum(w.distance_km) + 'km');
      if (w.calories != null) parts.push(fmtNum(w.calories) + 'kcal');
      if (w.performed_at) parts.push(esc(w.performed_at));
      var extra = [];
      if (w.detail) extra.push(esc(w.detail));
      if (w.memo) extra.push(esc(w.memo));
      return '<li class="life-log-item"><div class="life-log-item-main">' +
        '<span class="life-log-chip">🏃 ' + esc(w.kind) + '</span>' +
        (parts.length ? '<span class="life-log-meta">' + parts.join(' · ') + '</span>' : '') +
        (extra.length ? '<div class="life-log-meta">' + extra.join(' · ') + '</div>' : '') +
        '</div><button type="button" class="life-log-del" title="삭제" aria-label="운동 기록 삭제" ' +
        'onclick="deleteLifeLog(\'workout\',' + Number(w.id) + ')">✕</button></li>';
    }).join('');
  }

  function renderDailyList(items) {
    var box = el('lifeDailyList');
    if (!box) return;
    if (!items.length) {
      box.innerHTML = '<li class="life-log-empty">아직 오늘의 로그가 없습니다.</li>';
      return;
    }
    box.innerHTML = items.map(function (d) {
      var chips = '';
      if (d.logged_at) chips += '<span class="life-log-chip">' + esc(d.logged_at) + '</span>';
      chips += '<span class="life-log-chip">' + esc(categoryLabel(d.category)) + '</span>';
      return '<li class="life-log-item"><div class="life-log-item-main">' + chips + esc(d.content) +
        '</div><button type="button" class="life-log-del" title="삭제" aria-label="로그 삭제" ' +
        'onclick="deleteLifeLog(\'daily\',' + Number(d.id) + ')">✕</button></li>';
    }).join('');
  }

  function renderChat(chat) {
    var box = el('lifeChatBox');
    if (!box) return;
    if (!chat) {
      box.innerHTML = '<p class="life-log-empty">아직 기록된 대화가 없어요.</p>';
      return;
    }
    var html = '';
    if (chat.has_sensitive_omitted) html += '<div><span class="life-chat-badge">민감 항목 제외됨</span></div>';
    html += '<p class="life-chat-summary">' + esc(chat.summary) + '</p>';
    if (Array.isArray(chat.highlights) && chat.highlights.length) {
      html += '<ul class="life-chat-highlights">' + chat.highlights.map(function (h) {
        var text = typeof h === 'string' ? h : (h && (h.text || h.title) ? (h.text || h.title) : JSON.stringify(h));
        return '<li>' + esc(text) + '</li>';
      }).join('') + '</ul>';
    }
    if (chat.updated_at) {
      html += '<div class="life-chat-meta">' + esc(String(chat.updated_at).replace('T', ' ').slice(0, 16)) + ' 갱신</div>';
    }
    box.innerHTML = html;
  }

  function renderAll(data) {
    renderWeightList(safeList(data.weights));
    renderWorkoutList(safeList(data.workouts));
    renderDailyList(safeList(data.daily));
    renderChat(data.chat || null);
  }

  function showLoading() {
    ['lifeWeightList', 'lifeWorkoutList', 'lifeDailyList'].forEach(function (id) {
      var node = el(id);
      if (node) node.innerHTML = '<li class="life-log-empty">불러오는 중...</li>';
    });
    var chat = el('lifeChatBox');
    if (chat) chat.innerHTML = '<p class="life-log-empty">불러오는 중...</p>';
  }

  function renderError(message) {
    ['lifeWeightList', 'lifeWorkoutList', 'lifeDailyList'].forEach(function (id) {
      var node = el(id);
      if (node) node.innerHTML = '<li class="life-log-empty">불러오지 못했습니다.</li>';
    });
    var chat = el('lifeChatBox');
    if (chat) chat.innerHTML = '<p class="life-log-empty">불러오지 못했습니다: ' + esc(message) + '</p>';
  }

  // ---------------- 불러오기 ----------------

  window.loadLifeLogs = function (date) {
    var target = date || (typeof dayState !== 'undefined' && dayState && dayState.date) || '';
    if (!/^\d{4}-\d{2}-\d{2}$/.test(target)) return Promise.resolve();
    var section = el('lifeLogsSection');
    if (!section) return Promise.resolve();

    var changed = state.day !== target;
    state.day = target;
    var label = el('lifeLogsDate');
    if (label) label.textContent = target;

    if (changed) {
      ['lifeWeightKg', 'lifeWeightMemo', 'lifeWorkoutKind', 'lifeWorkoutMin', 'lifeWorkoutKm',
       'lifeWorkoutKcal', 'lifeWorkoutDetail', 'lifeDailyContent'].forEach(function (id) {
        var node = el(id);
        if (node) node.value = '';
      });
      var timeInput = el('lifeDailyTime');
      if (timeInput) timeInput.value = nowHm();
    }
    showLoading();

    return fetch('/api/life-logs?day=' + encodeURIComponent(target))
      .then(function (resp) {
        return readApiJson(resp, { authResync: false }).then(function (data) {
          return { resp: resp, data: data };
        });
      })
      .then(function (result) {
        if (state.day !== target) return;
        if (!result.resp.ok) {
          renderError(result.data && result.data.error ? result.data.error : ('HTTP ' + result.resp.status));
          return;
        }
        state.data = result.data;
        renderAll(result.data);
      })
      .catch(function (e) {
        if (state.day === target) renderError(e && e.message ? e.message : String(e));
      });
  };

  // ---------------- 저장·삭제 ----------------

  function sendJson(method, url, payload) {
    return adminSend(url, {
      method: method,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    }).then(function (r) {
      if (!r.resp.ok) {
        alert('❌ ' + ((r.data && r.data.error) || ('HTTP ' + r.resp.status)));
        return null;
      }
      return r.data;
    });
  }

  window.saveLifeWeight = function () {
    var day = state.day;
    if (!day) return Promise.resolve();
    var kgInput = el('lifeWeightKg');
    var memoInput = el('lifeWeightMemo');
    var raw = kgInput ? kgInput.value.trim() : '';
    var kg = parseFloat(raw);
    if (!raw || !isFinite(kg)) {
      alert('몸무게(kg)를 입력해 주세요.');
      if (kgInput) kgInput.focus();
      return Promise.resolve();
    }
    var btn = el('lifeWeightSave');
    if (btn) btn.disabled = true;
    return sendJson('POST', '/api/life-logs/weight', {
      day: day, weight_kg: kg, memo: memoInput ? memoInput.value.trim() : ''
    })
      .then(function (data) {
        if (!data) return;
        if (kgInput) kgInput.value = '';
        if (memoInput) memoInput.value = '';
        return window.loadLifeLogs(day);
      })
      .catch(function (e) { alert('❌ 저장하지 못했습니다: ' + (e && e.message ? e.message : e)); })
      .then(function () { if (btn) btn.disabled = false; });
  };

  window.saveLifeWorkout = function () {
    var day = state.day;
    if (!day) return Promise.resolve();
    var kindInput = el('lifeWorkoutKind');
    var kind = kindInput ? kindInput.value.trim() : '';
    if (!kind) {
      alert('운동 종목을 입력해 주세요.');
      if (kindInput) kindInput.focus();
      return Promise.resolve();
    }
    var payload = { day: day, kind: kind };
    var numFields = [['lifeWorkoutMin', 'duration_min'], ['lifeWorkoutKm', 'distance_km'], ['lifeWorkoutKcal', 'calories']];
    for (var i = 0; i < numFields.length; i++) {
      var node = el(numFields[i][0]);
      var raw = node ? node.value.trim() : '';
      if (raw === '') continue;
      var v = parseFloat(raw);
      if (!isFinite(v)) {
        alert('운동 입력값이 올바르지 않습니다.');
        if (node) node.focus();
        return Promise.resolve();
      }
      payload[numFields[i][1]] = v;
    }
    var detailInput = el('lifeWorkoutDetail');
    payload.detail = detailInput ? detailInput.value.trim() : '';
    var btn = el('lifeWorkoutSave');
    if (btn) btn.disabled = true;
    return sendJson('POST', '/api/life-logs/workout', payload)
      .then(function (data) {
        if (!data) return;
        ['lifeWorkoutKind', 'lifeWorkoutMin', 'lifeWorkoutKm', 'lifeWorkoutKcal', 'lifeWorkoutDetail'].forEach(function (id) {
          var n = el(id);
          if (n) n.value = '';
        });
        return window.loadLifeLogs(day);
      })
      .catch(function (e) { alert('❌ 저장하지 못했습니다: ' + (e && e.message ? e.message : e)); })
      .then(function () { if (btn) btn.disabled = false; });
  };

  window.saveLifeDaily = function () {
    var day = state.day;
    if (!day) return Promise.resolve();
    var contentInput = el('lifeDailyContent');
    var content = contentInput ? contentInput.value.trim() : '';
    if (!content) {
      if (contentInput) contentInput.focus();
      return Promise.resolve();
    }
    var timeInput = el('lifeDailyTime');
    var categoryInput = el('lifeDailyCategory');
    var btn = el('lifeDailySave');
    if (btn) btn.disabled = true;
    return sendJson('POST', '/api/life-logs/daily', {
      day: day,
      content: content,
      logged_at: timeInput && timeInput.value ? timeInput.value : null,
      category: categoryInput && categoryInput.value ? categoryInput.value : 'general'
    })
      .then(function (data) {
        if (!data) return;
        if (contentInput) contentInput.value = '';
        return window.loadLifeLogs(day);
      })
      .catch(function (e) { alert('❌ 저장하지 못했습니다: ' + (e && e.message ? e.message : e)); })
      .then(function () { if (btn) btn.disabled = false; });
  };

  window.deleteLifeLog = function (type, id) {
    var segments = { daily: 'daily', weight: 'weight', workout: 'workout' };
    var segment = segments[type];
    if (!segment) return Promise.resolve();
    if (!confirm('이 기록을 삭제할까요?')) return Promise.resolve();
    return adminSend('/api/life-logs/' + segment + '/' + Number(id), { method: 'DELETE' })
      .then(function (r) {
        if (!r.resp.ok) {
          alert('❌ ' + ((r.data && r.data.error) || ('HTTP ' + r.resp.status)));
          return;
        }
        return window.loadLifeLogs(state.day);
      })
      .catch(function (e) { alert('❌ 삭제하지 못했습니다: ' + (e && e.message ? e.message : e)); });
  };

  // ---------------- Enter 로 저장 ----------------

  function bindEnter(id, fn) {
    var node = el(id);
    if (!node) return;
    node.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { e.preventDefault(); fn(); }
    });
  }
  bindEnter('lifeWeightKg', window.saveLifeWeight);
  bindEnter('lifeWeightMemo', window.saveLifeWeight);
  bindEnter('lifeWorkoutKind', window.saveLifeWorkout);
  bindEnter('lifeWorkoutDetail', window.saveLifeWorkout);
})();
