const form = document.getElementById('login-form');
const usernameInput = document.getElementById('login-username');
const passwordInput = document.getElementById('login-password');
const codeField = document.getElementById('login-code-field');
const codeInput = document.getElementById('login-code');
const submitBtn = document.getElementById('login-submit');
const errorBox = document.getElementById('login-error');
const hint = document.getElementById('login-hint');
const tabs = document.querySelectorAll('.login-tab');
const twofaField = document.getElementById('login-2fa-field');
const twofaInput = document.getElementById('login-2fa-code');
const twofaBack = document.getElementById('login-2fa-back');
let mode = 'login';
let challenge = null; // se llena cuando la contraseña fue correcta y falta el código de la 2FA
const MIN_PASSWORD_LENGTH = 10; // debe coincidir con MIN_PASSWORD_LENGTH en server.py

function setMode(next) {
  mode = next;
  tabs.forEach((t) => t.classList.toggle('active', t.dataset.mode === mode));
  submitBtn.textContent = mode === 'login' ? 'Iniciar sesión' : 'Crear cuenta';
  passwordInput.autocomplete = mode === 'login' ? 'current-password' : 'new-password';
  codeField.style.display = mode === 'login' ? 'none' : 'flex';
  // El mínimo de 10 caracteres solo se exige al REGISTRAR — exigirlo
  // también al iniciar sesión bloquearía a cuentas ya existentes creadas
  // cuando el mínimo era 6, aunque su contraseña siga siendo válida.
  if (mode === 'register') {
    passwordInput.setAttribute('minlength', String(MIN_PASSWORD_LENGTH));
  } else {
    passwordInput.removeAttribute('minlength');
  }
  hint.textContent = mode === 'login'
    ? '¿No tienes cuenta? Usa "Crear cuenta" arriba.'
    : `Registro cerrado — pide el código de invitación a quien administra la plataforma. La contraseña debe tener al menos ${MIN_PASSWORD_LENGTH} caracteres.`;
  errorBox.classList.remove('visible');
}
tabs.forEach((t) => t.addEventListener('click', () => setMode(t.dataset.mode)));

// Segundo paso: oculta usuario y contraseña y pide el código. Solo existe mientras hay un «desafío» vigente.
function setTwofaStep(on) {
  challenge = on ? challenge : null;
  usernameInput.closest('.login-field').style.display = on ? 'none' : 'flex';
  passwordInput.closest('.login-field').style.display = on ? 'none' : 'flex';
  twofaField.style.display = on ? 'flex' : 'none';
  twofaBack.style.display = on ? 'block' : 'none';
  document.querySelector('.login-tabs').style.display = on ? 'none' : 'flex';
  hint.style.display = on ? 'none' : 'block';
  submitBtn.textContent = on ? 'Verificar' : (mode === 'login' ? 'Iniciar sesión' : 'Crear cuenta');
  if (on) { twofaInput.value = ''; twofaInput.focus(); } else { passwordInput.value = ''; }
}
twofaBack.addEventListener('click', () => { setTwofaStep(false); errorBox.classList.remove('visible'); });

function showError(message) {
  errorBox.textContent = message;
  errorBox.classList.add('visible');
  submitBtn.disabled = false;
}

function postJson(url, body) {
  return fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
    .then((resp) => resp.json().then((data) => ({ ok: resp.ok, data })));
}

form.addEventListener('submit', (e) => {
  e.preventDefault();
  errorBox.classList.remove('visible');
  submitBtn.disabled = true;
  if (challenge) {
    postJson('/api/login/2fa', { challenge, code: twofaInput.value.trim() })
      .then(({ ok, data }) => {
        if (!ok) {
          if (data.expired) { setTwofaStep(false); }
          throw new Error(data.error || 'No se pudo completar la operación.');
        }
        // Si entró con un código de recuperación, lo llevamos a Seguridad para que vea cuántos le quedan.
        if (data.recovery_used) { try { sessionStorage.setItem('pmh_goto', 'seguridad'); } catch (err) { /* sin almacenamiento */ } }
        window.location.href = '/';
      })
      .catch((err) => showError(err.message));
    return;
  }
  const endpoint = mode === 'login' ? '/api/login' : '/api/register';
  const body = { username: usernameInput.value.trim(), password: passwordInput.value };
  if (mode === 'register') body.code = codeInput.value.trim();
  postJson(endpoint, body)
    .then(({ ok, data }) => {
      if (!ok) throw new Error(data.error || 'No se pudo completar la operación.');
      if (data.needs_2fa) {
        challenge = data.challenge;
        submitBtn.disabled = false;
        setTwofaStep(true);
        return;
      }
      window.location.href = '/';
    })
    .catch((err) => showError(err.message));
});

// Si ya hay sesión activa, no tiene sentido mostrar el login.
fetch('/api/me').then((r) => r.json()).then((data) => {
  if (data.authenticated) window.location.href = '/';
});
