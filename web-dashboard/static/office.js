// Dashboard 탭의 3D 사무실.
// /api/office 가 알려주는 서비스 상태(working·sleeping·off)를 직원의 행동으로 보여줍니다.
//   off → working/sleeping  문으로 출근해서 자리에 앉음
//   working                 타자를 치고 작업 아이콘이 떠오름 (분석 중인 사진 · 포터가 받은 직전 사진이 있으면 생각 말풍선에 사진)
//   sleeping                책상에 엎드려 잠 (서버가 5분 뒤 off 로 바꿈)
//   working/sleeping → off  일어나서 문으로 퇴근
// /api/office 의 handoffs(포터 → 픽셀·스크리베)가 새로 생기면 포터 책상에서 대상 책상으로 패킷이 날아갑니다.
// 자리를 누르면 그 직원의 업무 보고 팝업이 뜹니다 (프로필 카드·지금 하는 일·마지막 활동·퇴근까지 남은 시간·사진 미리보기·최근 전달 내역).
// 포터 팝업에는 진행 중인 USB·Wi-Fi 전달 진행률(office-transfer)과 마친 최근 작업(office-recent-list)이 맨 위에 붙습니다.
// 팝업의 '부르기 (출근시키기)' 를 누르면 POST /api/office/call 로 직원을 부릅니다: 할 일이 있으면 시작하고, 없으면 와서 자다가 퇴근합니다.
// 화면을 처음 열 때는 이미 와 있는 직원을 걸어 들어오게 하지 않고 바로 자리에 둡니다.

const THREE_URL = 'https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.min.js';
const POLL_MS = 5000;        // 평상시 사무실 상태 확인 주기
const FAST_POLL_MS = 2000;   // USB 복사·Wi-Fi 수신처럼 포터가 전달 중일 때는 2초마다
const MOBILE_STAGE_WIDTH = 480;   // 캔버스 폭이 이 이하이면(모바일) 이름 말풍선을 작은 상태 점으로 간소화
const FRAME_MS = 1000 / 30;
const WALK_SPEED = 2.2;

const LOOKS = {
  crawler: { shirt: '#2563eb', hair: '#3f2a1d', skin: '#f2c9a5', style: 'cap', icons: ['📄', '📰', '🔗'] },
  pixel: { shirt: '#db2777', hair: '#1f2937', skin: '#f6d3b3', style: 'bun', icons: ['🖼️', '🏷️', '🔍'] },
  scout: { shirt: '#ea580c', hair: '#92400e', skin: '#e8b48a', style: 'short', icons: ['📁', '📷', '✅'] },
  reel: { shirt: '#7c3aed', hair: '#111827', skin: '#c98f64', style: 'long', icons: ['🎬', '🎞️'] },
  cloud: { shirt: '#0891b2', hair: '#e5e7eb', skin: '#f2c9a5', style: 'short', icons: ['☁️', '🔄'] },
  porter: { shirt: '#16a34a', hair: '#78350f', skin: '#dba57b', style: 'cap', icons: ['📱', '📦'] },
  echo: { shirt: '#ca8a04', hair: '#4c1d95', skin: '#f6d3b3', style: 'bun', icons: ['💬', '✉️'] },
  scribe: { shirt: '#be123c', hair: '#713f12', skin: '#e8b48a', style: 'long', icons: ['🎙️', '📝'] },
  face: { shirt: '#ec4899', hair: '#78350f', skin: '#f6d3b3', style: 'bun', icons: ['🙂', '👥', '🏷️'] },
  guard: { shirt: '#0f766e', hair: '#1f2937', skin: '#f2c9a5', style: 'short', icons: ['🛡️', '🚨', '🔒'] },
};
const FALLBACK_LOOK = { shirt: '#64748b', hair: '#111827', skin: '#f2c9a5', style: 'short', icons: ['⚙️'] };

// 문은 왼쪽 벽, 통로는 z = 0. 직원은 책상 뒤에 앉아 카메라 쪽을 봅니다.
const DOOR = { x: -7, z: 0 };
const COLUMNS = [-5.2, -2.6, 0, 2.6, 5.2];   // 5칸씩 한 줄 (0~4 = 첫째 줄, 5~9 = 둘째 줄)
const ROWS = [-2.1, 2.5];
const SEAT_BACK = 0.85;      // 책상 중심에서 의자까지

const stage = document.getElementById('officeStage');
const staffList = document.getElementById('officeStaff');
const attendance = document.getElementById('officeAttendance');
const summary = document.getElementById('officeSummary');
const toastBox = document.getElementById('officeToast');
const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');

let active = false;
let pollTimer = null;
let polling = false;
let pollAgain = false;       // 폴링 중에 들어온 즉시 갱신 요청 (팝업 열기 등)을 끝난 뒤 바로 처리
let scene3d = null;          // 만들어진 3D 장면 (실패하면 null 이고 목록만 보입니다)
let scenePromise = null;
let lastStaff = [];          // 마지막 /api/office 응답의 직원 상태 (업무 보고 팝업이 씁니다)
let lastHandoffs = [];       // 마지막 /api/office 응답의 최근 전달 기록
let reportKey = null;        // 지금 열린 업무 보고 팝업의 직원 키
let reportEl = null;         // 팝업 배경 요소
let lastReportHtml = '';     // 같은 내용으로 5초마다 다시 그리지 않기 위한 마지막 팝업 HTML

// ---------------------------------------------------------------- 상태 목록

const escapeHtml = (t) => String(t ?? '').replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);

function parseIso(value) {
  if (!value) return null;
  // 서버 스크립트가 date %z 로 남긴 '+0900' 형식도 브라우저가 읽게 '+09:00' 으로 맞춥니다
  const d = new Date(String(value).replace(/([+-]\d{2})(\d{2})$/, '$1:$2'));
  return isNaN(d.getTime()) ? null : d;
}

function whenText(iso) {
  const d = parseIso(iso);
  if (!d) return '';
  const time = d.toLocaleTimeString('ko-KR', { hour: '2-digit', minute: '2-digit', hour12: false });
  return d.toDateString() === new Date().toDateString() ? time : `${d.getMonth() + 1}/${d.getDate()} ${time}`;
}

