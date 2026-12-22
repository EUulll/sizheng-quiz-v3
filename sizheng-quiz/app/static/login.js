(function () {
  'use strict';

  var form = document.getElementById('login-form');
  var input = document.getElementById('passcode');
  var btn = document.getElementById('login-btn');
  var errorEl = document.getElementById('login-error');
  var noticeEl = document.getElementById('login-notice');
  if (!form || !input || !btn || !errorEl) return;

  var params = new URLSearchParams(window.location.search);
  var nextUrl = sanitizeNext(params.get('next'));
  var submitting = false;

  if (params.get('expired') === '1' && noticeEl) {
    noticeEl.textContent = '登录已过期，请重新输入口令';
    noticeEl.hidden = false;
  }

  function sanitizeNext(raw) {
    if (typeof raw !== 'string' || raw.length === 0) return '/';
    if (raw.charAt(0) !== '/') return '/';
    if (raw.charAt(1) === '/' || raw.charAt(1) === '\\') return '/';
    if (/[\u0000-\u001f\u007f\\]/.test(raw)) return '/';
    if (raw === '/login' || raw.indexOf('/login?') === 0 || raw.indexOf('/login/') === 0) return '/';
    return raw;
  }

  function setError(message) {
    errorEl.textContent = message || '';
  }

  function setSubmitting(on, busyText) {
    submitting = on;
    btn.disabled = on;
    input.readOnly = false;
    btn.textContent = on ? (busyText || '正在验证…') : '进入刷题';
    form.setAttribute('aria-busy', on ? 'true' : 'false');
  }

  function focusInput(select) {
    try {
      input.focus();
      if (select) input.select();
    } catch (e) { /* ignore */ }
  }

  input.addEventListener('input', function () {
    if (errorEl.textContent) setError('');
  });

  form.addEventListener('submit', function (event) {
    event.preventDefault();
    if (submitting) return;
    var passcode = input.value;
    if (!passcode) {
      setError('请输入口令');
      focusInput(false);
      return;
    }
    setError('');
    setSubmitting(true, '正在验证…');

    fetch('/api/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      credentials: 'same-origin',
      body: JSON.stringify({ passcode: passcode })
    }).then(function (res) {
      if (res.ok) {
        btn.textContent = '登录成功，正在进入…';
        input.readOnly = true;
        window.location.replace(nextUrl);
        return;
      }
      if (res.status === 401) {
        setSubmitting(false);
        setError('口令不正确，请重试');
        focusInput(true);
        return;
      }
      if (res.status === 429) {
        setSubmitting(false);
        setError('尝试次数过多，请稍后再试');
        focusInput(false);
        return;
      }
      setSubmitting(false);
      setError('登录失败，请稍后重试');
      focusInput(false);
    }).catch(function () {
      setSubmitting(false);
      setError('无法连接服务，请检查网络后重试');
      focusInput(false);
    });
  });

  focusInput(false);
})();
