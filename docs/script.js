(function () {
  'use strict';

  var root = document.documentElement;
  var THEME_KEY = 'orch-theme';
  var hasIO = 'IntersectionObserver' in window;

  function prefers(query) {
    return !!(window.matchMedia && window.matchMedia(query).matches);
  }

  // 1. Theme toggle
  function readTheme() {
    try { return localStorage.getItem(THEME_KEY); } catch (e) { return null; }
  }

  function saveTheme(theme) {
    try { localStorage.setItem(THEME_KEY, theme); } catch (e) { /* storage unavailable */ }
  }

  function applyTheme(theme) {
    root.setAttribute('data-theme', theme);
    var btn = document.querySelector('.theme-toggle');
    if (!btn) return;
    var dark = theme === 'dark';
    btn.setAttribute('aria-pressed', String(dark));
    btn.setAttribute('aria-label', dark ? 'Switch to light theme' : 'Switch to dark theme');
    btn.textContent = dark ? '☀️' : '🌙';
  }

  var saved = readTheme();
  applyTheme(saved === 'dark' || saved === 'light'
    ? saved
    : (prefers('(prefers-color-scheme: dark)') ? 'dark' : 'light'));

  var toggle = document.querySelector('.theme-toggle');
  if (toggle) {
    toggle.addEventListener('click', function () {
      var next = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      applyTheme(next);
      saveTheme(next);
    });
  }

  // 2. Copy buttons
  function fallbackCopy(text) {
    var ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    var ok = false;
    try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
    document.body.removeChild(ta);
    return ok ? Promise.resolve() : Promise.reject(new Error('copy failed'));
  }

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text).catch(function () {
        return fallbackCopy(text);
      });
    }
    return fallbackCopy(text);
  }

  document.querySelectorAll('.code-block').forEach(function (block) {
    var code = block.querySelector('code') || block.querySelector('pre');
    if (!code) return;
    var btn = document.createElement('button');
    btn.className = 'copy-btn';
    btn.type = 'button';
    btn.setAttribute('aria-label', 'Copy code');
    btn.textContent = 'Copy';
    var timer;
    btn.addEventListener('click', function () {
      copyText(code.textContent).then(function () {
        btn.classList.add('copied');
        btn.textContent = 'Copied';
        clearTimeout(timer);
        timer = setTimeout(function () {
          btn.classList.remove('copied');
          btn.textContent = 'Copy';
        }, 1500);
      }).catch(function () {
        btn.textContent = 'Failed';
        clearTimeout(timer);
        timer = setTimeout(function () { btn.textContent = 'Copy'; }, 1500);
      });
    });
    block.insertBefore(btn, block.firstChild);
  });

  // 3. Active nav link
  var sections = document.querySelectorAll('section.section[id]');
  var links = document.querySelectorAll('.site-nav a[href^="#"]');

  if (hasIO && sections.length && links.length) {
    var setActive = function (id) {
      links.forEach(function (a) {
        var match = a.getAttribute('href') === '#' + id;
        a.classList.toggle('active', match);
        if (match) a.setAttribute('aria-current', 'true');
        else a.removeAttribute('aria-current');
      });
    };
    var navObserver = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) setActive(entry.target.id);
      });
    }, { rootMargin: '-40% 0px -55% 0px' });
    sections.forEach(function (s) { navObserver.observe(s); });
  }

  // 4. Reveal on scroll
  if (hasIO && !prefers('(prefers-reduced-motion: reduce)')) {
    var targets = document.querySelectorAll('.section, .card');
    var revealObserver = new IntersectionObserver(function (entries, obs) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) {
          entry.target.classList.add('visible');
          obs.unobserve(entry.target);
        }
      });
    // threshold 0 so sections taller than the viewport still reveal
    }, { threshold: 0, rootMargin: '0px 0px -10% 0px' });
    targets.forEach(function (el) {
      el.classList.add('reveal');
      revealObserver.observe(el);
    });
  }
})();
