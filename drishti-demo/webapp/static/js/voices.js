// Voice page: play the sample in each voice, and choose the one new videos use.
(function () {
  var csrf = document.querySelector('meta[name="csrf-token"]').getAttribute('content');
  var text = document.getElementById('sample-text');
  var chars = document.getElementById('sample-chars');
  var temp = document.getElementById('temperature');
  var tempOut = document.getElementById('temperature-out');
  var errorEl = document.getElementById('voice-error');
  var audio = document.getElementById('preview-audio');
  var custom = document.getElementById('custom-voice');
  var resetBtn = document.getElementById('reset-voice');
  var samples = document.querySelectorAll('#sample-picker [role="radio"]');
  var cache = {};          // "voice|temperature|text" -> object URL
  var cacheOrder = [];
  var playingBtn = null;
  var pending = null;      // AbortController of the preview being fetched

  function showError(message) {
    errorEl.textContent = message || '';
    errorEl.hidden = !message;
  }

  function voiceOf(li) {
    return li.classList.contains('custom') ? custom.value.trim() : li.getAttribute('data-voice');
  }

  // ------------------------------------------------------------ sample text
  function countChars() { chars.textContent = text.value.length; }
  text.addEventListener('input', function () {
    countChars();
    Array.prototype.forEach.call(samples, function (b) {
      b.setAttribute('aria-checked', String(b.getAttribute('data-text') === text.value));
    });
  });
  countChars();
  Array.prototype.forEach.call(samples, function (btn, i) {
    btn.tabIndex = i === 0 ? 0 : -1;
    btn.addEventListener('click', function () {
      Array.prototype.forEach.call(samples, function (b) {
        var on = b === btn;
        b.setAttribute('aria-checked', String(on));
        b.tabIndex = on ? 0 : -1;
      });
      text.value = btn.getAttribute('data-text');
      countChars();
    });
    btn.addEventListener('keydown', function (e) {
      var step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
      if (!step) return;
      e.preventDefault();
      var next = samples[(i + step + samples.length) % samples.length];
      next.click();
      next.focus();
    });
  });
  temp.addEventListener('input', function () { tempOut.textContent = Number(temp.value).toFixed(2); });

  // ------------------------------------------------------------ playback
  function stop() {
    if (pending) { pending.abort(); pending = null; }
    audio.pause();
    if (playingBtn) playingBtn.classList.remove('is-playing', 'is-loading');
    playingBtn = null;
  }
  audio.addEventListener('ended', stop);

  function remember(key, url) {
    cache[key] = url;
    cacheOrder.push(key);
    if (cacheOrder.length > 24) URL.revokeObjectURL(cache[cacheOrder.shift()]);
  }

  function play(btn, li) {
    var wasThis = playingBtn === btn;
    stop();
    if (wasThis) return;
    showError('');
    var voice = voiceOf(li);
    if (!voice) { showError('Type an Azure voice name first.'); custom.focus(); return; }
    var body = { voice: voice, text: text.value.trim(), temperature: Number(temp.value) };
    if (!body.text) { showError('Type something for the voice to read.'); text.focus(); return; }
    var key = [body.voice, li.getAttribute('data-hd') === '0' ? '' : body.temperature, body.text].join('|');
    playingBtn = btn;

    var start = function (url) {
      if (playingBtn !== btn) return;
      btn.classList.remove('is-loading');
      btn.classList.add('is-playing');
      audio.src = url;
      audio.play().catch(function () { stop(); });
    };
    if (cache[key]) { start(cache[key]); return; }

    btn.classList.add('is-loading');
    pending = window.AbortController ? new AbortController() : null;
    fetch('/api/voice-preview', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
      body: JSON.stringify(body),
      signal: pending ? pending.signal : undefined
    })
      .then(function (r) {
        if (r.status === 401) { window.location.reload(); throw new Error(''); }
        if (!r.ok) return r.json().then(function (d) { throw new Error(d.error || 'The preview failed.'); });
        return r.blob();
      })
      .then(function (blob) {
        pending = null;
        var url = URL.createObjectURL(blob);
        remember(key, url);
        start(url);
      })
      .catch(function (err) {
        if (err.name === 'AbortError') return;
        stop();
        showError(err.message || 'The preview failed. Try again.');
      });
  }

  // ------------------------------------------------------------ choosing
  function markCurrent(voice) {
    var matched = false;
    Array.prototype.forEach.call(document.querySelectorAll('.voice'), function (li) {
      var on = !li.classList.contains('custom') && li.getAttribute('data-voice') === voice;
      matched = matched || on;
      li.classList.toggle('is-current', on);
    });
    var customLi = document.querySelector('.voice.custom');
    customLi.classList.toggle('is-current', !matched);
    if (!matched) custom.value = voice;
  }

  function save(payload, btn) {
    showError('');
    if (btn) btn.disabled = true;
    fetch('/api/voice-settings', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
      body: JSON.stringify(payload)
    })
      .then(function (r) {
        if (r.status === 401) { window.location.reload(); throw new Error(''); }
        return r.json().then(function (d) {
          if (!r.ok) throw new Error(d.error || 'Could not save the voice.');
          return d;
        });
      })
      .then(function (d) {
        document.getElementById('current-name').textContent = d.info.label;
        document.getElementById('current-detail').textContent = d.info.hd
          ? 'expressiveness ' + Number(d.current.temperature).toFixed(2) : 'standard voice';
        document.getElementById('current-raw').textContent =
          d.current.voice + (d.current.custom ? '' : ' · deployment default');
        resetBtn.hidden = !d.current.custom;
        temp.value = d.current.temperature;
        tempOut.textContent = Number(d.current.temperature).toFixed(2);
        markCurrent(d.current.voice);
      })
      .catch(function (err) { if (err.message) showError(err.message); })
      .then(function () { if (btn) btn.disabled = false; });
  }

  Array.prototype.forEach.call(document.querySelectorAll('.voice'), function (li) {
    li.querySelector('.play-btn').addEventListener('click', function () { play(this, li); });
    li.querySelector('.use-btn').addEventListener('click', function () {
      var voice = voiceOf(li);
      if (!voice) { showError('Type an Azure voice name first.'); custom.focus(); return; }
      save({ voice: voice, temperature: Number(temp.value) }, this);
    });
  });
  custom.addEventListener('input', function () {
    var li = custom.closest('.voice');
    li.classList.remove('is-current');
    li.setAttribute('data-hd', /:DragonHD/.test(custom.value) ? '1' : '0');
  });
  resetBtn.addEventListener('click', function () { save({ reset: true }, resetBtn); });
})();