function sizeText(bytes) {
  const n = Number(bytes) || 0;
  if (n >= 1024 * 1024 * 1024) return `${(n / 1024 / 1024 / 1024).toFixed(2)}GB`;
  if (n >= 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)}MB`;
  if (n >= 1024) return `${Math.round(n / 1024)}KB`;
  return `${n}B`;
}

function statusText(s) {
  // 보안관이 대기(알림·자동 차단 모두 꺼짐) 상태면 '퇴근'이 아니라 대기 문구를 그대로 보여 줍니다
  if (s.guard_status && s.guard_status.level === 'idle' && s.state === 'off') return s.detail || '대기';
  if (s.state === 'working') return `작업 중${s.detail ? ` · ${s.detail}` : ''}`;
  if (s.state === 'sleeping') return `취침 중 · ${Math.max(1, Math.ceil(s.leave_in / 60))}분 안에 일이 없으면 퇴근`;
  if (s.state === 'paused') return `일시 정지 · ${s.detail}`;
  if (s.detail) return `퇴근 · ${s.detail}`;
  return `퇴근${s.last_active ? ` · 마지막 작업 ${whenText(s.last_active)}` : ''}`;
}

function renderStaff(staff) {
  const activeEl = document.activeElement;
  const inList = Boolean(activeEl && staffList.contains(activeEl));
  const focused = activeEl?.dataset?.call && inList ? { attr: 'call', key: activeEl.dataset.call }
    : activeEl?.dataset?.report && inList ? { attr: 'report', key: activeEl.dataset.report } : null;   // 5초마다 다시 그려도 키보드 초점 유지 (출근 현황 칩의 초점은 renderAttendance 가 따로 유지)
  staffList.innerHTML = staff.map((s) => `<li title="${escapeHtml(statusText(s))}">
      <span class="office-dot ${escapeHtml(s.state)}${s.guard_status && s.guard_status.level === 'alert' ? ' alert' : ''}"></span>
      <span class="office-staff-info" role="button" tabindex="0" data-report="${escapeHtml(s.key)}" title="${escapeHtml(s.name)} 업무 보고 보기"><b>${escapeHtml(s.name)}</b> ${escapeHtml(s.role)}<span class="st">${escapeHtml(statusText(s))}</span></span>
      ${(s.state === 'working' || !window.dashboardAdminAuthenticated) ? '' : `<button type="button" data-call="${escapeHtml(s.key)}">부르기</button>`}</li>`).join('');
  if (focused) staffList.querySelector(`[data-${focused.attr}="${CSS.escape(focused.key)}"]`)?.focus();
  const n = (state) => staff.filter((s) => s.state === state).length;
  summary.textContent = `작업 ${n('working')} · 취침 ${n('sleeping')}${n('paused') ? ` · 정지 ${n('paused')}` : ''} · 퇴근 ${n('off')}`;
  renderAttendance(staff);
}

// 사무실 캔버스 바로 아래 컴팩트 출근 현황 바: `작업 중 N명` + 직원별 이름·상태 점.
// 모바일에서 말풍선을 펼치지 않아도 9명 전원의 출근/대기 상태를 한눈에 보고, 칩을 누르면 업무 보고 팝업이 열립니다.
function renderAttendance(staff) {
  if (!attendance) return;
  const focusedEl = document.activeElement;
  const focusedKey = focusedEl && focusedEl.dataset && focusedEl.dataset.report && attendance.contains(focusedEl)
    ? focusedEl.dataset.report : null;
  const working = staff.filter((s) => s.state === 'working').length;
  const summaryChip = `<span class="office-att-summary${working ? '' : ' idle'}" role="status" title="작업 중인 직원 ${working}명">`
    + `${working ? '<i class="office-att-live" aria-hidden="true"></i>' : ''}작업 중 ${working}명</span>`;
  attendance.innerHTML = summaryChip + staff.map((s) => {
    const stateLabel = REPORT_LABELS[s.state] || s.state;
    return `<button type="button" class="office-att-chip ${escapeHtml(s.state)}${s.guard_status && s.guard_status.level === 'alert' ? ' guard-alert' : ''}" data-report="${escapeHtml(s.key)}" `
      + `title="${escapeHtml(s.name)} · ${escapeHtml(statusText(s))}" `
      + `aria-label="${escapeHtml(s.name)} ${escapeHtml(stateLabel)} — 업무 보고 보기">`
      + `<span class="office-dot ${escapeHtml(s.state)}${s.guard_status && s.guard_status.level === 'alert' ? ' alert' : ''}"></span>${escapeHtml(s.name)}</button>`;
  }).join('');
  if (focusedKey) attendance.querySelector(`[data-report="${CSS.escape(focusedKey)}"]`)?.focus({ preventScroll: true });
}

function stageMessage(text) {
  stage.innerHTML = '';
  stage.appendChild(Object.assign(document.createElement('div'), { className: 'office-msg', textContent: text }));
}

// ---------------------------------------------------------------- 직원 부르기

let toastTimer = null;

function toast(text) {
  toastBox.textContent = text;
  toastBox.classList.add('on');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toastBox.classList.remove('on'), 5000);
}

const calling = new Set();

// 사무실 아래의 디스크 용량과 켜기/끄기 (버튼은 관리자에게만)
const storageList = document.getElementById('storageList');
const gb = (n) => (n >= 1e12 ? `${(n / 1e12).toFixed(2)}TB` : `${(n / 1e9).toFixed(1)}GB`);

let lastStorage = [];
let diskBusy = null;   // 켜거나 끄는 중인 디스크 이름
const DISK_STATES = { on: '켜짐', standby: '꺼짐 · 쓰면 켜짐', off: '분리됨', absent: '꽂혀 있지 않음', unset: '준비 안 됨' };
const DETACH_ACTIVE_STATES = new Set(['draining', 'unmounting']);
const DISK_ACTIONS = {
  on: ['켜기', ''],
  sleep: ['끄기', ''],
  detach: ['분리', '디스크를 분리합니다. 진행 중인 작업(사진 스캔·백업 등)은 새 일을 멈추고 하던 것만 마친 뒤 자동으로 분리됩니다. 최대 120초까지 기다리며, 대기 중에는 취소할 수 있습니다. 분리하면 다시 켜기를 누르거나 재부팅할 때까지 이 디스크의 사진 원본을 볼 수 없고 사진 업로드도 멈춥니다 (다시 켜면 이어서 받음). 분리할까요?'],
};

// 💾 디스크 안전 분리 상태 도우미 — 서버(/api/office storage.detach)가 알려 주는 draining/unmounting/failed/detached
function diskDetachOf(s) {
  const d = s && s.detach;
  return d && typeof d === 'object' ? d : null;
}

function diskDetachActive(s) {
  const d = diskDetachOf(s);
  return Boolean(d && DETACH_ACTIVE_STATES.has(d.state));
}

function detachBlockerText(d) {
  const blockers = Array.isArray(d && d.blockers) ? d.blockers.filter(Boolean) : [];
  return blockers.length ? `${blockers.join(', ')} 끝나는 중` : '진행 중인 작업 끝나는 중';
}

function detachActiveText(d) {
  if (!d) return '';
  const base = d.state === 'unmounting' ? '분리 준비 중 · 마운트 해제 중' : `분리 준비 중 · ${detachBlockerText(d)}`;
  const sec = d.remaining_seconds != null ? ` (${Math.max(0, Number(d.remaining_seconds) || 0)}초 남음)` : '';
  return base + sec;
}

function hasPendingDetach() {
  return (lastStorage || []).some((s) => diskDetachActive(s));
}

// 디스크 이름 옆에 붙는 매체 종류 배지 (SD · NVMe · SSD · HDD). 서버가 알려 주지 않으면 표시하지 않습니다.
function diskMediaBadge(kind, label) {
  if (!kind) return '';
  const cls = String(kind).toLowerCase().replace(/[^a-z0-9_-]/g, '');
  const title = label || kind;
  return `<span class="disk-media-badge ${cls}" title="${escapeHtml(title)}" aria-label="${escapeHtml(title)}">${escapeHtml(kind)}</span>`;
}

function diskButtons(s) {
  // Data(사진 매체)·백업 디스크(Backup · MyPassport) 모두 관리자에게는 켜기/끄기·분리 버튼을 보여 줍니다
  if (!window.dashboardAdminAuthenticated || s.state === 'absent' || s.state === 'unset') return '';
  if (diskDetachActive(s)) {
    // 분리 준비 중(작업이 끝나기를 기다리는 중 · 마운트 해제 중) — 취소 버튼만 보여 줍니다
    return `<span class="disk-buttons"><button type="button" class="disk-detach-cancel" data-disk-detach-cancel="${escapeHtml(s.name || '')}" data-label="${escapeHtml(s.label || s.name || '')}">취소</button></span>`;
  }
  if (diskBusy === s.name) return '<span class="disk-buttons">처리하는 중...</span>';
  // 끄기(sleep)는 회전 디스크(HDD: MyPassport·Toshiba 3TB)만 — Backup·Videos 같은 SSD 는 분리만 합니다
  const canSleep = Boolean(s.sleepable) && (Boolean(s.auto) || s.role === 'archive');
  const actions = { on: canSleep ? ['sleep', 'detach'] : ['detach'], standby: ['on', 'detach'], off: ['on'] }[s.state] || [];
  return `<span class="disk-buttons">${actions.map((a) =>
    `<button type="button" data-disk="${escapeHtml(s.name)}" data-label="${escapeHtml(s.label || s.name)}" data-action="${a}" ${diskBusy ? 'disabled' : ''}>${DISK_ACTIONS[a][0]}</button>`).join('')}</span>`;
}

// 백업 디스크(Backup · MyPassport) 분리 확인 문구 — 사진 원본 디스크가 아니라 사진 업로드는 멈추지 않습니다
const DISK_BACKUP_DETACH_QUESTION = '디스크를 분리합니다. 진행 중인 백업이 있으면 새 일을 멈추고 하던 것만 마친 뒤 자동으로 분리됩니다. 최대 120초까지 기다리며, 대기 중에는 취소할 수 있습니다. 분리하면 다시 켜기를 누르거나 재부팅할 때까지 이 디스크를 백업에 쓸 수 없습니다. 사진 업로드는 멈추지 않습니다. 분리할까요?';
// 동영상 보관 SSD(Videos)·3TB 백업 전용 HDD(Toshiba) 분리 확인 문구
const DISK_VIDEOS_DETACH_QUESTION = '동영상 보관 디스크를 분리합니다. 진행 중인 작업(동영상 변환·백업 등)이 있으면 새 일을 멈추고 하던 것만 마친 뒤 자동으로 분리됩니다. 최대 120초까지 기다리며, 대기 중에는 취소할 수 있습니다. 분리하면 다시 켜기를 누르거나 재부팅할 때까지 큰 동영상 원본을 볼 수 없습니다. 사진 업로드는 멈추지 않습니다. 분리할까요?';
const DISK_ARCHIVE_DETACH_QUESTION = '백업 전용 디스크를 분리합니다. 평소에는 절전 상태이며 백업할 때만 켜지는 3TB 디스크입니다. 진행 중인 백업이 있으면 새 일을 멈추고 하던 것만 마친 뒤 자동으로 분리됩니다. 최대 120초까지 기다리며, 대기 중에는 취소할 수 있습니다. 분리하면 다시 켜기를 누르거나 재부팅할 때까지 백업 대상으로 쓸 수 없습니다. 분리할까요?';

function diskQuestion(action, s) {
  if (action === 'detach' && s) {
    if (s.role === 'backup') return DISK_BACKUP_DETACH_QUESTION;
    if (s.role === 'videos') return DISK_VIDEOS_DETACH_QUESTION;
    if (s.role === 'archive') return DISK_ARCHIVE_DETACH_QUESTION;
  }
  return (DISK_ACTIONS[action] || ['', ''])[1] || '';
}

// 디스크 목록 아래의 사진 업로드 일시 중지 줄 (버튼은 관리자에게만). 디스크를 분리하지 않아 사진은 계속 볼 수 있습니다.
let lastUploads = null;
let uploadsBusy = false;

function uploadsRow() {
  const u = lastUploads;
  if (!u) return '';
  const active = [u.receiving ? `${u.receiving}개 받는 중` : '', u.usb_running ? 'USB 복사 중' : ''].filter(Boolean).join(' · ');
  const text = u.paused ? (active ? `${active} · 끝나면 멈춥니다` : '새 사진을 받지 않습니다') : active;
  const button = window.dashboardAdminAuthenticated
    ? `<span class="disk-buttons"><button type="button" data-uploads-pause="${u.paused ? '0' : '1'}" ${uploadsBusy ? 'disabled' : ''}>${u.paused ? '▶ 다시 받기' : '⏸ 업로드 일시 중지'}</button></span>` : '';
  return `<li><div class="storage-line"><b>사진 업로드 <small>${u.paused ? '일시 중지됨' : '받는 상태'}</small></b><span>${text}</span></div>${button}</li>`;
}

async function toggleUploads(paused) {
  if (uploadsBusy) return;
  uploadsBusy = true;
  renderStorage(lastStorage);
  try {
    const send = () => fetch('/api/uploads/pause', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ paused }),
    });
    let resp = await send();
    let data = await resp.json();
    if (resp.status === 403 && data.code === 'admin_required' && window.adminLogin) {
      if (!(await window.adminLogin(data.error))) throw new Error('관리자 로그인이 필요합니다.');
      resp = await send();
      data = await resp.json();
    }
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    lastUploads = data.uploads;
  } catch (e) {
    alert(`사진 업로드 ${paused ? '일시 중지' : '다시 받기'} 실패: ${e.message}`);
  } finally {
    uploadsBusy = false;
    lastReportHtml = '';
    renderStorage(lastStorage);
    poll();
  }
}

storageList.addEventListener('click', async (event) => {
  const pauseButton = event.target.closest('button[data-uploads-pause]');
  if (pauseButton) { toggleUploads(pauseButton.dataset.uploadsPause === '1'); return; }
  const cancelDetachButton = event.target.closest('button[data-disk-detach-cancel]');
  if (cancelDetachButton) { cancelDiskDetach(cancelDetachButton); return; }
  const trigger = event.target.closest('.disk-activity-trigger');
  if (trigger) {
    event.preventDefault();
    const triggerPath = trigger.dataset.diskPath;
    if (diskPop.pinned && diskPop.path === triggerPath) closeDiskPop(true);
    else openDiskPop(triggerPath, trigger.dataset.diskLabel, true, trigger);
    return;
  }
  const button = event.target.closest('button[data-disk]');
  if (!button || diskBusy) return;
  const { disk, action } = button.dataset;
  const shown = button.dataset.label || disk;
  const label = (DISK_ACTIONS[action] || ['', ''])[0];
  const target = (lastStorage || []).find((x) => x.name === disk);
  const question = diskQuestion(action, target);
  if (question && !confirm(`${shown}: ${question}`)) return;
  diskBusy = disk;
  renderStorage(lastStorage);
  try {
    const send = () => fetch('/api/disks', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name: disk, action }),
    });
    let resp = await send();
    let data = await resp.json();
    if (resp.status === 403 && data.code === 'admin_required' && window.adminLogin) {
      // 세션이 끝난 채 눌렀을 때: 로그인 창을 띄우고 성공하면 한 번 더 시도합니다
      if (!(await window.adminLogin(data.error))) throw new Error('관리자 로그인이 필요합니다.');
      resp = await send();
      data = await resp.json();
    }
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    lastStorage = lastStorage.map((s) => (s.name === disk
      ? { ...s, state: data.state, connected: data.state === 'on' || data.state === 'standby',
          ...(data.detach ? { detach: data.detach } : {}) } : s));
    if (resp.status === 202 || data.accepted) toast(`${shown}: 분리 준비를 시작했습니다 — 진행 중인 작업이 끝나면 자동으로 분리합니다`);
  } catch (e) {
    alert(`${shown} ${label} 실패: ${e.message}`);
  } finally {
    diskBusy = null;
    renderStorage(lastStorage);
    poll();
  }
});

async function cancelDiskDetach(btn) {
  const shown = btn.dataset.label || btn.dataset.diskDetachCancel || '';
  btn.disabled = true;
  try {
    const send = () => fetch('/api/disks/detach/cancel', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
    });
    let resp = await send();
    let data = await resp.json();
    if (resp.status === 403 && data.code === 'admin_required' && window.adminLogin) {
      if (!(await window.adminLogin(data.error))) throw new Error('관리자 로그인이 필요합니다.');
      resp = await send();
      data = await resp.json();
    }
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    toast(data.cancelling ? '분리 대기를 취소하는 중...' : `${shown}: 분리 대기를 취소했습니다 — 디스크를 그대로 둡니다`);
  } catch (e) {
    alert(`${shown} 분리 취소 실패: ${e.message}`);
  } finally {
    if (typeof poll === 'function') poll();
  }
}

function renderStorage(storage) {
  lastStorage = storage;
  storageList.innerHTML = storage.map((s) => {
    const usb = s.usb ? ` · USB ${s.usb.version}` : '';
    const usbTitle = s.usb ? ` title="현재 연결 속도 ${s.usb.mbps >= 1000 ? `${s.usb.mbps / 1000}Gbps` : `${s.usb.mbps}Mbps`}"` : '';
    const badge = diskMediaBadge(s.media_type, s.media_label);
    const d = diskDetachOf(s);
    const detachActive = diskDetachActive(s);
    // 분리 준비 중이면 상태 줄에 '분리 준비 중 · ○○ 끝나는 중 (Ns)' 을 보여 줍니다
    const stateLabel = detachActive ? escapeHtml(detachActiveText(d)) : escapeHtml(s.state_label || DISK_STATES[s.state] || '');
    const note = s.note ? ` · ${escapeHtml(s.note)}` : '';
    const name = `${escapeHtml(s.label || s.name)} ${badge ? `${badge} ` : ''}<small${usbTitle}>${stateLabel}${detachActive ? '' : escapeHtml(usb)}${note}</small>`;
    const attrs = diskLineAttrs(s);
    const detachFailed = d && d.state === 'failed' && (d.disk == null || d.disk === s.name);
    const detachNote = detachFailed
      ? `<div class="disk-detach-msg failed" role="alert">⚠ ${escapeHtml(d.error || '디스크를 분리하지 못했습니다')}${Array.isArray(d.blockers) && d.blockers.length ? ` — 남은 작업: ${escapeHtml(d.blockers.join(', '))}` : ''}</div>`
      : '';
    if (s.role === 'backup' && !s.configured) {
      return `<li><div${attrs}><b>${name}</b><span>디스크를 준비하면 설정(config.json의 photo_index.backup.path)에 경로를 적어 주세요</span></div></li>`;
    }
    if (!s.connected || !s.total) {
      return `<li><div${attrs}><b>${name}</b><span>${s.connected ? '용량은 켜지면 표시됩니다' : ''}</span></div>${detachActive ? `<div class="disk-detach-msg">${escapeHtml(detachActiveText(d))}</div>` : detachNote}${diskButtons(s)}</li>`;
    }
    const percent = Math.round((s.used / s.total) * 100);
    const level = percent >= 95 ? 'full' : percent >= 90 ? 'high' : '';
    return `<li>
      <div${attrs}><b>${name}</b><span><strong>${gb(s.free)}</strong> 남음 · ${gb(s.used)} / ${gb(s.total)} 사용 (${percent}%)</span></div>
      <div class="storage-bar ${level}" role="img" aria-label="${percent}% 사용"><i style="width:${percent}%"></i></div>${detachNote}${diskButtons(s)}</li>`;
  }).join('') || '<li class="home-empty">등록된 디스크가 없습니다.</li>';
  storageList.insertAdjacentHTML('beforeend', uploadsRow());
  if (typeof window !== 'undefined' && typeof window.onOfficeStorageRendered === 'function') window.onOfficeStorageRendered();
}

// 디스크 줄에 붙는 속성: 클릭·호버·포커스로 지금 하는 작업 팝오버를 엽니다 (관리자 전용 영역). path 가 없으면 일반 줄.
function diskLineAttrs(s) {
  if (!s || !s.path) return ' class="storage-line"';
  const label = s.label || s.name || s.path;
  return ` class="storage-line disk-activity-trigger" data-disk-path="${escapeHtml(s.path)}"`
    + ` data-disk-label="${escapeHtml(label)}" data-disk-name="${escapeHtml(s.name || '')}"`
    + ` tabindex="0" role="button" aria-haspopup="dialog" aria-expanded="false"`
    + ` aria-label="${escapeHtml(label)} 지금 하는 작업 보기"`
    + ` title="클릭하거나 마우스를 올리면 지금 하는 작업을 봅니다"`;
}

function formatDiskBps(bytes) {
  if (bytes === null || bytes === undefined || bytes === '') return '—';
  const n = Number(bytes);
  if (!isFinite(n) || n < 0) return '—';
  if (n >= 1024 * 1024 * 1024) return `${(n / 1024 / 1024 / 1024).toFixed(1)} GB/s`;
  if (n >= 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} MB/s`;
  if (n >= 1024) return `${(n / 1024).toFixed(0)} KB/s`;
  return `${Math.round(n)} B/s`;
}

// GET /api/disks/activity 응답을 팝오버 내용(HTML)으로 그립니다.
function diskActivityHtml(a) {
  const label = a.label || a.name || '';
  const status = a.status || 'idle';
  const statusLabel = a.status_label || (status === 'busy' ? '읽기·쓰기 중' : status === 'sleep' ? '절전' : '유휴');
  const badge = diskMediaBadge(a.media_type, a.media_label);
  const sleep = Boolean(a.sleeping) || status === 'sleep';
  const jobs = Array.isArray(a.jobs) ? a.jobs : [];
  const procs = Array.isArray(a.processes) ? a.processes : [];
  const jobHtml = jobs.length
    ? `<ul class="disk-act-list">${jobs.map((j) => `<li><b>${escapeHtml(j.label || j.key || '작업')}</b>${j.detail ? `<span>${escapeHtml(j.detail)}</span>` : ''}</li>`).join('')}</ul>`
    : '<p class="disk-act-none">진행 중인 작업 없음</p>';
  const procHtml = procs.length
    ? `<ul class="disk-act-procs">${procs.map((p) => `<li><b>${escapeHtml(p.role || p.name || '프로세스')}</b>`
      + `<span class="disk-act-proc-meta">${escapeHtml(p.name || '')}${p.pid ? ` · PID ${escapeHtml(p.pid)}` : ''} · 파일 ${escapeHtml(p.open_files ?? 0)}개</span>`
      + `${Array.isArray(p.examples) && p.examples.length ? `<code>${escapeHtml(p.examples.join(', '))}</code>` : ''}</li>`).join('')}</ul>`
    : '<p class="disk-act-none">디스크를 열어 둔 프로세스 없음</p>';
  const rate = sleep ? '' : (`<div class="disk-act-rate"><span>↓ ${formatDiskBps(a.read_bps)}</span>`
    + `<span>↑ ${formatDiskBps(a.write_bps)}</span><span>진행 중 I/O ${escapeHtml(a.in_flight ?? 0)}</span></div>`);
  const msg = sleep
    ? `<p class="disk-act-msg">${escapeHtml(a.message || '절전 / 미연결 — 깨우지 않음')}</p>`
    : (a.message ? `<p class="disk-act-msg">${escapeHtml(a.message)}</p>` : '');
  const sampled = a.sampled_at ? String(a.sampled_at).slice(11, 19) : '';
  return `
    <div class="disk-act-head">
      <b>${escapeHtml(label)}</b>${badge ? ` ${badge}` : ''}
      <span class="disk-act-status ${escapeHtml(status)}">${escapeHtml(statusLabel)}</span>
      <button type="button" class="disk-act-close" data-disk-activity-close="1" aria-label="닫기" title="닫기 (Esc)">✕</button>
    </div>
    ${rate}${msg}
    ${sleep ? '' : `<section class="disk-act-section"><h5>지금 하는 작업</h5>${jobHtml}</section>
    <section class="disk-act-section"><h5>디스크를 열어 둔 프로세스</h5>${procHtml}</section>`}
    <div class="disk-act-foot"><button type="button" data-disk-activity-refresh="1">🔄 새로고침</button>${sampled ? `<span>${escapeHtml(sampled)} 기준</span>` : ''}</div>`;
}

async function callStaff(key, name, afterLogin = false) {
  if (calling.has(key)) return;
  calling.add(key);
  if (!afterLogin) toast(`${name}에게 연락하는 중...`);
  let needLogin = false;
  try {
    const resp = await fetch('/api/office/call', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ key }),
    });
    const data = await resp.json();
    needLogin = (data.code === 'admin_required' || Boolean(data.admin_required)) && !afterLogin;
    if (!needLogin) toast(`${name}: ${data.error || data.message}`);
    if (resp.ok) poll();
  } catch (e) {
    toast(`${name}을(를) 부르지 못했습니다: ${e.message}`);
  } finally {
    calling.delete(key);
  }
  if (needLogin) {
    if (await window.adminLogin('직원을 불러 일을 시작하려면 관리자 로그인이 필요합니다.')) callStaff(key, name, true);
  }
}

// 일시 정지(pause)·퇴근(off): 하던 한 장을 마치고 멈춥니다. 다시 부르면 풀립니다.
async function holdStaff(key, mode) {
  const name = staffName(key);
  try {
    const send = () => fetch('/api/office/hold', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ key, mode }),
    });
    let resp = await send();
    let data = await resp.json();
    if (resp.status === 403 && data.code === 'admin_required' && window.adminLogin) {
      if (!(await window.adminLogin(data.error))) throw new Error('관리자 로그인이 필요합니다.');
      resp = await send();
      data = await resp.json();
    }
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    toast(`${name}: ${data.message}`);
  } catch (e) {
    toast(`${name}을(를) 멈추지 못했습니다: ${e.message}`);
  } finally {
    lastReportHtml = '';   // 실패해도 눌렀던 버튼을 다시 쓸 수 있게 그립니다
    poll();
  }
}

// ☁️ Cloud 백업 정지: 지금 실행 중인 백업(SD카드·Drive·PC 외장하드)에 안전 정지(SIGTERM)를 요청합니다.
async function stopCloud(target) {
  const labels = { all: '실행 중인 백업', disk_backup: 'SD카드 백업', drive_backup: 'Google Drive 백업', wsl_toshiba: 'PC 외장하드 백업' };
  const label = labels[target] || '백업';
  if (typeof window.confirm === 'function' && !window.confirm(`${label}을(를) 지금 정지할까요?\n진행 중인 복사는 중단됩니다.`)) {
    lastReportHtml = '';
    poll();
    return;
  }
  try {
    const send = () => fetch('/api/office/cloud/stop', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ target }),
    });
    let resp = await send();
    let data = await resp.json();
    if (resp.status === 403 && data.code === 'admin_required' && window.adminLogin) {
      if (!(await window.adminLogin(data.error))) throw new Error('관리자 로그인이 필요합니다.');
      resp = await send();
      data = await resp.json();
    }
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    toast(`Cloud: ${data.message}`);
  } catch (e) {
    toast(`백업을 정지하지 못했습니다: ${e.message}`);
  } finally {
    lastReportHtml = '';   // 실패해도 눌렀던 버튼을 다시 쓸 수 있게 그립니다
    poll();
  }
}

