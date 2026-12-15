// Studio: drag-and-drop upload with progress, and live status chips for videos still processing.
(function () {
  var csrf = document.querySelector('meta[name="csrf-token"]').content;
  var form = document.getElementById('upload-form');
  var input = document.getElementById('video');
  var zone = document.getElementById('dropzone');
  var pill = document.getElementById('file-pill');
  var nameEl = document.getElementById('file-name');
  var sizeEl = document.getElementById('file-size');
  var clearBtn = document.getElementById('file-clear');
  var errEl = document.getElementById('upload-error');
  var submit = document.getElementById('upload-submit');
  var progress = document.getElementById('upload-progress');
  var bar = document.getElementById('upload-bar');
  var statusEl = document.getElementById('upload-status');
  var picked = null;

  function fmtSize(bytes) {
    if (bytes < 1024 * 1024) return Math.max(1, Math.round(bytes / 1024)) + ' KB';
    return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
  }
  function showError(msg) {
    errEl.textContent = msg;
    errEl.hidden = !msg;
  }
  function setFile(file) {
    picked = file || null;
    showError('');
    zone.classList.toggle('has-file', !!picked);
    pill.hidden = !picked;
    if (picked) {
      nameEl.textContent = picked.name;
      sizeEl.textContent = fmtSize(picked.size);
    } else {
      input.value = '';
    }
  }

  if (form) {
    input.addEventListener('change', function () { setFile(input.files[0]); });
    clearBtn.addEventListener('click', function () { setFile(null); input.focus(); });

    ['dragenter', 'dragover'].forEach(function (ev) {
      zone.addEventListener(ev, function (e) { e.preventDefault(); zone.classList.add('is-over'); });
    });
    ['dragleave', 'drop'].forEach(function (ev) {
      zone.addEventListener(ev, function (e) { e.preventDefault(); zone.classList.remove('is-over'); });
    });
    zone.addEventListener('drop', function (e) {
      var file = e.dataTransfer && e.dataTransfer.files[0];
      if (file) setFile(file);
    });

    form.addEventListener('submit', function (e) {
      e.preventDefault();
      if (!picked) { showError('Choose a video to upload.'); input.focus(); return; }
      showError('');
      var data = new FormData(form);
      data.set('video', picked, picked.name);

      var xhr = new XMLHttpRequest();
      xhr.open('POST', form.action);
      xhr.setRequestHeader('X-CSRF-Token', csrf);
      xhr.upload.addEventListener('progress', function (ev) {
        if (!ev.lengthComputable) return;
        var pct = Math.round((ev.loaded / ev.total) * 100);
        bar.style.width = pct + '%';
        statusEl.textContent = pct < 100 ? 'Uploading… ' + pct + '%' : 'Checking the video…';
      });
      xhr.addEventListener('load', function () {
        var body = {};
        try { body = JSON.parse(xhr.responseText); } catch (err) {}
        if (xhr.status === 201 && body.url) { window.location.href = body.url; return; }
        if (xhr.status === 401) { window.location.reload(); return; }
        done(body.error || 'Upload failed (' + xhr.status + '). Please try again.');
      });
      xhr.addEventListener('error', function () { done('Upload failed: check your connection and try again.'); });

      submit.disabled = true;
      progress.hidden = false;
      bar.style.width = '0%';
      statusEl.textContent = 'Uploading…';
      xhr.send(data);
    });
  }

  function done(msg) {
    submit.disabled = false;
    progress.hidden = true;
    showError(msg);
  }

  // Live status for tiles still queued or running.
  var tiles = Array.prototype.slice.call(document.querySelectorAll('[data-poll]'));
  if (!tiles.length) return;
  var labels = { done: 'Ready', failed: 'Failed', queued: 'Queued' };
  function poll() {
    tiles = tiles.filter(function (tile) { return tile.hasAttribute('data-poll'); });
    if (!tiles.length) return;
    Promise.all(tiles.map(function (tile) {
      return fetch(tile.getAttribute('data-poll'), { credentials: 'same-origin' })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (job) {
          if (!job) return;
          var chip = tile.querySelector('[data-status]');
          chip.className = 'status status-' + job.status;
          chip.textContent = job.status === 'running'
            ? (job.stage ? job.stage_name + ' · ' + job.stage + '/' + (job.stages ? job.stages.length : 7) : 'Starting')
            : labels[job.status];
          if (job.status === 'done' || job.status === 'failed') tile.removeAttribute('data-poll');
        })
        .catch(function () {});
    })).then(function () { setTimeout(poll, 4000); });
  }
  setTimeout(poll, 3000);
})();
