/* Authentication form controllers (login, register, forgot password, reset password). */
window.loginForm = function loginForm() {
  return {
    identifier: '',
    password: '',
    loading: false,
    error: '',
    async submit() {
      if (this.loading) return;
      this.loading = true;
      this.error = '';
      try {
        const ts = document.querySelector('[name="cf-turnstile-response"]')?.value || null;
        await window.Metadata.apiFetch('/api/v1/auth/login', {
          method: 'POST',
          json: { identifier: this.identifier, password: this.password, cf_turnstile_response: ts },
        });
        window.location.href = '/';
      } catch (e) {
        this.error = e.message;
        if (window.turnstile) try { window.turnstile.reset(); } catch {}
      } finally {
        this.loading = false;
      }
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
    async submit() {
      if (this.loading) return;
      this.loading = true;
      this.error = '';
      try {
        const ts = document.querySelector('[name="cf-turnstile-response"]')?.value || null;
        await window.Metadata.apiFetch('/api/v1/auth/register', {
          method: 'POST',
          json: { email: this.email, username: this.username, password: this.password, cf_turnstile_response: ts },
        });
        window.location.href = '/';
      } catch (e) {
        this.error = e.message;
        if (window.turnstile) try { window.turnstile.reset(); } catch {}
      } finally {
        this.loading = false;
      }
    },
  };
};

window.forgotPasswordForm = function forgotPasswordForm() {
  return {
    email: '',
    msg: '',
    err: '',
    loading: false,
    async submit() {
      if (this.loading) return;
      this.loading = true;
      this.err = '';
      this.msg = '';
      try {
        const res = await window.Metadata.apiFetch('/api/v1/auth/forgot-password', {
          method: 'POST',
          json: { email: this.email },
        });
        this.msg = res.message;
      } catch (e) {
        this.err = e.message;
      } finally {
        this.loading = false;
      }
    },
  };
};

window.resetPasswordForm = function resetPasswordForm() {
  const boot = window.Metadata.readJsonScript('auth-reset-boot', { token: '' });
  return {
    token: boot.token || '',
    password: '',
    msg: '',
    err: '',
    loading: false,
    async submit() {
      if (this.loading) return;
      this.loading = true;
      this.err = '';
      this.msg = '';
      try {
        const res = await window.Metadata.apiFetch('/api/v1/auth/reset-password', {
          method: 'POST',
          json: { token: this.token, password: this.password },
        });
        this.msg = res.message;
      } catch (e) {
        this.err = e.message;
      } finally {
        this.loading = false;
      }
    },
  };
};