staffList.addEventListener('click', (ev) => {
  const btn = ev.target.closest('[data-call]');
  if (btn) { callStaff(btn.dataset.call, btn.closest('li').querySelector('b').textContent); return; }
  const info = ev.target.closest('[data-report]');
  if (info) openStaffReport(info.dataset.report);
});
staffList.addEventListener('keydown', (ev) => {
  if (ev.key !== 'Enter' && ev.key !== ' ') return;
  const info = ev.target.closest('[data-report]');
  if (info) { ev.preventDefault(); openStaffReport(info.dataset.report); }
});
if (attendance) {
  attendance.addEventListener('click', (ev) => {
    const chip = ev.target.closest('[data-report]');
    if (chip) openStaffReport(chip.dataset.report);
  });
}

// ---------------------------------------------------------------- 디스크 지금 하는 작업 팝오버
// 디스크 줄(.storage-line)에 호버·포커스하면 미리보기, 클릭하면 고정 열림(다시 클릭·바깥 클릭·Esc 로 닫음).
// 모바일(390px)에서는 탭하면 열리고 화면 안에 맞춰 그립니다. 열려 있는 동안 3초마다 실시간으로 갱신합니다.
const DISK_ACTIVITY_POLL_MS = 3000;
const diskPop = { path: null, label: '', pinned: false, data: null, loading: false, error: '', seq: 0 };
let diskPopEl = null;
let diskPopHideTimer = null;
let diskPopPollTimer = null;
let diskPopAnchor = null;

function ensureDiskPop() {
  if (diskPopEl) return diskPopEl;
  diskPopEl = document.createElement('div');
  diskPopEl.className = 'disk-activity-pop';
  diskPopEl.setAttribute('role', 'dialog');
  diskPopEl.setAttribute('aria-label', '디스크 지금 하는 작업');
  diskPopEl.hidden = true;
  diskPopEl.addEventListener('mouseenter', () => { clearTimeout(diskPopHideTimer); });
  diskPopEl.addEventListener('mouseleave', () => { if (!diskPop.pinned) scheduleDiskPopHide(180); });
  diskPopEl.addEventListener('click', (ev) => {
    if (ev.target.closest('[data-disk-activity-refresh]')) { ev.stopPropagation(); loadDiskActivity(diskPop.path, false); return; }
    if (ev.target.closest('[data-disk-activity-close]')) { closeDiskPop(true); }
  });
  document.body.appendChild(diskPopEl);
  return diskPopEl;
}

function diskTriggerFor(path) {
  if (!path || typeof CSS === 'undefined' || !CSS.escape) return null;
  try {
    return storageList.querySelector(`.disk-activity-trigger[data-disk-path="${CSS.escape(path)}"]`);
  } catch (e) {
    return null;
  }
}

function updateDiskPopAria() {
  storageList.querySelectorAll('.disk-activity-trigger').forEach((el) => {
    const open = Boolean(diskPopEl && !diskPopEl.hidden && diskPop.path === el.dataset.diskPath);
    el.setAttribute('aria-expanded', String(open));
  });
}

// 앵커(디스크 줄) 아래에 띄우고 화면 밖으로 넘치면 위로 올리거나 화면 안으로 맞춥니다.
function positionDiskPop() {
  const el = ensureDiskPop();
  const anchor = diskTriggerFor(diskPop.path) || diskPopAnchor;
  if (!anchor) return;
  const vw = window.innerWidth || document.documentElement.clientWidth || 390;
  const vh = window.innerHeight || document.documentElement.clientHeight || 640;
  const margin = 8;
  const width = vw <= 480 ? Math.max(240, vw - margin * 2) : Math.min(360, Math.max(260, vw - margin * 2));
  const rect = anchor.getBoundingClientRect();
  el.style.width = `${width}px`;
  el.style.maxHeight = `${Math.max(180, vh - margin * 2)}px`;
  const left = Math.min(Math.max(margin, rect.left), Math.max(margin, vw - width - margin));
  el.style.left = `${Math.round(left)}px`;
  el.style.top = '0px';
  const h = el.offsetHeight || 260;
  let top = rect.bottom + 6;
  if (top + h > vh - margin) {
    const above = rect.top - h - 6;
    top = above >= margin ? above : Math.max(margin, vh - h - margin);
  }
  el.style.top = `${Math.round(top)}px`;
}

function renderDiskPop() {
  const el = ensureDiskPop();
  if (!diskPop.path) return;
  if (diskPop.data) {
    el.innerHTML = diskActivityHtml(diskPop.data);
  } else if (diskPop.error) {
    el.innerHTML = `<div class="disk-act-head"><b>${escapeHtml(diskPop.label || '')}</b>`
      + `<span class="disk-act-status sleep">상태 없음</span>`
      + `<button type="button" class="disk-act-close" data-disk-activity-close="1" aria-label="닫기">✕</button></div>`
      + `<p class="disk-act-msg">${escapeHtml(diskPop.error)}</p>`
      + '<div class="disk-act-foot"><button type="button" data-disk-activity-refresh="1">🔄 새로고침</button></div>';
  } else {
    el.innerHTML = `<div class="disk-act-head"><b>${escapeHtml(diskPop.label || '')}</b></div>`
      + '<p class="disk-act-msg">지금 상태를 읽는 중...</p>';
  }
  el.hidden = false;
}

function startDiskPopPoll(path) {
  clearInterval(diskPopPollTimer);
  diskPopPollTimer = setInterval(() => {
    if (!diskPopEl || diskPopEl.hidden || document.hidden || diskPop.path !== path) return;
    loadDiskActivity(path, true);
  }, DISK_ACTIVITY_POLL_MS);
}

function stopDiskPopPoll() {
  clearInterval(diskPopPollTimer);
  diskPopPollTimer = null;
}

function scheduleDiskPopHide(ms) {
  clearTimeout(diskPopHideTimer);
  diskPopHideTimer = setTimeout(() => { if (!diskPop.pinned) closeDiskPop(false); }, ms);
}

function openDiskPop(path, label, pinned, anchorEl) {
  if (!path) return;
  clearTimeout(diskPopHideTimer);
  ensureDiskPop();
  const same = diskPop.path === path;
  diskPop.path = path;
  diskPop.label = label || '';
  if (pinned) diskPop.pinned = true;
  else if (!same) diskPop.pinned = false;
  if (anchorEl) diskPopAnchor = anchorEl;
  if (!same) { diskPop.data = null; diskPop.error = ''; diskPop.loading = false; }
  diskPopEl.hidden = false;
  renderDiskPop();
  positionDiskPop();
  updateDiskPopAria();
  if (!same || !diskPop.data) loadDiskActivity(path, true);
  startDiskPopPoll(path);
}

function closeDiskPop(force) {
  if (diskPop.pinned && !force) return;
  clearTimeout(diskPopHideTimer);
  stopDiskPopPoll();
  diskPop.path = null;
  diskPop.pinned = false;
  diskPop.data = null;
  diskPop.error = '';
  diskPop.loading = false;
  diskPop.seq += 1;
  if (diskPopEl) diskPopEl.hidden = true;
  updateDiskPopAria();
}

async function loadDiskActivity(path, silent) {
  if (!path) return;
  if (!silent) { diskPop.loading = true; diskPop.error = ''; }
  const seq = ++diskPop.seq;
  try {
    const resp = await fetch(`/api/disks/activity?path=${encodeURIComponent(path)}`, { cache: 'no-store' });
    const data = await resp.json().catch(() => ({}));
    if (seq !== diskPop.seq || diskPop.path !== path) return;
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    diskPop.data = data;
    diskPop.error = '';
    diskPop.loading = false;
    renderDiskPop();
    positionDiskPop();
  } catch (e) {
    if (seq !== diskPop.seq || diskPop.path !== path) return;
    diskPop.loading = false;
    if (!diskPop.data) diskPop.error = e.message || '상태를 불러오지 못했습니다';
    renderDiskPop();
    positionDiskPop();
  }
}

function diskTriggerFrom(ev) {
  return ev.target && ev.target.closest ? ev.target.closest('.disk-activity-trigger') : null;
}

storageList.addEventListener('mouseover', (ev) => {
  const trigger = diskTriggerFrom(ev);
  if (!trigger || diskPop.pinned) return;
  const p = trigger.dataset.diskPath;
  if (diskPop.path === p && diskPopEl && !diskPopEl.hidden) return;
  openDiskPop(p, trigger.dataset.diskLabel, false, trigger);
});
storageList.addEventListener('mouseout', (ev) => {
  const trigger = diskTriggerFrom(ev);
  if (!trigger || diskPop.pinned || diskPop.path !== trigger.dataset.diskPath) return;
  if (ev.relatedTarget && diskPopEl && diskPopEl.contains(ev.relatedTarget)) return;
  scheduleDiskPopHide(220);
});
storageList.addEventListener('focusin', (ev) => {
  const trigger = diskTriggerFrom(ev);
  if (trigger && !diskPop.pinned) openDiskPop(trigger.dataset.diskPath, trigger.dataset.diskLabel, false, trigger);
});
storageList.addEventListener('focusout', (ev) => {
  const trigger = diskTriggerFrom(ev);
  if (!trigger || diskPop.pinned || diskPop.path !== trigger.dataset.diskPath) return;
  if (ev.relatedTarget && diskPopEl && diskPopEl.contains(ev.relatedTarget)) return;
  scheduleDiskPopHide(220);
});
storageList.addEventListener('keydown', (ev) => {
  const trigger = diskTriggerFrom(ev);
  if (!trigger) return;
  if (ev.key === 'Enter' || ev.key === ' ') {
    ev.preventDefault();
    const triggerPath = trigger.dataset.diskPath;
    if (diskPop.pinned && diskPop.path === triggerPath) closeDiskPop(true);
    else openDiskPop(triggerPath, trigger.dataset.diskLabel, true, trigger);
  } else if (ev.key === 'Escape' && diskPop.path) {
    ev.preventDefault();
    closeDiskPop(true);
  }
});

document.addEventListener('click', (ev) => {
  if (!diskPop.path || !diskPopEl || diskPopEl.hidden) return;
  if (ev.target.closest && (ev.target.closest('.disk-activity-trigger') || diskPopEl.contains(ev.target))) return;
  closeDiskPop(true);
});
document.addEventListener('keydown', (ev) => {
  if (ev.key === 'Escape' && diskPop.path) { ev.preventDefault(); closeDiskPop(true); }
});
window.addEventListener('resize', () => { if (diskPopEl && !diskPopEl.hidden) positionDiskPop(); });
window.addEventListener('scroll', () => { if (diskPopEl && !diskPopEl.hidden) positionDiskPop(); }, true);
window.onOfficeStorageRendered = function () {
  if (!diskPop.path) return;
  updateDiskPopAria();
  if (diskPopEl && !diskPopEl.hidden) positionDiskPop();
};

// ---------------------------------------------------------------- 업무 보고 팝업
// 직원(3D 책상·목록 이름)을 누르면 바로 부르지 않고, 지금 하고 있는 일을 보고하는 팝업을 띄웁니다.
// 팝업의 '부르기 (출근시키기)' 를 눌러야 POST /api/office/call 이 나갑니다 (관리자가 아니면 로그인 창).
const CALLABLE = ['crawler', 'pixel', 'scout', 'reel', 'cloud', 'scribe', 'face'];   // 퇴근·취침 중일 때 불러 출근시킬 수 있는 직원
const REPORT_LABELS = { working: '작업 중', sleeping: '취침', paused: '일시 정지', off: '퇴근' };
const REPORT_WHY_NOT = {
  working: '지금 작업 중이라 부를 필요가 없습니다.',
  porter: '아이폰 앱에서 사진을 보내면 일을 시작합니다. 직접 부를 수는 없습니다.',
  echo: '텔레그램으로 말을 걸면 일을 시작합니다. 직접 부를 수는 없습니다.',
  guard: '보안관은 외부 접속을 자동으로 감시합니다. 설정 → 🌐 외부 접속 알림에서 바꿀 수 있습니다.',
};

