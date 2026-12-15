// Job page: live progress while processing; soundtrack switch and narration script while playing.
(function () {
  // Confirm destructive forms.
  Array.prototype.forEach.call(document.querySelectorAll('form[data-confirm]'), function (f) {
    f.addEventListener('submit', function (e) {
      if (!window.confirm(f.getAttribute('data-confirm'))) e.preventDefault();
    });
  });

  function clock(seconds) {
    seconds = Math.round(seconds || 0);
    var m = Math.floor(seconds / 60), s = seconds % 60, h = Math.floor(m / 60);
    if (h) { m = m % 60; return h + ':' + String(m).padStart(2, '0') + ':' + String(s).padStart(2, '0'); }
    return m + ':' + String(s).padStart(2, '0');
  }

  // ---------------------------------------------------------------- progress
  var card = document.getElementById('progress');
  if (card) {
    var api = card.getAttribute('data-api');
    var steps = card.querySelectorAll('.step');
    var bar = document.getElementById('overall-bar');
    var statusEl = document.getElementById('progress-status');
    var liveWrap = document.getElementById('live-wrap');
    var list = document.getElementById('live-list');
    var shown = list.children.length;
    var failures = 0;

    var render = function (job) {
      if (job.status === 'done' || job.status === 'failed') { window.location.reload(); return; }
      var stage = job.status === 'running' ? job.stage : 0;
      Array.prototype.forEach.call(steps, function (li) {
        var n = Number(li.getAttribute('data-step'));
        li.classList.toggle('is-done', n < stage);
        li.classList.toggle('is-active', n === stage);
      });

      // Describe (stage 4) is most of the wait, so it gets most of the bar.
      var weights = [0.07, 0.09, 0.12, 0.52, 0.12, 0.05, 0.03];
      var pct = 0;
      for (var i = 0; i < stage - 1; i++) pct += weights[i];
      var described = job.slots ? job.slots.length : 0;
      var done = job.windows_done || 0, total = job.windows_total || 0;
      if (stage === 4 && total) pct += weights[3] * (done / total);
      bar.style.width = Math.round(pct * 100) + '%';

      var text;
      if (job.status === 'queued') {
        text = 'Waiting to start' + (job.queue_position ? ' · ' + job.queue_position + ' ahead' : '') + '…';
      } else if (stage === 1) text = 'Finding scene changes…';
      else if (stage === 2) text = 'Listening for dialogue to find the pauses…';
      else if (stage === 3) text = 'Watching and listening to the whole video…';
      else if (stage === 4) text = total
        ? 'Writing the narration for pause ' + Math.min(done + 1, total) + ' of ' + total + '…'
        : 'Writing the narration…';
      else if (stage === 5) text = 'Recording ' + described + ' line' + (described === 1 ? '' : 's') + ' of narration…';
      else text = 'Mixing the narration into the soundtrack…';
      if (statusEl.textContent !== text) statusEl.textContent = text;

      for (; shown < described; shown++) {
        var slot = job.slots[shown];
        var li = document.createElement('li');
        var chip = document.createElement('span');
        chip.className = 'time-chip';
        chip.textContent = clock(slot.start);
        var span = document.createElement('span');
        span.textContent = slot.text;
        li.appendChild(chip);
        li.appendChild(span);
        list.appendChild(li);
      }
      liveWrap.hidden = shown === 0;
    };

    var poll = function () {
      fetch(api, { credentials: 'same-origin' })
        .then(function (r) {
          if (r.status === 401) { window.location.reload(); throw new Error('signed out'); }
          return r.json();
        })
        .then(function (job) { failures = 0; render(job); setTimeout(poll, 2000); })
        .catch(function () { failures++; setTimeout(poll, Math.min(30000, 2000 * Math.pow(2, failures))); });
    };
    poll();
  }

  // ---------------------------------------------------------------- player
  var player = document.getElementById('player');
  if (!player) return;
  var hint = document.getElementById('player-hint');
  var radios = document.querySelectorAll('.segmented [role="radio"]');
  var baseHint = hint ? hint.textContent : '';
  // The video download follows the soundtrack switch, and its label says which file it is.
  var download = document.getElementById('download-video');
  var downloadLabel = document.getElementById('download-video-label');

  function choose(btn, focus) {
    if (btn.getAttribute('aria-checked') === 'true') return;
    var time = player.currentTime, playing = !player.paused;
    Array.prototype.forEach.call(radios, function (r) {
      var on = r === btn;
      r.setAttribute('aria-checked', String(on));
      r.tabIndex = on ? 0 : -1;
    });
    player.src = btn.getAttribute('data-src');
    player.addEventListener('loadedmetadata', function once() {
      player.removeEventListener('loadedmetadata', once);
      player.currentTime = time;
      if (playing) player.play().catch(function () {});
    });
    var described = btn === radios[0];
    if (hint) {
      hint.textContent = described ? baseHint : 'Playing the original, without audio description.';
    }
    if (download) {
      download.href = download.getAttribute(described ? 'data-described' : 'data-original');
      if (downloadLabel) downloadLabel.textContent = described ? 'Described video' : 'Original video';
    }
    if (focus) btn.focus();
  }
  Array.prototype.forEach.call(radios, function (r, i) {
    r.tabIndex = i === 0 ? 0 : -1;
    r.addEventListener('click', function () { choose(r); });
    r.addEventListener('keydown', function (e) {
      if (['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].indexOf(e.key) === -1) return;
      e.preventDefault();
      choose(radios[(i + 1) % radios.length], true);
    });
  });

  var lines = Array.prototype.slice.call(document.querySelectorAll('.script-line'));
  lines.forEach(function (line) {
    line.addEventListener('click', function () {
      player.currentTime = Math.max(0, Number(line.getAttribute('data-start')) - 0.25);
      player.play().catch(function () {});
    });
  });
  Array.prototype.forEach.call(document.querySelectorAll('.timeline-event'), function (event) {
    event.addEventListener('click', function () {
      player.currentTime = Math.max(0, Number(event.getAttribute('data-start')));
      player.play().catch(function () {});
      player.scrollIntoView({ block: 'center', behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
    });
  });
  var current = null;
  player.addEventListener('timeupdate', function () {
    var t = player.currentTime, active = null;
    for (var i = 0; i < lines.length; i++) {
      var s = Number(lines[i].getAttribute('data-start')), e = Number(lines[i].getAttribute('data-end'));
      if (t >= s && t < e + 0.3) { active = lines[i]; break; }
    }
    if (active === current) return;
    if (current) current.removeAttribute('aria-current');
    current = active;
    if (active) {
      active.setAttribute('aria-current', 'true');
      var box = active.closest('.script');
      if (box && box.scrollHeight > box.clientHeight) {
        var top = active.offsetTop - box.offsetTop - 12;
        box.scrollTo({ top: top, behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
      }
    }
  });
})();
