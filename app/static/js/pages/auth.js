/* Authentication form controllers (login, register, forgot password, reset password). */
(() => {
  // A message can sit above the fold of a phone, so the focus goes to it and a screen reader hears it.
  // x-show reveals in a later task, and a hidden element cannot take the focus: wait for the next frames.
  function focusOn(form, ref) {
    const nextFrame = window.requestAnimationFrame;
    form.$nextTick(() => nextFrame(() => nextFrame(() => form.$refs[ref]?.focus())));
  }

  // A field the API rejects comes as a list, which apiFetch cannot put into words.
  function refusal(e) {
    const rejected = e.data?.detail;
    if (!Array.isArray(rejected) || !rejected.length) return e.message;
    const field = String(rejected[0].loc?.at(-1) || '');
    if (field === 'token') return 'This reset link is not complete. Request a new one.';
    return `${field.charAt(0).toUpperCase()}${field.slice(1)}: ${rejected[0].msg}`;
  }

  /* One POST at a time. A refusal is shown in the form, and what was typed stays. */
  async function send(form, url, body, done) {
    if (form.loading) return;
    form.loading = true;
    form.error = '';
    form.message = '';
    try {
      done(await window.Metadata.apiFetch(url, { method: 'POST', json: body }));
    } catch (e) {
      form.error = refusal(e);
      // A solved security check is spent, so the next attempt needs a new one.
      if (window.turnstile) try { window.turnstile.reset(); } catch {}
      focusOn(form, 'error');
    } finally {
      form.loading = false;
    }
  }

  const turnstileToken = () => window.document?.querySelector('[name="cf-turnstile-response"]')?.value || null;
  const openWorkspace = () => { window.location.href = '/'; };

  window.loginForm = function loginForm() {
    return {
      identifier: '',
      password: '',
      loading: false,
      error: '',
      submit() {
        const body = { identifier: this.identifier, password: this.password, cf_turnstile_response: turnstileToken() };
        return send(this, '/api/v1/auth/login', body, openWorkspace);
      },
    };
  };

  window.registerForm = function registerForm() {
    return {
      email: '',
      username: '',
      password: '',
      loading: false,
      error: '',
      submit() {
        const body = {
          email: this.email,
          username: this.username,
          password: this.password,
          cf_turnstile_response: turnstileToken(),
        };
        return send(this, '/api/v1/auth/register', body, openWorkspace);
      },
    };
  };

  window.forgotPasswordForm = function forgotPasswordForm() {
    return {
      email: '',
      sent: false,
      message: '',
      error: '',
      loading: false,
      submit() {
        return send(this, '/api/v1/auth/forgot-password', { email: this.email }, (res) => {
          this.message = res.message;
          this.sent = true;
          focusOn(this, 'sent');
        });
      },
    };
  };

  window.resetPasswordForm = function resetPasswordForm() {
    return {
      token: new URLSearchParams(window.location.hash.slice(1)).get('token') || '',
      password: '',
      message: '',
      error: '',
      loading: false,
      submit() {
        const body = { token: this.token, password: this.password };
        return send(this, '/api/v1/auth/reset-password', body, (res) => { this.message = res.message; });
      },
    };
  };
})();