const REPORT_STYLE = `
.office-report-backdrop { position: fixed; inset: 0; z-index: 1450; display: flex; align-items: center; justify-content: center;
  padding: 16px; background: rgba(15,23,42,0.6); -webkit-backdrop-filter: blur(2px); backdrop-filter: blur(2px); }
.office-report-backdrop[hidden] { display: none; }
.office-report { position: relative; width: min(440px, 100%); max-height: calc(100vh - 32px); max-height: calc(100dvh - 32px); overflow-y: auto; overflow-x: hidden;
  box-sizing: border-box; background: #fff; color: #0f172a; border-radius: 16px; box-shadow: 0 24px 60px rgba(15,23,42,0.35);
  padding: 20px 20px 16px; font-family: inherit; text-align: left; line-height: 1.45; }
.office-report *, .office-report *::before, .office-report *::after { box-sizing: border-box; }
.office-report-close { position: absolute; top: 10px; right: 10px; width: 32px; height: 32px; padding: 0; border-radius: 50%;
  border: 1px solid #e2e8f0; background: #f8fafc; color: #334155; font-size: 14px; line-height: 1; cursor: pointer; z-index: 1; }
.office-report-close:hover { background: #e2e8f0; opacity: 1; }
.office-report-head { display: flex; align-items: center; gap: 12px; padding-right: 36px; }
.office-report-avatar { flex: none; width: 46px; height: 46px; border-radius: 50%; display: flex; align-items: center; justify-content: center;
  color: #fff; font-weight: 700; font-size: 18px; box-shadow: inset 0 -3px 0 rgba(0,0,0,0.15); }
.office-report-title { margin: 0; font-size: 18px; font-weight: 700; line-height: 1.25; }
.office-report-title small { margin-left: 6px; font-size: 12px; font-weight: 500; color: #64748b; }
.office-report-badge { display: inline-flex; align-items: center; gap: 5px; margin-top: 4px; padding: 2px 9px; border-radius: 999px; font-size: 11px; font-weight: 700; white-space: nowrap; }
.office-report-badge::before { content: ''; width: 7px; height: 7px; border-radius: 50%; background: currentColor; }
.office-report-badge.working { background: #dcfce7; color: #166534; }
.office-report-badge.sleeping { background: #fef3c7; color: #92400e; }
.office-report-badge.paused { background: #fef3c7; color: #92400e; }
.office-report-badge.off { background: #e2e8f0; color: #475569; }
.office-profile { position: relative; overflow: hidden; margin: 0 0 4px; padding: 15px 14px 13px; border-radius: 14px;
  background: #f8fafc; border: 1px solid #e2e8f0; }
.office-profile::before { content: ''; position: absolute; top: 0; left: 0; right: 0; height: 4px; background: var(--office-accent, #64748b); }
.office-profile-top { display: flex; align-items: flex-start; gap: 12px; min-width: 0; padding-right: 26px; }
.office-profile-avatar { width: 52px; height: 52px; font-size: 25px; font-weight: 400; box-shadow: 0 4px 10px rgba(15,23,42,0.18); }
.office-profile-id { flex: 1 1 0; min-width: 0; }
.office-profile-id .office-report-title { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 6px; }
.office-profile-role { display: inline-flex; align-items: center; padding: 2px 8px; border-radius: 999px; background: var(--office-accent, #475569);
  color: #fff; font-size: 11px; font-weight: 700; line-height: 1.4; }
.office-profile-sub { margin: 3px 0 0; font-size: 12px; color: #64748b; line-height: 1.4; overflow-wrap: anywhere; }
.office-profile-sub b { font-weight: 600; color: #475569; }
.office-profile .office-report-badge { margin-top: 6px; }
.office-profile-bio { margin: 10px 0 0; padding: 1px 0 1px 10px; border-left: 3px solid var(--office-accent, #94a3b8);
  font-size: 13px; color: #334155; line-height: 1.5; word-break: keep-all; overflow-wrap: anywhere; }
.office-profile-skills { list-style: none; margin: 10px 0 0; padding: 0; display: flex; flex-wrap: wrap; gap: 6px; }
.office-profile-skills li { padding: 3px 9px; border-radius: 999px; background: #fff; border: 1px solid #e2e8f0;
  font-size: 11px; font-weight: 600; color: #475569; white-space: nowrap; }
.office-report-section { margin-top: 14px; }
.office-report-label { margin: 0 0 5px; font-size: 11px; font-weight: 700; color: #64748b; }
.office-cloud-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin: 0 0 5px; }
.office-cloud-head .office-report-label { margin: 0; }
.office-cloud-stop { flex: none; padding: 4px 10px; border-radius: 8px; border: 1px solid #fca5a5; background: #fef2f2; color: #b91c1c;
  font-size: 12px; font-weight: 700; line-height: 1.4; cursor: pointer; }
.office-cloud-stop:hover { background: #fee2e2; opacity: 1; }
.office-cloud-stop:disabled { opacity: 0.5; cursor: default; }
.office-cloud-stop-all { margin: 0 0 8px; display: flex; justify-content: flex-end; }
.office-report-doing { margin: 0; padding: 10px 12px; background: #f1f5f9; border-radius: 10px; font-size: 14px; font-weight: 600; line-height: 1.45; word-break: break-word; }
.office-report-meta { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin: 10px 0 0; }
.office-report-meta div { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 8px 10px; min-width: 0; }
.office-report-meta dt { margin: 0 0 2px; font-size: 11px; color: #64748b; }
.office-report-meta dd { margin: 0; font-size: 13px; font-weight: 600; color: #1e293b; word-break: break-word; }
.office-report-photo { margin: 10px 0 0; display: flex; align-items: center; gap: 10px; min-width: 0; }
.office-report-photo img { width: 76px; height: 76px; object-fit: cover; border-radius: 10px; border: 1px solid #e2e8f0; background: #f1f5f9; flex: none; }
.office-report-photo figcaption { font-size: 12px; color: #475569; min-width: 0; }
.office-transfer-list { list-style: none; margin: 0 0 8px; padding: 0; display: grid; gap: 8px; }
.office-transfer { border: 1px solid #bfdbfe; border-radius: 12px; padding: 10px 12px; background: #f8fbff; min-width: 0; }
.office-transfer.wifi { border-color: #bbf7d0; background: #f7fef9; }
.office-transfer-top { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 8px; min-width: 0; }
.office-transfer-badge { flex: none; display: inline-flex; align-items: center; gap: 5px; padding: 2px 8px; border-radius: 999px;
  background: #2563eb; color: #fff; font-size: 10px; font-weight: 700; line-height: 1.5; letter-spacing: 0.02em; }
.office-transfer.wifi .office-transfer-badge { background: #16a34a; }
.office-pulse { width: 6px; height: 6px; border-radius: 50%; background: #fff; animation: officePulse 1.2s ease-in-out infinite; }
@keyframes officePulse { 0%, 100% { opacity: 1; transform: scale(1); } 50% { opacity: 0.35; transform: scale(0.65); } }
.office-transfer-title { flex: 1 1 150px; min-width: 0; font-size: 13px; font-weight: 700; color: #0f172a; overflow-wrap: anywhere; }
.office-transfer-pct { margin-left: auto; font-size: 13px; font-weight: 800; color: #1d4ed8; font-variant-numeric: tabular-nums; }
.office-transfer.wifi .office-transfer-pct { color: #15803d; }
.office-transfer-bar { position: relative; height: 8px; margin-top: 8px; border-radius: 999px; background: #dbeafe; overflow: hidden; }
.office-transfer.wifi .office-transfer-bar { background: #dcfce7; }
.office-transfer-bar i { display: block; height: 100%; border-radius: inherit; background: linear-gradient(90deg, #60a5fa, #2563eb); transition: width 0.6s ease; }
.office-transfer.wifi .office-transfer-bar i { background: linear-gradient(90deg, #4ade80, #16a34a); }
.office-transfer-bar.indeterminate i { width: 40%; animation: officeIndeterminate 1.4s ease-in-out infinite; }
@keyframes officeIndeterminate { 0% { transform: translateX(-110%); } 100% { transform: translateX(260%); } }
.office-transfer-sub { margin-top: 6px; display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 6px; font-size: 12px; color: #475569; min-width: 0; }
.office-transfer-count { flex: none; font-weight: 700; color: #1e293b; font-variant-numeric: tabular-nums; }
.office-transfer-file { flex: 1 1 120px; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #64748b;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11px; }
.office-report-handoffs { list-style: none; margin: 0; padding: 0; display: grid; gap: 6px; }
.office-report-handoffs li { display: flex; align-items: center; gap: 8px; padding: 7px 10px; border: 1px solid #e2e8f0; border-radius: 10px; font-size: 12px; color: #334155; min-width: 0; }
.office-report-handoffs img { width: 32px; height: 32px; object-fit: cover; border-radius: 6px; flex: none; background: #f1f5f9; }
.office-report-handoffs .at { margin-left: auto; color: #64748b; white-space: nowrap; font-size: 11px; }
.office-recent-list { margin-top: 2px; }
.office-recent-icon { width: 32px; height: 32px; border-radius: 6px; flex: none; display: flex; align-items: center; justify-content: center; background: #f1f5f9; font-size: 15px; }
.office-recent-text { flex: 1 1 0; min-width: 0; display: flex; flex-direction: column; line-height: 1.35; }
.office-recent-text b { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.office-recent-text small { font-size: 11px; color: #64748b; }
.office-report-empty { margin: 0; font-size: 12px; color: #94a3b8; }
.office-face-stats { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; margin: 0; }
.office-face-stats div { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 8px 10px; min-width: 0; text-align: center; }
.office-face-stats dt { margin: 0 0 2px; font-size: 11px; color: #64748b; }
.office-face-stats dd { margin: 0; font-size: 15px; font-weight: 700; color: #1e293b; font-variant-numeric: tabular-nums; word-break: break-word; }
.office-face-scanline { margin: 8px 0 0; font-size: 12px; color: #475569; line-height: 1.45; word-break: keep-all; overflow-wrap: anywhere; }
.office-face-scanline.running { color: #9d174d; font-weight: 600; }
.office-face-workers { margin: 6px 0 0; font-size: 12px; color: #475569; font-variant-numeric: tabular-nums; word-break: keep-all; }
.office-guard-line { margin: 0 0 8px; }
.office-guard-badge { display: inline-flex; align-items: center; gap: 5px; padding: 3px 10px; border-radius: 999px; font-size: 12px; font-weight: 800; }
.office-guard-badge::before { content: ''; width: 7px; height: 7px; border-radius: 50%; background: currentColor; }
.office-guard-badge.alert { background: #fee2e2; color: #b91c1c; }
.office-guard-badge.watching { background: #dcfce7; color: #166534; }
.office-guard-badge.idle { background: #e2e8f0; color: #475569; }
.office-guard-sub { margin: 8px 0 0; font-size: 12px; color: #475569; line-height: 1.45; word-break: keep-all; }
.office-guard-admin { margin-top: 12px; }
.office-guard-bans { list-style: none; margin: 0; padding: 0; display: grid; gap: 6px; }
.office-guard-ban { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 8px; padding: 7px 9px; border: 1px solid #e2e8f0; border-radius: 8px; background: #f8fafc; font-size: 12px; }
.office-guard-ip { font-weight: 700; color: #0f172a; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.office-guard-tag { padding: 1px 7px; border-radius: 999px; font-size: 10px; font-weight: 700; }
.office-guard-tag.auto { background: #fee2e2; color: #b91c1c; }
.office-guard-tag.manual { background: #e0e7ff; color: #3730a3; }
.office-guard-tag.event { background: #fef3c7; color: #92400e; }
.office-guard-reason { flex: 1 1 100px; min-width: 0; color: #334155; overflow-wrap: anywhere; }
.office-guard-meta { color: #64748b; white-space: nowrap; }
.office-face-bar { position: relative; height: 8px; margin-top: 6px; border-radius: 999px; background: #fce7f3; overflow: hidden; }
.office-face-bar i { display: block; height: 100%; border-radius: inherit; background: linear-gradient(90deg, #f472b6, #ec4899); transition: width 0.6s ease; }
.office-face-bar.indeterminate i { width: 40%; animation: officeIndeterminate 1.4s ease-in-out infinite; }
.office-face-overall { margin-top: 10px; padding: 10px 12px; border: 1px solid #e2e8f0; border-radius: 10px; background: #f8fafc; }
.office-face-overall-head { display: flex; align-items: baseline; flex-wrap: wrap; gap: 2px 6px; font-size: 12px; color: #334155; }
.office-face-overall-title { font-weight: 700; color: #9d174d; }
.office-face-overall-count { font-weight: 600; font-variant-numeric: tabular-nums; }
.office-face-overall-pct { margin-left: auto; font-size: 15px; font-weight: 800; color: #9d174d; font-variant-numeric: tabular-nums; }
.office-face-overall-sub { margin: 6px 0 0; font-size: 12px; color: #475569; line-height: 1.45; word-break: keep-all; overflow-wrap: anywhere; }
.office-face-overall-sub .office-face-done { color: #15803d; font-weight: 700; }
.office-face-batch-tag { display: inline-block; margin-right: 5px; padding: 1px 6px; border-radius: 999px; background: #fce7f3; color: #9d174d; font-size: 10px; font-weight: 700; line-height: 1.5; vertical-align: 1px; }
.office-report-foot .office-face-link { flex: 1 1 100%; border-color: #f9a8d4; background: #fdf2f8; color: #9d174d; }
.office-report-foot .office-guard-link { flex: 1 1 100%; border-color: #99f6e4; background: #f0fdfa; color: #0f766e; }
.office-report-foot { margin-top: 16px; display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.office-report-hint { flex: 1 1 100%; margin: 0; font-size: 12px; color: #64748b; }
.office-report-foot button { flex: 1 1 auto; min-width: 0; padding: 10px 14px; border-radius: 10px; font-size: 14px; font-weight: 700; cursor: pointer; border: 1px solid #cbd5e1; background: #fff; color: #334155; }
.office-report-foot .office-report-call { flex: 2 1 170px; border-color: #2563eb; background: #2563eb; color: #fff; }
.office-report-foot .office-report-call:hover { background: #1d4ed8; opacity: 1; }
.office-report-foot .office-report-call:disabled { opacity: 0.6; cursor: default; }
@media (prefers-reduced-motion: reduce) {
  .office-pulse, .office-transfer-bar.indeterminate i { animation: none; }
  .office-transfer-bar.indeterminate i { width: 100%; opacity: 0.55; }
  .office-transfer-bar i { transition: none; }
}
@media (max-width: 600px) {
  .office-report-backdrop { padding: 12px; }
  .office-report { width: 100%; padding: 18px 15px 14px; }
  .office-profile { padding: 14px 12px 12px; }
  .office-profile-top { padding-right: 30px; gap: 10px; }
  .office-profile-avatar { width: 46px; height: 46px; font-size: 22px; }
  .office-profile-skills li { white-space: normal; }
  .office-report-foot button { min-height: 44px; }
}
@media (max-width: 480px) {
  .office-report-backdrop { padding: 10px; align-items: flex-end; }
  .office-report { padding: 16px 14px 14px; max-height: calc(100vh - 20px); max-height: calc(100dvh - 20px); }
  .office-report-title { font-size: 16px; }
  .office-report-doing { font-size: 13px; }
  .office-transfer-title { flex-basis: 100%; order: 3; }
  .office-transfer-pct { order: 2; }
}
`;

function ensureReportStyle() {
  if (document.getElementById('officeReportStyle')) return;
  const style = document.createElement('style');
  style.id = 'officeReportStyle';
  style.textContent = REPORT_STYLE;
  document.head.appendChild(style);
}

function relatedHandoffs(key) {   // 이 직원과 관련된 최신 1~3건 (최신이 위)
  return (lastHandoffs || [])
    .filter((h) => h && (h.from === key || (Array.isArray(h.to) && h.to.includes(key))))
    .slice(-3).reverse();
}

function staffName(key) {
  return (lastStaff.find((s) => s.key === key) || {}).name || key;
}

// 직원 프로필 카드 (서버가 내려준 profile, 없으면 기존 정보로 대신합니다)
function profileOf(s) {
  const look = LOOKS[s.key] || FALLBACK_LOOK;
  const p = s.profile || {};
  return {
    avatar: p.avatar || (s.name || '?').slice(0, 1),
    role: p.role || s.role || '',
    dept: p.dept || s.role || '',
    bio: p.bio || '',
    hours: p.hours || '',
    skills: Array.isArray(p.skills) ? p.skills : [],
    color: p.color || look.shirt,
  };
}

// 포터 작업 목록: 진행 중인 전달(USB·Wi-Fi) 한 줄. percent 가 없으면 불확정(indeterminate) 막대로 보여 줍니다.
function transferRow(t) {
  const percent = typeof t.percent === 'number' ? Math.max(0, Math.min(100, Math.round(t.percent))) : null;
  const known = percent !== null && (t.kind === 'wifi' || Number(t.total) > 0);
  const now = Date.now() / 1000;   // 5초마다 다시 그려도 진행 바·점멸의 박자가 이어지도록 음수 지연으로 시작 위치를 맞춥니다
  const bar = known
    ? `<div class="office-transfer-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent}" aria-label="${escapeHtml(t.label)} ${percent}%"><i style="width:${percent}%"></i></div>`
    : `<div class="office-transfer-bar indeterminate" role="progressbar" aria-label="${escapeHtml(t.label)} 진행 중"><i style="animation-delay:-${(now % 1.4).toFixed(2)}s"></i></div>`;
  const parts = [];
  if (t.kind === 'wifi') {
    parts.push(`<span class="office-transfer-count">${Number(t.count) || 0}개 수신 중</span>`);
    if (Number(t.size_bytes) > 0) parts.push(`<span>${escapeHtml(sizeText(t.received_bytes))} / ${escapeHtml(sizeText(t.size_bytes))}</span>`);
    if (t.current_file) parts.push(`<span class="office-transfer-file" title="${escapeHtml(t.current_file)}">${escapeHtml(t.current_file)}</span>`);
  } else {
    const total = Number(t.total) || 0;
    const done = Number(t.done) || (Number(t.copied) || 0) + (Number(t.skipped) || 0) + (Number(t.failed) || 0);
    if (total > 0) parts.push(`<span class="office-transfer-count">${done}/${total}장</span>`);
    else if (done > 0) parts.push(`<span class="office-transfer-count">${done}장 처리</span>`);
    if (Number(t.skipped) > 0) parts.push(`<span>건너뜀 ${Number(t.skipped)}</span>`);
    if (Number(t.failed) > 0) parts.push(`<span>실패 ${Number(t.failed)}</span>`);
    if (t.state === 'indexing') parts.push('<span>새 파일을 사진 목록에 반영하는 중</span>');
    else if (t.state === 'mounting') parts.push('<span>아이폰을 연결하는 중</span>');
    if (t.current_file) parts.push(`<span class="office-transfer-file" title="${escapeHtml(t.current_file)}">${escapeHtml(t.current_file)}</span>`);
  }
  if (!parts.length) parts.push('<span>진행 중</span>');
  return `<li class="office-transfer ${escapeHtml(t.kind || '')}">
    <div class="office-transfer-top">
      <span class="office-transfer-badge"><i class="office-pulse" style="animation-delay:-${(now % 1.2).toFixed(2)}s"></i>진행 중</span>
      <strong class="office-transfer-title">${escapeHtml(t.label || '전달 중')}</strong>
      ${known ? `<span class="office-transfer-pct">${percent}%</span>` : ''}
    </div>
    ${bar}
    <div class="office-transfer-sub">${parts.join('')}</div>
  </li>`;
}

// 포터 작업 목록: 마친 최근 전달 한 줄 (파일 이름·시각, 사진이 있으면 작은 미리보기)
function recentRow(r) {
  const icon = r.kind === 'usb' ? '🔌' : (r.media_type === 'video' ? '🎬' : '🖼️');
  const thumb = r.photo_id
    ? `<img src="/api/photos/${encodeURIComponent(r.photo_id)}/image?size=s" alt="" onerror="this.remove()">`
    : `<span class="office-recent-icon" aria-hidden="true">${icon}</span>`;
  const title = r.kind === 'usb'
    ? `${r.label || 'USB 복사 완료'}${Number(r.copied) > 0 ? ` · ${Number(r.copied)}장` : ''}`
    : (r.file_name || r.label || '사진');
  const meta = r.kind === 'usb' ? 'USB 자동 복사' : `앱 업로드${r.saved === false ? ' · 중복' : ''}`;
  return `<li>${thumb}<span class="office-recent-text"><b>${escapeHtml(title)}</b><small>${escapeHtml(meta)}</small></span><span class="at">${escapeHtml(whenText(r.uploaded_at || r.at) || '')}</span></li>`;
}

