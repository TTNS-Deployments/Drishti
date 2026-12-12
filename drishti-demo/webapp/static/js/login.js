// Show / hide the password.
(function () {
  var toggle = document.getElementById('pw-toggle');
  var pass = document.getElementById('password');
  if (!toggle || !pass) return;
  toggle.addEventListener('click', function () {
    var show = pass.type === 'password';
    pass.type = show ? 'text' : 'password';
    toggle.setAttribute('aria-pressed', String(show));
    toggle.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
  });
  var err = document.getElementById('login-error');
  if (err) pass.focus();
})();
