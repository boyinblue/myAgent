/* myAgent 아카이브 대시보드 — 라이트 / 다크 테마 토글
 *
 * - 저장 키: localStorage 'myagent_theme' ('light' | 'dark')
 * - 저장값이 없으면 prefers-color-scheme 을 따릅니다.
 * - <head> 에서 동기 실행되어 첫 페인트 전에 document.documentElement.dataset.theme 을 정합니다 (FOUC 방지).
 * - 토글 시 data-theme · <meta name="theme-color"> · 버튼 아이콘/aria-label 을 함께 맞춥니다.
 */
(function () {
  'use strict';

  var STORAGE_KEY = 'myagent_theme';
  var THEME_COLORS = { light: '#f6f7f9', dark: '#0d1117' };
  var root = document.documentElement;

  function readStored() {
    try {
      var value = window.localStorage.getItem(STORAGE_KEY);
      return (value === 'light' || value === 'dark') ? value : null;
    } catch (e) {
      return null;
    }
  }

  function systemTheme() {
    try {
      return (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) ? 'dark' : 'light';
    } catch (e) {
      return 'light';
    }
  }

  function current() {
    return root.dataset.theme === 'dark' ? 'dark' : 'light';
  }

  function syncChrome(theme) {
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', THEME_COLORS[theme] || THEME_COLORS.light);
    var btn = document.getElementById('themeToggle');
    if (btn) {
      var nextLabel = theme === 'dark' ? '라이트 모드로 전환' : '다크 모드로 전환';
      btn.textContent = theme === 'dark' ? '☀️' : '🌙';
      btn.setAttribute('aria-label', nextLabel);
      btn.setAttribute('title', nextLabel);
      btn.setAttribute('aria-pressed', theme === 'dark' ? 'true' : 'false');
    }
  }

  function apply(theme, persist) {
    var next = theme === 'dark' ? 'dark' : 'light';
    root.dataset.theme = next;
    if (persist) {
      try { window.localStorage.setItem(STORAGE_KEY, next); } catch (e) { /* 저장소 차단 시 이번 세션만 */ }
    }
    syncChrome(next);
  }

  // 첫 페인트 전에 테마 결정 — 저장값 우선, 없으면 시스템 설정.
  var stored = readStored();
  var initial = stored || systemTheme();
  root.dataset.theme = initial;

  window.MyAgentTheme = {
    key: STORAGE_KEY,
    get: current,
    set: function (theme) { apply(theme, true); },
    toggle: function () { apply(current() === 'dark' ? 'light' : 'dark', true); }
  };
  window.toggleTheme = function () { window.MyAgentTheme.toggle(); };

  // 시스템 설정이 바뀌면 저장값이 없는 사용자만 따라갑니다.
  try {
    var mq = window.matchMedia('(prefers-color-scheme: dark)');
    if (mq && mq.addEventListener) {
      mq.addEventListener('change', function (event) {
        if (!readStored()) apply(event.matches ? 'dark' : 'light', false);
      });
    }
  } catch (e) { /* matchMedia 미지원 환경 무시 */ }

  function initChrome() { syncChrome(current()); }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initChrome);
  } else {
    initChrome();
  }
})();