// 포터 팝업 맨 위 작업 목록: 지금 전달 중인 진행률 다음에 최근에 마친 전달을 붙입니다.
function porterWorkHtml(s) {
  const transfers = Array.isArray(s.transfers) ? s.transfers : [];
  const recent = Array.isArray(s.recent) ? s.recent : [];
  const live = transfers.length ? `<ul class="office-transfer-list">${transfers.map(transferRow).join('')}</ul>` : '';
  const done = recent.length ? `<ul class="office-report-handoffs office-recent-list">${recent.map(recentRow).join('')}</ul>` : '';
  const empty = !transfers.length && !recent.length ? '<p class="office-report-empty">지금 전달 중인 작업이나 최근에 받은 기록이 없습니다.</p>' : '';
  return `<section class="office-report-section">
      <h4 class="office-report-label">진행 중 · 최근 작업</h4>
      ${empty}${live}${done}
    </section>`;
}

// ETA(초) → '약 3시간 50분 남음' / '약 20분 남음' / '곧 완료'
function faceEtaText(seconds) {
  if (seconds === null || seconds === undefined) return '';
  const sec = Number(seconds);
  if (!Number.isFinite(sec) || sec < 0) return '';
  if (sec < 60) return '곧 완료';
  const minutes = Math.max(1, Math.round(sec / 60));
  if (minutes < 60) return `약 ${minutes}분 남음`;
  const hours = Math.floor(minutes / 60);
  const restMin = minutes % 60;
  if (hours >= 24) {
    const days = Math.floor(hours / 24);
    const restHours = hours % 24;
    return restHours ? `약 ${days}일 ${restHours}시간 남음` : `약 ${days}일 남음`;
  }
  return restMin ? `약 ${hours}시간 ${restMin}분 남음` : `약 ${hours}시간 남음`;
}

// 페이스 팝업: 얼굴·그룹 현황 숫자, 전체 스캔 진행률(완료·남은 장수·ETA), 지금 도는 이번 배치 진행률
function faceWorkHtml(s) {
  const st = s.face_stats || {};
  const scan = s.face_scan || {};
  const prog = s.face_progress || {};
  const faces = Number(st.faces) || 0;
  const groups = Number(st.groups) || 0;
  const people = Number(st.people) || 0;
  const running = Boolean(scan.running);
  const done = Number(scan.done) || 0;
  const total = Number(scan.total) || 0;
  const pct = total > 0 ? Math.max(0, Math.min(100, Math.round((done * 100) / total))) : null;
  const bar = running
    ? (pct !== null
      ? `<div class="office-face-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}" aria-label="이번 배치 얼굴 스캔 ${pct}%"><i style="width:${pct}%"></i></div>`
      : '<div class="office-face-bar indeterminate" role="progressbar" aria-label="이번 배치 얼굴 스캔 진행 중"><i></i></div>')
    : '';
  const engineLabel = scan.engine === 'parallel' ? 'PC GPU + Pi CPU 병렬'
    : (scan.engine === 'local_cpu' ? 'Pi CPU 폴백' : (scan.engine === 'remote' ? 'PC GPU' : ''));
  const workers = scan.workers || {};
  const wr = Number(workers.remote) || 0;
  const wl = Number(workers.local) || 0;
  const workersText = (wr || wl) ? `PC GPU ${wr.toLocaleString()}장 · Pi CPU ${wl.toLocaleString()}장` : '';
  const workersLine = workersText ? `<p class="office-face-workers">워커별 처리 · ${escapeHtml(workersText)}</p>` : '';
  const scanText = running
    ? (scan.last_message || `얼굴 스캔 중 · ${done}/${total}장`)
    : (scan.last_message || '');
  const scanLine = (scanText || engineLabel)
    ? `<p class="office-face-scanline${running ? ' running' : ''}">${running ? '<span class="office-face-batch-tag">이번 배치</span>' : ''}${engineLabel ? `<span class="office-face-batch-tag">${escapeHtml(engineLabel)}</span>` : ''}${escapeHtml(scanText)}${running && pct !== null ? ` · ${pct}%` : ''}</p>`
    : '';
  // 전체 진행: 스캔 대상 사진 중 마친 사진 수·남은 장수·예상 남은 시간
  const scanned = Number(prog.scanned_total) || 0;
  const eligible = Number(prog.eligible_total) || 0;
  const remaining = Math.max(0, Number(prog.remaining) || 0);
  const overallPct = eligible > 0 ? Math.max(0, Math.min(100, Number(prog.overall_pct) || 0)) : 0;
  const overallPctText = eligible > 0 ? (Number.isInteger(overallPct) ? String(overallPct) : overallPct.toFixed(1)) : '–';
  const allDone = eligible > 0 && remaining <= 0;
  const etaText = (!allDone && remaining > 0) ? faceEtaText(prog.eta_seconds) : '';
  const overallBar = eligible > 0
    ? `<div class="office-face-bar office-face-overall-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${overallPctText}" aria-label="전체 얼굴 스캔 진행률 ${overallPctText}%"><i style="width:${overallPct}%"></i></div>`
    : '';
  const overallSub = eligible <= 0
    ? '<span>스캔 대상 사진이 없습니다.</span>'
    : (allDone
      ? '<span class="office-face-done">전체 완료!</span>'
      : `<span>남은 ${remaining.toLocaleString()}장</span>${etaText ? ` · <span class="office-face-eta">예상 ${escapeHtml(etaText)}</span>` : ''}`);
  const overallHtml = `<div class="office-face-overall">
      <div class="office-face-overall-head">
        <span class="office-face-overall-title">전체 진행</span>
        <span class="office-face-overall-count">${scanned.toLocaleString()} / ${eligible.toLocaleString()}장</span>
        <span class="office-face-overall-pct">${overallPctText}${eligible > 0 ? '%' : ''}</span>
      </div>
      ${overallBar}
      <p class="office-face-overall-sub">${overallSub}</p>
    </div>`;
  return `<section class="office-report-section">
      <h4 class="office-report-label">얼굴 · 그룹 현황</h4>
      <dl class="office-face-stats">
        <div><dt>얼굴</dt><dd>${faces.toLocaleString()}개</dd></div>
        <div><dt>그룹</dt><dd>${groups.toLocaleString()}개</dd></div>
        <div><dt>이름</dt><dd>${people.toLocaleString()}명</dd></div>
      </dl>
      ${overallHtml}
      ${scanLine}${bar}${workersLine}
    </section>`;
}

// 릴 팝업: 전체 동영상 H.264 변환 진행률(완료·대상·남은 개수·%)과 지금 변환 중인 이번 작업 진행 줄
function reelWorkHtml(s) {
  const prog = s.reel_progress || {};
  const done = Number(prog.done_total) || 0;
  const eligible = Number(prog.eligible_total) || 0;
  const remaining = Math.max(0, Number(prog.remaining) || 0);
  const overallPct = eligible > 0 ? Math.max(0, Math.min(100, Number(prog.overall_pct) || 0)) : 0;
  const overallPctText = eligible > 0 ? (Number.isInteger(overallPct) ? String(overallPct) : overallPct.toFixed(1)) : '–';
  const allDone = eligible > 0 && remaining <= 0;
  const overallBar = eligible > 0
    ? `<div class="office-face-bar office-face-overall-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${overallPctText}" aria-label="전체 동영상 변환 진행률 ${overallPctText}%"><i style="width:${overallPct}%"></i></div>`
    : '';
  const overallSub = eligible <= 0
    ? '<span>변환 대상 동영상이 없습니다.</span>'
    : (allDone
      ? '<span class="office-face-done">전체 완료!</span>'
      : `<span>남은 ${remaining.toLocaleString()}개</span>`);
  const overallHtml = `<div class="office-face-overall">
      <div class="office-face-overall-head">
        <span class="office-face-overall-title">전체 진행</span>
        <span class="office-face-overall-count">${done.toLocaleString()} / ${eligible.toLocaleString()}개</span>
        <span class="office-face-overall-pct">${overallPctText}${eligible > 0 ? '%' : ''}</span>
      </div>
      ${overallBar}
      <p class="office-face-overall-sub">${overallSub}</p>
    </div>`;
  const running = Boolean(s.detail) && s.state === 'working';
  const batchLine = s.detail
    ? `<p class="office-face-scanline${running ? ' running' : ''}">${running ? '<span class="office-face-batch-tag">이번 작업</span>' : ''}${escapeHtml(s.detail)}</p>`
    : '';
  return `<section class="office-report-section">
      <h4 class="office-report-label">동영상 변환 현황</h4>
      ${overallHtml}
      ${batchLine}
    </section>`;
}

// 클라우드 팝업: 사진 디스크 → SD카드 백업 · Drive 백업(rclone) · PC 외장하드(Toshiba) 백업의 지금 상태
function cloudWorkHtml(s) {
  const b = s.disk_backup || {};
  const pc = b.pc_backup || null;
  const drive = b.drive || null;
  const running = [];
  if (b.state === 'running' || (b.second && b.second.state === 'running') || (b.backup_sd && b.backup_sd.state === 'running')) running.push('disk_backup');
  if (drive && drive.running) running.push('drive_backup');
  if (pc && pc.running) running.push('wsl_toshiba');
  const stopAll = running.length > 1
    ? `<div class="office-cloud-stop-all"><button type="button" class="office-cloud-stop" data-cloud-stop="all" title="실행 중인 백업을 모두 정지합니다">⏹ 지금 정지</button></div>` : '';
  const drivePct = drive && drive.running && drive.percent != null ? ` ${drive.percent}%` : '';
  const driveHtml = drive ? `<section class="office-report-section">
      <div class="office-cloud-head">
        <h4 class="office-report-label">${escapeHtml(drive.label || 'Google Drive 백업')}</h4>${cloudStopButton(drive.running ? 'drive_backup' : '')}
      </div>
      <dl class="office-report-meta"><div><dt>상태</dt><dd>${drive.running ? `🔄 백업 중${drivePct}` : '대기 중'}</dd></div>${drive.last_ok ? `<div><dt>마지막 성공</dt><dd>${escapeHtml(whenText(drive.last_ok))}</dd></div>` : ''}</dl>
      ${drive.running && drive.step ? `<p class="office-report-empty">${escapeHtml(drive.step)}</p>` : ''}
    </section>` : '';
  const pcHtml = pc ? `<section class="office-report-section">
      <div class="office-cloud-head">
        <h4 class="office-report-label">${escapeHtml(pc.label || 'PC 외장하드 백업')}</h4>${cloudStopButton(pc.running ? 'wsl_toshiba' : '')}
      </div>
      <dl class="office-report-meta"><div><dt>상태</dt><dd>${pc.running ? '🔄 백업 중' : '대기 중'}</dd></div>${pc.last_at ? `<div><dt>마지막 실행</dt><dd>${escapeHtml(whenText(pc.last_at))}</dd></div>` : ''}</dl>
    </section>` : '';
  return stopAll + diskBackupHtml('SD카드 백업', b, b.state === 'running' ? 'disk_backup' : '')
    + (b.second ? diskBackupHtml(`통합 백업 (${b.second.label})`, b.second, b.second.state === 'running' ? 'disk_backup' : '') : '')
    + (b.backup_sd ? diskBackupHtml(`backup2 미러 (${b.backup_sd.label})`, b.backup_sd, b.backup_sd.state === 'running' ? 'disk_backup' : '') : '')
    + driveHtml + pcHtml;
}

// ☁️ 백업 정지 버튼 — 실행 중인 백업 옆에 붙습니다 (관리자 확인 후 POST /api/office/cloud/stop)
function cloudStopButton(target) {
  if (!target) return '';
  return `<button type="button" class="office-cloud-stop" data-cloud-stop="${escapeHtml(target)}" title="진행 중인 백업을 지금 정지합니다">⏹ 정지</button>`;
}

function diskBackupHtml(title, b, stopTarget) {
  const rows = [];
  let line = '';
  if (!b.configured) line = 'Backup 디스크가 설정되지 않았습니다.';
  else if (!b.state) line = '아직 백업한 기록이 없습니다.';
  else {
    const result = { running: '복사 중', done: '✅ 성공', failed: '⚠️ 실패' }[b.state] || b.state;
    rows.push(['결과', result], ['마지막 성공', whenText(b.last_ok) || '기록 없음']);
    if (b.state === 'done') {
      rows.push(['복사', `${(Number(b.copied) || 0).toLocaleString()}개`], ['삭제 반영', `${(Number(b.deleted) || 0).toLocaleString()}개`]);
      if (Number(b.free) > 0) rows.push(['남은 공간', sizeText(b.free)]);
    }
    if (b.state === 'failed') line = b.message || '';
  }
  return `<section class="office-report-section">
      <div class="office-cloud-head">
        <h4 class="office-report-label">${escapeHtml(title)}</h4>${cloudStopButton(b.state === 'running' ? stopTarget : '')}
      </div>
      ${rows.length ? `<dl class="office-report-meta">${rows.map(([k, v]) => `<div><dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd></div>`).join('')}</dl>` : ''}
      ${line ? `<p class="office-report-empty">${escapeHtml(line)}</p>` : ''}
    </section>`;
}

// 보안관 팝업: 네트워크 보안 현황 — 활성 차단·최근 24시간 시도/차단 건수, 알림·자동 차단 상태,
// (관리자) 최근 차단 IP 최대 5건. 외부 IP·사유·경로는 서버가 관리자에게만 내려줍니다.
function guardWorkHtml(s) {
  const g = s.guard_status || {};
  const c = g.counts || {};
  const level = g.level || 'idle';
  const label = g.label || '대기';
  const activeBans = Number(c.active_bans) || 0;
  const autoBans = Number(c.auto_bans) || 0;
  const manualBans = Number(c.manual_bans) || 0;
  const recent1h = Number(c.recent_1h_blocked) || 0;
  const attempts = Number(c.attempts_24h) || 0;
  const autoBlocked = Number(c.auto_blocked_24h) || 0;
  const blocked = Number(c.blocked_24h) || 0;
  const blocked24 = autoBlocked + blocked;
  const alertNote = g.alert_enabled
    ? `켜짐${g.alert_interval_seconds ? ` · ${Number(g.alert_interval_seconds)}초 주기` : ''}${g.alert_running ? ' · 발송 데몬 가동 중' : ' · 발송 데몬 꺼짐'}`
    : '꺼짐';
  const blockNote = g.auto_block_enabled ? `켜짐 · ${Number(g.auto_block_hours) || 24}시간 차단` : '꺼짐';
  const lastBlocked = g.last_blocked_at ? whenText(g.last_blocked_at) : '';
  const flagRows = [
    ['외부 접속 알림', alertNote],
    ['자동 차단', blockNote],
    ['마지막 차단', lastBlocked || '기록 없음'],
  ];
  const admin = g.is_admin && g.admin ? g.admin : null;
  let adminBody = '<p class="office-report-empty">최근 차단 IP·사유는 관리자에게만 표시됩니다.</p>';
  if (admin) {
    const bans = Array.isArray(admin.recent_bans) ? admin.recent_bans : [];
    const events = Array.isArray(admin.recent_blocked) ? admin.recent_blocked : [];
    const items = [];
    const seen = new Set();
    for (const b of bans) {
      if (items.length >= 5) break;
      const key = String(b.target || '');
      if (!key || seen.has(key)) continue;
      seen.add(key);
      const src = b.source === 'auto' ? 'auto' : 'manual';
      const until = b.permanent ? '영구' : (b.expires_at ? `${whenText(b.expires_at)}까지` : '');
      items.push({
        ip: key, source: src, tag: src === 'auto' ? '자동' : '수동',
        reason: b.reason || '',
        meta: until + ((Number(b.hit_count) || 0) > 0 ? ` · 재시도 ${Number(b.hit_count)}회` : ''),
      });
    }
    for (const e of events) {
      if (items.length >= 5) break;
      const key = String(e.ip || '');
      if (!key || seen.has(key)) continue;
      seen.add(key);
      items.push({
        ip: key, source: 'event', tag: e.outcome_label || '차단',
        reason: e.path ? `요청 경로 ${e.path}` : '', meta: whenText(e.ts) || '',
      });
    }
    if (items.length) {
      adminBody = `<ul class="office-guard-bans">${items.map((it) => `<li class="office-guard-ban ${escapeHtml(it.source)}">
        <span class="office-guard-ip">${escapeHtml(it.ip)}</span>
        <span class="office-guard-tag ${escapeHtml(it.source)}">${escapeHtml(it.tag)}</span>
        <span class="office-guard-reason">${escapeHtml(it.reason)}</span>
        <span class="office-guard-meta">${escapeHtml(it.meta)}</span>
      </li>`).join('')}</ul>`;
    } else {
      adminBody = '<p class="office-report-empty">최근 차단된 IP 가 없습니다.</p>';
    }
  }
  return `<section class="office-report-section">
      <h4 class="office-report-label">네트워크 보안 현황</h4>
      <p class="office-guard-line"><span class="office-guard-badge ${escapeHtml(level)}">${escapeHtml(label)}</span></p>
      <dl class="office-face-stats">
        <div><dt>활성 차단</dt><dd>${activeBans.toLocaleString()}건</dd></div>
        <div><dt>최근 24h 시도</dt><dd>${attempts.toLocaleString()}건</dd></div>
        <div><dt>최근 24h 차단</dt><dd>${blocked24.toLocaleString()}건</dd></div>
      </dl>
      <p class="office-guard-sub">자동 ${autoBans.toLocaleString()} · 수동 ${manualBans.toLocaleString()} · 최근 1시간 차단 ${recent1h.toLocaleString()}건 · 자동 차단 ${autoBlocked.toLocaleString()} · 차단됨 ${blocked.toLocaleString()}</p>
      <dl class="office-report-meta">
        ${flagRows.map(([k, v]) => `<div><dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd></div>`).join('')}
      </dl>
      <div class="office-guard-admin">
        <h4 class="office-report-label">최근 차단 IP (최대 5건)</h4>
        ${adminBody}
      </div>
    </section>`;
}

function openStaffReport(key) {
  const staff = lastStaff.find((s) => s.key === key);
  if (!staff) { toast('직원 정보를 아직 불러오지 못했습니다.'); return; }
  reportKey = key;
  ensureReportStyle();
  if (!reportEl) {
    reportEl = document.createElement('div');
    reportEl.className = 'office-report-backdrop';
    reportEl.hidden = true;
    reportEl.addEventListener('click', (ev) => {
      if (ev.target === reportEl) { closeStaffReport(); return; }
      if (ev.target.closest('[data-report-close]')) { closeStaffReport(); return; }
      if (ev.target.closest('[data-open-face-labeling]')) { closeStaffReport(); openFaceLabeling(); return; }
      if (ev.target.closest('[data-open-ext-alert]')) { closeStaffReport(); openExternalAlertSettings(); return; }
      const uploadsBtn = ev.target.closest('[data-report-uploads]');
      if (uploadsBtn) { uploadsBtn.disabled = true; toggleUploads(uploadsBtn.dataset.reportUploads === '1'); return; }
      const holdBtn = ev.target.closest('[data-report-hold]');
      if (holdBtn) { holdBtn.disabled = true; holdStaff(holdBtn.dataset.key, holdBtn.dataset.reportHold); return; }
      const cloudStopBtn = ev.target.closest('[data-cloud-stop]');
      if (cloudStopBtn) { cloudStopBtn.disabled = true; stopCloud(cloudStopBtn.dataset.cloudStop); return; }
      const callBtn = ev.target.closest('[data-report-call]');
      if (!callBtn) return;
      const k = callBtn.dataset.reportCall;
      callBtn.disabled = true;
      closeStaffReport();   // 팝업을 닫고(관리자 로그인 창·토스트가 잘 보이게) 기존 부르기 흐름으로
      callStaff(k, staffName(k));
    });
    document.body.appendChild(reportEl);
    document.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape' && reportKey) { ev.preventDefault(); closeStaffReport(); }
    });
  }
  lastReportHtml = '';
  renderStaffReport();
  reportEl.hidden = false;
  reportEl.querySelector('.office-report-close')?.focus();
  poll();   // 열자마자 최신 상태로 다시 받아옵니다
}

function closeStaffReport() {
  reportKey = null;
  lastReportHtml = '';
  if (reportEl) reportEl.hidden = true;
}

// 페이스 팝업의 '👥 인물 라벨링 열기': 설정 탭 사진 관리 카드의 인물 라벨링 상자를 펼쳐 보여 줍니다
function openFaceLabeling() {
  if (typeof window.openFaceLabelingPage === 'function') { window.openFaceLabelingPage(); return; }
  if (typeof window.switchTab === 'function') window.switchTab('settings');
}

// 보안관 팝업의 '⚙️ 외부 접속·차단 설정 열기': 설정 탭의 🌐 외부 접속 알림 카드 상세를 바로 엽니다 (관리자 전용)
function openExternalAlertSettings() {
  if (typeof window.openExternalAlertSettingsPage === 'function') { window.openExternalAlertSettingsPage(); return; }
  if (typeof window.switchTab === 'function') window.switchTab('settings');
}

function renderStaffReport() {
  if (!reportEl || !reportKey) return;
  const s = lastStaff.find((x) => x.key === reportKey);
  if (!s) { closeStaffReport(); return; }
  const p = profileOf(s);
  const related = relatedHandoffs(s.key);
  // 사진 미리보기: 지금 보고 있는 사진(staff.photo_id, 민감 사진은 서버가 이미 제외) → 없으면 최근 전달된 사진
  const photo = s.photo_id ? { id: s.photo_id, label: '지금 보고 있는 사진' }
    : related.map((h) => h.photo_id).find(Boolean) ? { id: related.map((h) => h.photo_id).find(Boolean), label: '최근 전달된 사진' } : null;
  const leave = s.leave_in != null ? `${Math.max(1, Math.ceil(s.leave_in / 60))}분 뒤 퇴근 (일이 없으면)`
    : s.state === 'working' ? (s.hold ? '하던 일을 마치면' : '작업이 끝나고 5분 뒤') : s.state === 'paused' ? '일시 정지 중' : '퇴근함';
  const doing = s.detail || (s.state === 'working' ? '작업 중' : s.state === 'sleeping' ? '자리에서 쉬는 중' : '지금은 퇴근한 상태입니다');
  // 일하거나 쉬고 있는 직원은 멈출 수 있습니다. 포터는 디스크 카드의 업로드 일시 중지와 같은 스위치를 씁니다.
  const admin = Boolean(window.dashboardAdminAuthenticated);
  const holdButtons = !admin ? '' : s.key === 'porter' && lastUploads
    ? `<button type="button" data-report-uploads="${lastUploads.paused ? '0' : '1'}">${lastUploads.paused ? '▶ 업로드 다시 받기' : '⏸ 업로드 일시 중지'}</button>`
    : !s.holdable || s.state === 'off' ? ''
      : `${s.hold ? '' : `<button type="button" data-report-hold="pause" data-key="${escapeHtml(s.key)}" title="부를 때까지 임시 멈춥니다">⏸ 임시 멈추기</button>`}`
        + `${s.hold && s.hold.mode === 'off' ? '' : `<button type="button" data-report-hold="off" data-key="${escapeHtml(s.key)}" title="내일 오전 8시까지 쉽니다">🏠 퇴근</button>`}`;
  const canCall = Boolean(window.dashboardAdminAuthenticated) && (s.state !== 'working' || Boolean(s.hold)) && CALLABLE.includes(s.key);
  const whyNot = s.state === 'working' ? REPORT_WHY_NOT.working
    : (REPORT_WHY_NOT[s.key] || (!window.dashboardAdminAuthenticated && CALLABLE.includes(s.key)
      ? '직원을 부르는 것은 관리자만 할 수 있습니다.' : ''));
  const handoffsHtml = related.length ? `<ul class="office-report-handoffs">${related.map((h) => {
    const to = (h.to || []).map(staffName).join('·');
    const kind = h.kind === 'video' ? '🎬 동영상' : '🖼️ 사진';
    return `<li>${h.photo_id ? `<img src="/api/photos/${encodeURIComponent(h.photo_id)}/image?size=s" alt="" onerror="this.remove()">` : `<span aria-hidden="true">${h.kind === 'video' ? '🎬' : '🖼️'}</span>`}<span>${escapeHtml(staffName(h.from))} → ${escapeHtml(to)} · ${kind}</span><span class="at">${escapeHtml(whenText(h.at))}</span></li>`;
  }).join('')}</ul>` : '<p class="office-report-empty">최근 전달 내역이 없습니다.</p>';
  const profileHtml = `<div class="office-profile" style="--office-accent:${escapeHtml(p.color)}">
      <div class="office-profile-top">
        <span class="office-report-avatar office-profile-avatar" style="background:${escapeHtml(p.color)}" aria-hidden="true">${escapeHtml(p.avatar)}</span>
        <div class="office-profile-id">
          <h3 class="office-report-title" id="officeReportTitle">${escapeHtml(s.name)}<span class="office-profile-role">${escapeHtml(p.role)}</span></h3>
          <p class="office-profile-sub"><b>${escapeHtml(p.dept)}</b>${p.hours ? ` · ${escapeHtml(p.hours)}` : ''}</p>
          <span class="office-report-badge ${escapeHtml(s.state)}">${escapeHtml(REPORT_LABELS[s.state] || s.state)}</span>
        </div>
      </div>
      ${p.bio ? `<p class="office-profile-bio">“${escapeHtml(p.bio)}”</p>` : ''}
      ${p.skills.length ? `<ul class="office-profile-skills" aria-label="주요 업무">${p.skills.map((k) => `<li>${escapeHtml(k)}</li>`).join('')}</ul>` : ''}
    </div>`;
  const workSection = (s.key === 'porter' || Array.isArray(s.transfers) || Array.isArray(s.recent)) ? porterWorkHtml(s) : '';
  const faceSection = (s.key === 'face' || s.face_stats) ? faceWorkHtml(s) : '';
  const reelSection = (s.key === 'reel' || s.reel_progress) ? reelWorkHtml(s) : '';
  const cloudSection = s.disk_backup ? cloudWorkHtml(s) : '';
  const guardSection = s.guard_status ? guardWorkHtml(s) : '';
  const faceLink = (s.key === 'face' && window.dashboardAdminAuthenticated)
    ? '<button type="button" class="office-face-link" data-open-face-labeling>👥 인물 라벨링 열기</button>' : '';
  const extAlertLink = (s.key === 'guard' && window.dashboardAdminAuthenticated)
    ? '<button type="button" class="office-guard-link" data-open-ext-alert>⚙️ 외부 접속·차단 설정 열기</button>' : '';
  const html = `<div class="office-report" role="dialog" aria-modal="true" aria-labelledby="officeReportTitle">
    <button type="button" class="office-report-close" data-report-close aria-label="닫기">✕</button>
    ${profileHtml}
    <section class="office-report-section">
      <h4 class="office-report-label">지금 하고 있는 일</h4>
      <p class="office-report-doing">${escapeHtml(doing)}</p>
      <dl class="office-report-meta">
        <div><dt>마지막 활동</dt><dd>${escapeHtml(whenText(s.last_active) || '기록 없음')}</dd></div>
        <div><dt>퇴근까지</dt><dd>${escapeHtml(leave)}</dd></div>
      </dl>
      ${photo ? `<figure class="office-report-photo"><img src="/api/photos/${encodeURIComponent(photo.id)}/image?size=s" alt="사진 미리보기" onerror="this.closest('figure').remove()"><figcaption>${escapeHtml(photo.label)}</figcaption></figure>` : ''}
    </section>
    ${workSection}
    ${faceSection}
    ${reelSection}
    ${cloudSection}
    ${guardSection}
    <section class="office-report-section">
      <h4 class="office-report-label">최근 전달 내역</h4>
      ${handoffsHtml}
    </section>
    <footer class="office-report-foot">
      ${canCall
        ? `<button type="button" class="office-report-call" data-report-call="${escapeHtml(s.key)}">${s.hold && s.state !== 'off' ? '▶ 다시 일하기' : '부르기 (출근시키기)'}</button>${holdButtons}<button type="button" data-report-close>닫기</button>`
        : `${whyNot ? `<p class="office-report-hint">${escapeHtml(whyNot)}</p>` : ''}${holdButtons}<button type="button" data-report-close>닫기</button>`}
      ${faceLink}${extAlertLink}
    </footer>
  </div>`;
  if (html === lastReportHtml) return;   // 내용이 그대로면 다시 그리지 않아 깜빡임·애니메이션 끊김을 막습니다
  // 5초 폴링으로 다시 그려도 읽던 위치와 키보드 초점을 유지합니다
  const active = document.activeElement;
  const focusSel = active && reportEl.contains(active)
    ? ('reportClose' in active.dataset ? '[data-report-close]'
      : active.dataset.reportHold ? `[data-report-hold="${active.dataset.reportHold}"]`
      : active.dataset.cloudStop ? `[data-cloud-stop="${CSS.escape(active.dataset.cloudStop)}"]`
      : active.dataset.reportCall ? `[data-report-call="${CSS.escape(active.dataset.reportCall)}"]` : null) : null;
  const prev = reportEl.querySelector('.office-report');
  const scrollTop = prev ? prev.scrollTop : 0;
  lastReportHtml = html;
  reportEl.innerHTML = html;
  const next = reportEl.querySelector('.office-report');
  if (next && scrollTop) next.scrollTop = scrollTop;
  if (focusSel) reportEl.querySelector(focusSel)?.focus({ preventScroll: true });
}

// 포터가 지금 전달 중(USB 대기·복사·인덱싱/Wi-Fi 수신)이면 더 자주 확인합니다
function hasLiveTransfers() {
  const porter = (lastStaff || []).find((s) => s.key === 'porter');
  return Boolean(porter && Array.isArray(porter.transfers) && porter.transfers.length);
}

function pollDelay() {
  return (hasLiveTransfers() || hasPendingDetach()) ? FAST_POLL_MS : POLL_MS;
}

function schedulePoll() {
  clearTimeout(pollTimer);
  pollTimer = null;
  if (active && !document.hidden) pollTimer = setTimeout(poll, pollDelay());
}

async function poll() {
  // 폴링 중에 부르면(팝업 열기 등) 끝난 뒤 바로 한 번 더 받아 빠진 갱신이 없게 합니다
  if (polling) { pollAgain = true; return; }
  polling = true;
  try {
    // 팝업이 열려 있거나 전달 중·분리 준비 중이면 서버의 2초 캐시를 건너뛰고 최신 상태를 받습니다
    const fresh = Boolean(reportKey) || hasLiveTransfers() || hasPendingDetach();
    const resp = await fetch(`/api/office${fresh ? '?fresh=1' : ''}`, { cache: 'no-store' });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const { staff, storage, handoffs = [], uploads = null } = await resp.json();
    lastStaff = staff;
    lastHandoffs = handoffs;
    renderStaff(staff);
    lastUploads = uploads;
    renderStorage(storage);
    if (reportKey) renderStaffReport();   // 업무 보고 팝업이 열려 있으면 최신 상태로 다시 그립니다
    if (!scenePromise) {
      stageMessage('사무실 문을 여는 중...');
      scenePromise = import(THREE_URL).then((THREE) => {
        stage.innerHTML = '';
        scene3d = createScene(THREE, staff, handoffs);
        scene3d.setRunning(active && !document.hidden);
      }).catch((e) => {
        console.error('사무실 3D 로드 실패:', e);
        stageMessage('3D 사무실을 표시하지 못했습니다. 직원 상태는 아래 목록에서 볼 수 있습니다.');
      });
    } else if (scene3d) {
      scene3d.update(staff, handoffs);
    }
  } catch (e) {
    console.error('사무실 상태 로드 실패:', e);
    summary.textContent = '상태를 불러오지 못함 — 다시 시도 중';
  } finally {
    polling = false;
    if (pollAgain) {
      pollAgain = false;
      if (active && !document.hidden) {
        poll();   // 진행 중에 들어온 요청은 즉시 이어서 처리 (그 안의 finally 가 다음 타이머를 잡습니다)
      } else {
        schedulePoll();   // 탭이 가려졌으면 다음 조회를 예약하지 않습니다
      }
    } else {
      schedulePoll();   // 다음 주기는 방금 받은 transfers 를 보고 정합니다 (전달 중이면 2초)
    }
  }
}

// 탭이 안 보일 때는 조회와 그리기를 모두 멈춥니다
function refresh() {
  const on = active && !document.hidden;
  clearTimeout(pollTimer);
  pollTimer = null;
  if (scene3d) scene3d.setRunning(on);
  if (on) poll();
}

window.office = { setActive(on) { if (active !== on) { active = on; refresh(); } } };
document.addEventListener('visibilitychange', refresh);
window.office.setActive(document.getElementById('tab-dashboard').classList.contains('active'));

// ---------------------------------------------------------------- 3D 장면

function createScene(THREE, initialStaff, initialHandoffs = []) {
  const renderer = new THREE.WebGLRenderer({ antialias: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = THREE.PCFSoftShadowMap;
  stage.appendChild(renderer.domElement);

  const scene = new THREE.Scene();
  scene.background = new THREE.Color('#1e293b');
  const camera = new THREE.PerspectiveCamera(30, 1.6, 0.1, 100);
  camera.position.set(5.5, 10.5, 17.5);
  camera.lookAt(-0.2, 0.3, 0);

  const ambient = new THREE.HemisphereLight('#ffffff', '#8b7a66', 1.6);
  const sun = new THREE.DirectionalLight('#fff4e0', 2);
  sun.position.set(6, 12, 8);
  sun.castShadow = true;
  sun.shadow.mapSize.set(1024, 1024);
  Object.assign(sun.shadow.camera, { left: -10, right: 10, top: 10, bottom: -10 });
  sun.shadow.bias = -0.001;
  sun.shadow.normalBias = 0.03;
  scene.add(ambient, sun);

  // ---- 만들기 도우미
  const materials = new Map();
  function mat(color) {
    if (!materials.has(color)) materials.set(color, new THREE.MeshStandardMaterial({ color, roughness: 0.85 }));
    return materials.get(color);
  }
  function add(parent, geometry, material, x = 0, y = 0, z = 0) {
    const m = new THREE.Mesh(geometry, typeof material === 'string' ? mat(material) : material);
    m.position.set(x, y, z);
    m.castShadow = true;
    m.receiveShadow = true;
    parent.add(m);
    return m;
  }
  const box = (parent, w, h, d, color, x, y, z) => add(parent, new THREE.BoxGeometry(w, h, d), color, x, y, z);
  const cyl = (parent, r1, r2, h, color, x, y, z) => add(parent, new THREE.CylinderGeometry(r1, r2, h, 20), color, x, y, z);
  const ball = (parent, r, color, x, y, z) => add(parent, new THREE.SphereGeometry(r, 20, 14), color, x, y, z);

  const emojiTextures = new Map();
  function emojiTexture(text) {
    if (!emojiTextures.has(text)) {
      const c = Object.assign(document.createElement('canvas'), { width: 64, height: 64 });
      const g = c.getContext('2d');
      g.font = 'bold 44px "Segoe UI Emoji", "Apple Color Emoji", "Noto Color Emoji", sans-serif';
      g.textAlign = 'center';
      g.textBaseline = 'middle';
      g.fillStyle = '#e0e7ff';
      g.fillText(text, 32, 35);
      const t = new THREE.CanvasTexture(c);
      t.colorSpace = THREE.SRGBColorSpace;
      emojiTextures.set(text, t);
    }
    return emojiTextures.get(text);
  }

  // ---- 방
  box(scene, 14.2, 0.2, 9.3, '#c8a67c', 0, -0.1, 0).castShadow = false;                 // 바닥
  box(scene, 12.8, 0.02, 1.5, '#8fa3bf', 0, 0.01, 0);                                   // 통로 카펫
  const WALL = '#e8e4dc';
  const WALL_H = 3;
  box(scene, 14.4, WALL_H, 0.2, WALL, -0.1, WALL_H / 2, -4.75);                           // 뒷벽
  box(scene, 0.2, WALL_H, 3.95, WALL, -7.1, WALL_H / 2, -2.725);                          // 왼쪽 벽 (문 양옆과 위)
  box(scene, 0.2, WALL_H, 3.95, WALL, -7.1, WALL_H / 2, 2.725);
  box(scene, 0.2, WALL_H - 2.1, 1.5, WALL, -7.1, (WALL_H + 2.1) / 2, 0);
  box(scene, 1.6, 0.2, 2.2, '#94a3b8', -7.9, -0.1, 0);                                   // 문 밖 복도

  const doorPivot = new THREE.Group();
  doorPivot.position.set(-7.1, 0, -0.75);
  scene.add(doorPivot);
  box(doorPivot, 0.09, 2.1, 1.5, '#7c5a3a', 0, 1.05, 0.75);
  ball(doorPivot, 0.06, '#fbbf24', 0.1, 1, 1.3);

  const hour = new Date().getHours();
  const skyColor = hour >= 7 && hour < 17 ? '#8ecdf5' : hour >= 5 && hour < 19 ? '#f5a871' : '#1b2a55';
  const sky = new THREE.MeshBasicMaterial({ color: skyColor });
  for (const x of [-3, 0.2, 3.4]) {
    box(scene, 2.2, 1.35, 0.06, '#ffffff', x, 1.95, -4.63);
    add(scene, new THREE.PlaneGeometry(2, 1.15), sky, x, 1.95, -4.59).castShadow = false;
    box(scene, 0.06, 1.15, 0.04, '#ffffff', x, 1.95, -4.58);
  }

  // 실제 시각을 가리키는 벽시계
  const clock = new THREE.Group();
  clock.position.set(5.7, 2.15, -4.6);
  scene.add(clock);
  const face = cyl(clock, 0.42, 0.42, 0.06, '#ffffff', 0, 0, 0);
  face.rotation.x = Math.PI / 2;
  const hand = (w, len) => {
    const pivot = new THREE.Group();
    pivot.position.z = 0.05;
    box(pivot, w, len, 0.02, '#111827', 0, len / 2, 0);
    clock.add(pivot);
    return pivot;
  };
  const hourHand = hand(0.05, 0.22);
  const minuteHand = hand(0.035, 0.33);

  // 화분
  for (const [x, z] of [[6.5, -4.1], [-6.5, 4], [-6.5, -4.1]]) {
    cyl(scene, 0.25, 0.18, 0.4, '#f1f5f9', x, 0.2, z);
    ball(scene, 0.38, '#3f8f4f', x, 0.75, z);
    ball(scene, 0.26, '#57a866', x + 0.1, 1.1, z + 0.05);
  }

  // ---- 책상과 직원
  function makeDesk(x, z, shirt) {
    const g = new THREE.Group();
    g.position.set(x, 0, z);
    scene.add(g);
    box(g, 1.9, 0.07, 0.95, '#f3ece0', 0, 0.72, 0);
    for (const lx of [-0.88, 0.88]) box(g, 0.07, 0.69, 0.85, '#64748b', lx, 0.345, 0);
    box(g, 1.7, 0.35, 0.04, '#cbd5e1', 0, 0.5, 0.4);
    // 노트북: 화면은 직원을, 뒷면은 카메라를 봅니다. 작업 중이면 뒷면 로고가 켜집니다.
    box(g, 0.55, 0.025, 0.36, '#94a3b8', 0, 0.77, 0.1);
    const lid = new THREE.Group();
    lid.position.set(0, 0.78, 0.28);
    lid.rotation.x = 0.25;
    g.add(lid);
    box(lid, 0.55, 0.36, 0.02, '#94a3b8', 0, 0.18, 0);
    const glow = new THREE.MeshBasicMaterial({ color: '#475569' });
    add(lid, new THREE.CircleGeometry(0.06, 20), glow, 0, 0.19, 0.012).castShadow = false;
    const lamp = new THREE.PointLight('#a5d8ff', 0, 2.2);
    lamp.position.set(0, 1.05, -0.1);
    g.add(lamp);
    // 개인 소품
    box(g, 0.34, 0.1, 0.25, shirt, -0.65, 0.805, 0.15);
    cyl(g, 0.06, 0.05, 0.13, '#ffffff', 0.62, 0.82, 0.12);
    // 의자
    const cz = -SEAT_BACK;
    box(g, 0.55, 0.07, 0.5, '#334155', 0, 0.42, cz);
    box(g, 0.5, 0.5, 0.06, '#334155', 0, 0.72, cz - 0.28);
    cyl(g, 0.04, 0.04, 0.4, '#1e293b', 0, 0.2, cz);
    cyl(g, 0.26, 0.28, 0.04, '#1e293b', 0, 0.03, cz);
    return { glow, lamp };
  }

  function makePerson(look) {
    const root = new THREE.Group();
    scene.add(root);
    const limb = (parent, w, len, color, x, y, z) => {  // 위쪽 끝을 축으로 도는 팔다리
      const pivot = new THREE.Group();
      pivot.position.set(x, y, z);
      box(pivot, w, len, w, color, 0, -len / 2, 0);
      parent.add(pivot);
      return pivot;
    };
    const legL = limb(root, 0.17, 0.48, '#334155', -0.12, 0.52, 0);
    const legR = limb(root, 0.17, 0.48, '#334155', 0.12, 0.52, 0);
    for (const leg of [legL, legR]) box(leg, 0.18, 0.09, 0.28, '#111827', 0, -0.47, 0.05);
    const torso = new THREE.Group();
    torso.position.y = 0.48;
    root.add(torso);
    add(torso, new THREE.CapsuleGeometry(0.23, 0.26, 6, 16), look.shirt, 0, 0.3, 0);
    const armL = limb(torso, 0.12, 0.44, look.shirt, -0.3, 0.5, 0);
    const armR = limb(torso, 0.12, 0.44, look.shirt, 0.3, 0.5, 0);
    for (const arm of [armL, armR]) ball(arm, 0.08, look.skin, 0, -0.47, 0);
    const bag = new THREE.Group();   // 출퇴근 가방
    bag.position.set(0.04, -0.6, 0);
    armR.add(bag);
    box(bag, 0.1, 0.24, 0.36, '#78350f', 0, -0.08, 0);

    const head = new THREE.Group();
    head.position.y = 0.6;
    torso.add(head);
    ball(head, 0.29, look.skin, 0, 0.25, 0);
    const hair = add(head, new THREE.SphereGeometry(0.31, 20, 14, 0, Math.PI * 2, 0, Math.PI * 0.5), look.hair, 0, 0.28, -0.03);
    hair.rotation.x = -0.3;
    if (look.style === 'bun') ball(head, 0.13, look.hair, 0, 0.6, -0.1);
    if (look.style === 'long') box(head, 0.5, 0.45, 0.14, look.hair, 0, 0.1, -0.24);
    if (look.style === 'cap') {
      const cap = add(head, new THREE.SphereGeometry(0.325, 20, 10, 0, Math.PI * 2, 0, Math.PI * 0.42), look.shirt, 0, 0.29, 0);
      cap.rotation.x = -0.12;
      box(head, 0.36, 0.03, 0.2, look.shirt, 0, 0.42, 0.33);
    }
    const eyes = [-0.1, 0.1].map((x) => ball(head, 0.035, '#111827', x, 0.25, 0.275));
    return { root, legL, legR, torso, armL, armR, bag, head, eyes };
  }

  const hitMaterial = new THREE.MeshBasicMaterial({ colorWrite: false, depthWrite: false });
  const label = () => stage.appendChild(Object.assign(document.createElement('div'), { className: 'office-tag' }));

  // ---- 떠오르는 아이콘 (작업 아이콘, Zzz)
  const floaters = [];
  function float(text, position, size) {
    const sprite = new THREE.Sprite(new THREE.SpriteMaterial({ map: emojiTexture(text), transparent: true, depthWrite: false }));
    sprite.position.copy(position);
    sprite.scale.setScalar(size);
    scene.add(sprite);
    floaters.push({ sprite, age: 0, size, sway: Math.random() * 6 });
  }

  // ---- 생각 말풍선: 지금 보고 있는 사진을 작게 보여줍니다
  function makeBubble(x, y, z) {
    const canvas = Object.assign(document.createElement('canvas'), { width: 256, height: 256 });
    const g = canvas.getContext('2d');
    const texture = new THREE.CanvasTexture(canvas);
    texture.colorSpace = THREE.SRGBColorSpace;
    const sprite = new THREE.Sprite(new THREE.SpriteMaterial({ map: texture, transparent: true, depthWrite: false }));
    sprite.position.set(x, y, z);
    sprite.scale.setScalar(1.5);
    sprite.visible = false;
    scene.add(sprite);

    function draw(img) {
      g.clearRect(0, 0, 256, 256);
      g.fillStyle = '#ffffff';
      // 구름 모양 몸통과, 왼쪽 아래 머리 쪽으로 작아지는 방울
      for (const [cx, cy, r] of [[62, 62, 46], [128, 48, 46], [194, 62, 46], [212, 108, 42], [190, 150, 44],
        [128, 160, 46], [66, 150, 44], [44, 108, 42], [52, 212, 15], [24, 240, 9]]) {
        g.beginPath();
        g.arc(cx, cy, r, 0, Math.PI * 2);
        g.fill();
      }
      g.fillRect(50, 50, 156, 110);
      // 사진은 가운데를 잘라 칸을 채웁니다
      const [bx, by, bw, bh] = [48, 42, 160, 124];
      const s = Math.max(bw / img.naturalWidth, bh / img.naturalHeight);
      const [sw, sh] = [bw / s, bh / s];
      g.save();
      g.beginPath();
      g.roundRect(bx, by, bw, bh, 18);
      g.clip();
      g.drawImage(img, (img.naturalWidth - sw) / 2, (img.naturalHeight - sh) / 2, sw, sh, bx, by, bw, bh);
      g.restore();
      texture.needsUpdate = true;
    }

    let wanted = null;
    let ready = false;
    return {
      sprite,
      get ready() { return ready; },
      show(photoId) {   // 다음 사진을 다 받을 때까지는 앞 사진을 그대로 둡니다
        if (photoId === wanted) return;
        wanted = photoId;
        if (photoId === null) { ready = false; return; }
        const img = new Image();
        img.onload = () => { if (wanted === photoId) { draw(img); ready = true; } };
        img.onerror = () => { if (wanted === photoId) ready = false; };
        img.src = `/api/photos/${photoId}/image?size=s`;
      },
    };
  }

  class Worker {
    constructor(info, index) {
      this.key = info.key;
      this.name = info.name;
      this.role = info.role;
      this.look = LOOKS[info.key] || FALLBACK_LOOK;
      const x = COLUMNS[index % COLUMNS.length];
      const z = ROWS[Math.floor(index / COLUMNS.length) % ROWS.length];
      this.desk = makeDesk(x, z, this.look.shirt);
      this.body = makePerson(this.look);
      this.tag = label();
      this.seat = new THREE.Vector3(x, 0, z - SEAT_BACK);
      const side = x - 1.3;   // 책상 사이 빈 길 (5칸 간격 2.6 의 가운데)
      this.path = [                       // 문 밖 → 통로 → 책상 사이 → 자리
        new THREE.Vector3(DOOR.x - 1.4, 0, DOOR.z), new THREE.Vector3(DOOR.x + 0.4, 0, DOOR.z),
        new THREE.Vector3(side, 0, 0), new THREE.Vector3(side, 0, this.seat.z), this.seat];
      // 누를 수 있는 범위: 책상과 의자를 감싸는 보이지 않는 상자
      this.hit = new THREE.Mesh(new THREE.BoxGeometry(2.3, 1.7, 2), hitMaterial);
      this.hit.position.set(x, 0.85, z - 0.4);
      this.hit.userData.worker = this;
      scene.add(this.hit);
      this.pose = { leg: 0, lean: 0, arm: 0, spread: 0, headX: 0, headZ: 0 };
      this.phase = index * 1.7;
      this.delay = 0;
      this.emit = Math.random() * 2;
      this.state = info.state;
      this.place = info.state === 'off' ? 'away' : 'desk';   // away · arriving · desk · leaving
      this.body.root.position.copy(this.place === 'desk' ? this.seat : this.path[0]);
      this.body.root.visible = this.place === 'desk';
      this.body.bag.visible = false;
      this.bubble = null;    // 보여줄 사진이 처음 생길 때 만듭니다
      this.think(info.photo_id ?? null);
      this.animate(10, 0);   // 처음 자세로 바로 맞춤
    }

    set(state, order) {
      if (state !== this.state) this.delay = order * 0.7;   // 여럿이 동시에 움직이면 문 앞에서 겹치지 않게
      this.state = state;
    }

    think(photoId) {
      if (photoId !== null && !this.bubble) this.bubble = makeBubble(this.seat.x + 1.35, 2.5, this.seat.z);
      this.bubble?.show(photoId);
    }

    start(place, points) {
      this.place = place;
      this.route = points.slice();
      this.body.root.position.copy(this.route.shift());
      this.body.root.visible = true;
      this.body.bag.visible = true;
    }

    decide(dt) {
      if (this.place !== 'away' && this.place !== 'desk') return;
      const wantsDesk = this.state !== 'off';
      if (wantsDesk === (this.place === 'desk')) return;
      if ((this.delay -= dt) > 0) return;
      if (reducedMotion.matches) {
        this.arrive(wantsDesk ? 'desk' : 'away');
      } else if (wantsDesk) {
        this.start('arriving', this.path);
      } else {
        this.start('leaving', [...this.path].reverse());
      }
    }

    arrive(place) {
      this.place = place;
      this.body.root.position.copy(place === 'desk' ? this.seat : this.path[0]);
      this.body.root.visible = place === 'desk';
      this.body.bag.visible = false;
    }

    walk(dt) {
      const pos = this.body.root.position;
      let step = WALK_SPEED * dt;
      while (step > 0 && this.route.length) {
        const left = pos.distanceTo(this.route[0]);
        if (left <= step) {
          pos.copy(this.route.shift());
          step -= left;
        } else {
          const dir = this.route[0].clone().sub(pos).normalize();
          pos.addScaledVector(dir, step);
          this.heading = Math.atan2(dir.x, dir.z);
          step = 0;
        }
      }
      if (!this.route.length) this.arrive(this.place === 'arriving' ? 'desk' : 'away');
    }

    get walking() { return this.place === 'arriving' || this.place === 'leaving'; }

    animate(dt, time) {
      this.decide(dt);
      if (this.walking) this.walk(dt);
      const { root, legL, legR, torso, armL, armR, head, eyes } = this.body;
      const t = time + this.phase;
      const working = this.place === 'desk' && this.state === 'working';
      const sleeping = this.place === 'desk' && !working;   // 'off' 로 바뀌고 일어나기 직전까지도 자는 자세
      const still = reducedMotion.matches;

      let goal = { leg: 0, lean: 0.04, arm: 0, spread: 0.05, headX: 0, headZ: 0 };
      if (working) goal = { leg: -1.5, lean: 0.12, arm: -1.05, spread: -0.18, headX: 0.12, headZ: 0 };
      if (sleeping) goal = { leg: -1.5, lean: 0.82, arm: -1.9, spread: -0.45, headX: 0.2, headZ: 0.35 };
      const k = 1 - Math.exp(-dt * 6);
      for (const key in goal) this.pose[key] += (goal[key] - this.pose[key]) * k;
      const p = this.pose;

      const stride = this.walking ? Math.sin(t * 9) : 0;
      const typing = working && !still ? 1 : 0;
      const glance = typing * Math.max(0, Math.sin(t * 0.5) - 0.8) * 2;   // 가끔 고개를 돌림
      const breath = sleeping && !still ? Math.sin(t * 1.6) * 0.025 : 0;
      legL.rotation.x = p.leg + stride * 0.6;
      legR.rotation.x = p.leg - stride * 0.6;
      torso.rotation.x = p.lean + breath;
      armL.rotation.set(p.arm - stride * 0.5 + typing * Math.sin(t * 17) * 0.1, 0, -p.spread);
      armR.rotation.set(p.arm + stride * 0.25 + typing * Math.sin(t * 14 + 2) * 0.1, 0, p.spread);
      head.rotation.set(p.headX + typing * Math.sin(t * 2.3) * 0.04, glance, p.headZ);
      root.position.y = this.walking ? Math.abs(Math.cos(t * 9)) * 0.05 : 0;
      const blink = sleeping || (!still && (t % 4) < 0.12);
      for (const eye of eyes) eye.scale.y = blink ? 0.15 : 1;

      const turn = this.walking ? this.heading : 0;
      const diff = Math.atan2(Math.sin(turn - root.rotation.y), Math.cos(turn - root.rotation.y));
      root.rotation.y += diff * (1 - Math.exp(-dt * 10));

      this.desk.glow.color.set(working ? '#7dd3fc' : '#475569');
      this.desk.lamp.intensity = working ? 1.4 + (still ? 0 : Math.sin(t * 7) * 0.2) : 0;

      const thinking = working && Boolean(this.bubble?.ready);
      if (this.bubble) this.bubble.sprite.visible = thinking;

      if ((working || sleeping) && !thinking && !still && (this.emit -= dt) < 0) {
        const at = root.position.clone().add(new THREE.Vector3(working ? 0.45 : 0.3, working ? 1.6 : 1.45, working ? 0.4 : 0.6));
        if (working) float(this.look.icons[Math.floor(Math.random() * this.look.icons.length)], at, 0.65);
        else float('Z', at, 0.4);
        this.emit = working ? 1.6 + Math.random() : 1.3;
      }
    }

    updateTag(width, height) {
      const compact = width > 0 && width <= MOBILE_STAGE_WIDTH;
      const note = { arriving: ' 출근 중', leaving: ' 퇴근 중', away: ' 퇴근' }[this.place]
        ?? (this.state === 'working' ? '' : this.state === 'paused' ? ' ⏸' : ' 💤');
      if (compact) {
        // 모바일(좁은 캔버스): 이름 말풍선이 서로 겹쳐 캐릭터를 가리므로 작은 상태 점만 찍습니다
        if (this.tag.textContent !== '') this.tag.textContent = '';
        const cls = this.place === 'away' ? 'off' : (this.state === 'working' ? 'working' : 'sleeping');
        const want = `office-tag compact ${cls}`;
        if (this.tag.className !== want) this.tag.className = want;
      } else {
        if (this.tag.textContent !== this.name + note) this.tag.textContent = this.name + note;
        const want = `office-tag${this.place === 'away' ? ' off' : ''}`;
        if (this.tag.className !== want) this.tag.className = want;
      }
      // 생각 말풍선(사진)도 좁은 화면에서는 작게 줄여 이웃을 가리지 않게 합니다
      if (this.bubble) this.bubble.sprite.scale.setScalar(compact ? 1.0 : 1.5);
      const at = (this.place === 'away' ? this.seat : this.body.root.position).clone();
      at.y = this.place === 'away' ? 1.15 : this.place === 'desk' && this.state !== 'working' ? 1.6 : 1.95;
      at.project(camera);
      const half = this.tag.offsetWidth / 2;
      const x = Math.min(Math.max((at.x + 1) / 2 * width, half + 2), width - half - 2);
      const anchor = compact ? '-50%' : '-100%';
      this.tag.style.transform = `translate(${x}px, ${(1 - at.y) / 2 * height}px) translate(-50%, ${anchor})`;
    }
  }

  const workers = initialStaff.map((info, i) => new Worker(info, i));

  // ---- 포터가 건넨 사진·동영상 패킷: 포터 책상에서 대상 직원 책상으로 포물선을 그리며 날아갑니다
  const packets = [];
  const HANDOFF_MAX_AGE_MS = 60 * 1000;   // 너무 오래된 전달(탭을 다시 열었을 때 등)은 애니메이션을 생략
  let lastHandoff = (initialHandoffs || []).reduce((max, h) => Math.max(max, Number(h && h.id) || 0), 0);

  const packetTextures = new Map();
  function packetEmojiTexture(kind) {
    if (!packetTextures.has(kind)) {
      const c = Object.assign(document.createElement('canvas'), { width: 128, height: 128 });
      const g = c.getContext('2d');
      const video = kind === 'video';
      g.fillStyle = video ? '#ede9fe' : '#fce7f3';
      g.beginPath();
      g.roundRect(8, 8, 112, 112, 24);
      g.fill();
      g.lineWidth = 7;
      g.strokeStyle = video ? '#7c3aed' : '#db2777';
      g.stroke();
      g.font = 'bold 64px "Segoe UI Emoji", "Apple Color Emoji", "Noto Color Emoji", sans-serif';
      g.textAlign = 'center';
      g.textBaseline = 'middle';
      g.fillText(video ? '🎬' : '🖼️', 64, 68);
      const t = new THREE.CanvasTexture(c);
      t.colorSpace = THREE.SRGBColorSpace;
      packetTextures.set(kind, t);
    }
    return packetTextures.get(kind);
  }

  function loadPacketThumb(packet, photoId, kind) {
    const img = new Image();
    img.onload = () => {
      if (!packet.alive) return;
      const c = Object.assign(document.createElement('canvas'), { width: 128, height: 128 });
      const g = c.getContext('2d');
      g.fillStyle = '#ffffff';
      g.beginPath();
      g.roundRect(4, 4, 120, 120, 24);
      g.fill();
      g.save();
      g.beginPath();
      g.roundRect(10, 10, 108, 108, 20);
      g.clip();
      const s = Math.max(108 / img.naturalWidth, 108 / img.naturalHeight);
      g.drawImage(img, 64 - img.naturalWidth * s / 2, 64 - img.naturalHeight * s / 2,
        img.naturalWidth * s, img.naturalHeight * s);
      g.restore();
      g.lineWidth = 7;
      g.strokeStyle = kind === 'video' ? '#7c3aed' : '#db2777';
      g.beginPath();
      g.roundRect(4, 4, 120, 120, 24);
      g.stroke();
      g.font = 'bold 34px "Segoe UI Emoji", "Apple Color Emoji", "Noto Color Emoji", sans-serif';
      g.textAlign = 'center';
      g.textBaseline = 'middle';
      g.fillText(kind === 'video' ? '🎬' : '🖼️', 98, 98);
      const t = new THREE.CanvasTexture(c);
      t.colorSpace = THREE.SRGBColorSpace;
      if (!packet.alive) { t.dispose(); return; }
      packet.material.map = t;
      packet.material.needsUpdate = true;
      packet.thumb = t;
    };
    img.src = `/api/photos/${photoId}/image?size=s`;
  }

  function spawnHandoff(handoff) {
    const from = workers.find((w) => w.key === handoff.from);
    const targets = (handoff.to || []).map((key) => workers.find((w) => w.key === key)).filter(Boolean);
    if (!from || !targets.length) return;
    const kind = handoff.kind === 'video' ? 'video' : 'photo';
    targets.forEach((target, i) => {
      const start = new THREE.Vector3(from.seat.x, 1.05, from.seat.z + SEAT_BACK);
      const end = new THREE.Vector3(target.seat.x, 1.05, target.seat.z + SEAT_BACK);
      const material = new THREE.SpriteMaterial({ map: packetEmojiTexture(kind), transparent: true, depthWrite: false });
      const sprite = new THREE.Sprite(material);
      sprite.position.copy(start);
      sprite.scale.setScalar(0.01);
      scene.add(sprite);
      const packet = {
        sprite, material, start, end, kind, alive: true, thumb: null,
        age: 0, delay: i * 0.15, duration: 0.9,
        arc: 1.4 + start.distanceTo(end) * 0.12,
      };
      packets.push(packet);
      if (handoff.photo_id) loadPacketThumb(packet, handoff.photo_id, kind);   // 사진이 있으면 미리보기로 바꿉니다
    });
  }

  // ---- 자리 누르기
  const raycaster = new THREE.Raycaster();
  function workerAt(ev) {
    const r = renderer.domElement.getBoundingClientRect();
    raycaster.setFromCamera(new THREE.Vector2((ev.clientX - r.left) / r.width * 2 - 1, 1 - (ev.clientY - r.top) / r.height * 2), camera);
    return raycaster.intersectObjects(workers.map((w) => w.hit))[0]?.object.userData.worker;
  }
  renderer.domElement.addEventListener('pointermove', (ev) => {
    const w = workerAt(ev);
    renderer.domElement.style.cursor = w ? 'pointer' : '';
    renderer.domElement.title = w ? `${w.name} 업무 보고 (${w.role})` : '';
  });
  renderer.domElement.addEventListener('click', (ev) => {
    const w = workerAt(ev);
    if (w) openStaffReport(w.key);   // 바로 부르지 않고 업무 보고 팝업부터
  });

  // ---- 그리기
  let width = 0;
  let height = 0;
  function resize() {
    const w = stage.clientWidth;
    const h = stage.clientHeight;
    if (!w || !h || (w === width && h === height)) return;
    width = w;
    height = h;
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    camera.fov = 2 * Math.atan(Math.tan(22.6 * Math.PI / 180) / camera.aspect) * 180 / Math.PI;   // 어떤 비율에서도 방의 폭이 다 보이게
    camera.updateProjectionMatrix();
  }
  new ResizeObserver(resize).observe(stage);

  let running = false;
  let last = 0;
  let time = 0;
  let light = 1;
  function frame(now) {
    if (!running) return;
    requestAnimationFrame(frame);
    if (now - last < FRAME_MS - 4) return;
    const dt = Math.min((now - last) / 1000, 0.1);
    last = now;
    time += dt;
    resize();

    for (const w of workers) w.animate(dt, time);

    for (let i = packets.length - 1; i >= 0; i--) {
      const pk = packets[i];
      pk.age += dt;
      const t = (pk.age - pk.delay) / pk.duration;
      if (t < 0) { pk.sprite.visible = false; continue; }
      pk.sprite.visible = true;
      const u = Math.min(1, t);
      pk.sprite.position.lerpVectors(pk.start, pk.end, u);
      pk.sprite.position.y += Math.sin(Math.PI * u) * pk.arc;   // 포물선
      const grow = Math.min(1, u * 7);
      const shrink = u > 0.86 ? Math.max(0.2, 1 - (u - 0.86) / 0.14) : 1;
      pk.sprite.scale.setScalar(0.85 * grow * shrink);
      if (t >= 1) {
        pk.alive = false;
        scene.remove(pk.sprite);
        if (pk.thumb) pk.thumb.dispose();
        pk.material.dispose();
        packets.splice(i, 1);
        float('✨', pk.end.clone().add(new THREE.Vector3(0, 0.55, 0)), 0.5);   // 도착 반짝
      }
    }

    const nearDoor = workers.some((w) => w.walking && Math.abs(w.body.root.position.x - DOOR.x) < 1.6);
    const open = nearDoor ? -1.5 : 0;
    doorPivot.rotation.y += (open - doorPivot.rotation.y) * (1 - Math.exp(-dt * 8));

    // 모두 퇴근하면 불을 어둡게
    const target = workers.some((w) => w.place !== 'away') ? 1 : 0.45;
    light += (target - light) * (1 - Math.exp(-dt * 2));
    ambient.intensity = 1.6 * light;
    sun.intensity = 2 * light;

    const d = new Date();
    minuteHand.rotation.z = -d.getMinutes() / 60 * Math.PI * 2;
    hourHand.rotation.z = -((d.getHours() % 12) + d.getMinutes() / 60) / 12 * Math.PI * 2;

    for (let i = floaters.length - 1; i >= 0; i--) {
      const f = floaters[i];
      f.age += dt / 2.4;
      f.sprite.position.y += dt * 0.4;
      f.sprite.position.x += Math.sin(time * 2 + f.sway) * dt * 0.12;
      f.sprite.material.opacity = Math.min(1, f.age * 6) * Math.min(1, (1 - f.age) * 2);
      if (f.age >= 1) {
        scene.remove(f.sprite);
        f.sprite.material.dispose();
        floaters.splice(i, 1);
      }
    }

    renderer.render(scene, camera);
    for (const w of workers) w.updateTag(width, height);
  }

  return {
    update(staff, handoffs = []) {
      let order = 0;
      for (const w of workers) {
        const info = staff.find((s) => s.key === w.key);
        if (info) {
          w.set(info.state, info.state !== w.state ? order++ : 0);
          w.think(info.photo_id ?? null);
        }
      }
      if (!Array.isArray(handoffs) || !handoffs.length) return;
      const maxId = handoffs.reduce((max, h) => Math.max(max, Number(h && h.id) || 0), 0);
      if (maxId < lastHandoff) lastHandoff = 0;   // 서버가 다시 시작해 번호가 1부터 다시 시작한 경우
      for (const h of handoffs) {
        if (!h || typeof h.id !== 'number' || h.id <= lastHandoff) continue;
        lastHandoff = h.id;
        if (reducedMotion.matches) continue;   // 움직임 줄이기 설정이면 생략
        if (h.at && Date.now() - new Date(h.at).getTime() > HANDOFF_MAX_AGE_MS) continue;
        spawnHandoff(h);
      }
    },
    setRunning(on) {
      if (on === running) return;
      running = on;
      if (on) {
        last = performance.now();
        requestAnimationFrame(frame);
      }
    },
  };
}
