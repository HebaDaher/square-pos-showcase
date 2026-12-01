/* All page behaviour lives here (no inline scripts), so the site can use a strict
   Content-Security-Policy. Everything still works without JavaScript; this only adds comfort. */
(function () {
  "use strict";
  document.documentElement.classList.remove('no-js');
  document.documentElement.classList.add('js');

  // Phone menu: one button opens and closes the side menu
  var side = document.getElementById('side'), tog = document.querySelector('.menu-toggle');
  if (side && tog) tog.addEventListener('click', function () {
    var open = side.classList.toggle('open'); tog.setAttribute('aria-expanded', open ? 'true' : 'false');
  });

  // Tabs (Excel page): links to #id; without JavaScript every panel simply shows
  var tabs = document.querySelectorAll('[role=tab]');
  function showTab(id) {
    var found = false;
    tabs.forEach(function (t) { if (t.getAttribute('href') === '#' + id) found = true; });
    if (!found && tabs.length) id = tabs[0].getAttribute('href').slice(1);
    tabs.forEach(function (t) {
      var on = t.getAttribute('href') === '#' + id;
      t.setAttribute('aria-selected', on ? 'true' : 'false');
      var p = document.getElementById(t.getAttribute('aria-controls')); if (p) p.hidden = !on;
    });
  }
  if (tabs.length) {
    tabs.forEach(function (t) {
      t.addEventListener('click', function (e) {
        e.preventDefault(); var id = t.getAttribute('href').slice(1);
        history.replaceState(null, '', '#' + id); showTab(id); if (typeof markSub === 'function' && document.querySelector('a[data-sub]')) markSub();
      });
    });
    showTab(location.hash.slice(1));
    window.addEventListener('hashchange', function () { showTab(location.hash.slice(1)); });
  }

  // Side bar: mark the sub-page you're on (by address and #part); first one if none
  var subs = document.querySelectorAll('a[data-sub]');
  function markSub() {
    var here = location.pathname + location.hash, best = null;
    subs.forEach(function (a) {
      var u = new URL(a.href, location.href), path = u.pathname + u.hash;
      if (path === here) best = a;
      else if (!best && !u.hash && u.pathname === location.pathname) best = a;
    });
    if (!best) subs.forEach(function (a) { var u = new URL(a.href, location.href); if (!best && u.pathname === location.pathname) best = a; });
    subs.forEach(function (a) { var on = a === best; a.classList.toggle('is-on', on); if (on) a.setAttribute('aria-current', 'location'); else a.removeAttribute('aria-current'); });
  }
  if (subs.length) {
    markSub(); window.addEventListener('hashchange', markSub);
    subs.forEach(function (a) { a.addEventListener('click', function () {
      if (side) { side.classList.remove('open'); if (tog) tog.setAttribute('aria-expanded', 'false'); }
    }); });
  }

  // Show / hide password buttons next to every password box
  document.querySelectorAll('input[type=password]').forEach(function (inp) {
    var b = document.createElement('button');
    b.type = 'button'; b.className = 'pwtoggle'; b.textContent = 'Show';
    b.setAttribute('aria-label', 'Show password');
    b.addEventListener('click', function () {
      var show = inp.type === 'password';
      inp.type = show ? 'text' : 'password';
      b.textContent = show ? 'Hide' : 'Show';
      b.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
      inp.focus();
    });
    var wrap = document.createElement('span'); wrap.className = 'pwwrap';
    inp.parentNode.insertBefore(wrap, inp); wrap.appendChild(inp); wrap.appendChild(b);
  });

  // "Are you sure?" for forms that delete or disconnect things
  document.querySelectorAll('form[data-confirm]').forEach(function (f) {
    f.addEventListener('submit', function (e) {
      if (!window.confirm(f.getAttribute('data-confirm'))) { e.preventDefault(); e.stopImmediatePropagation(); }
    });
  });

  // Forms that need at least one ticked shop
  document.querySelectorAll('form[data-need-shop]').forEach(function (f) {
    f.addEventListener('submit', function (e) {
      if (!f.querySelector('input[name=shop]:checked')) {
        e.preventDefault(); e.stopImmediatePropagation();
        var m = f.querySelector('.formerr');
        if (m) { m.textContent = 'Please choose at least one shop.'; m.hidden = false; m.scrollIntoView({block: 'center'}); }
      }
    });
  });

  // Select all / clear for shop lists
  document.querySelectorAll('[data-check-all]').forEach(function (a) {
    a.addEventListener('click', function (e) {
      e.preventDefault();
      var on = a.getAttribute('data-check-all') === '1';
      document.querySelectorAll(a.getAttribute('data-target') + ' input[name=shop]').forEach(function (c) { c.checked = on; });
    });
  });

  // Day on/off switches the time box in Settings
  document.querySelectorAll('[data-toggles-time]').forEach(function (cb) {
    cb.addEventListener('change', function () {
      var t = cb.closest('tr').querySelector('input[type=time]'); if (t) t.disabled = !cb.checked;
    });
  });

  // No double clicks: a submitted form's button is disabled and says what's happening.
  // Download forms (data-download) are re-enabled after a few seconds, since the page stays.
  document.querySelectorAll('form').forEach(function (f) {
    f.addEventListener('submit', function (e) {
      if (e.defaultPrevented) return;
      if (f.dataset.busy === '1') { e.preventDefault(); return; }
      f.dataset.busy = '1';
      var btn = e.submitter || f.querySelector('button[type=submit], button:not([type])');
      if (btn) {
        btn.dataset.label = btn.textContent;
        btn.textContent = btn.getAttribute('data-busy') || 'Working…';
        setTimeout(function () { btn.disabled = true; }, 0);   // after the browser has sent the form
      }
      if (f.hasAttribute('data-download')) {
        setTimeout(function () {
          f.dataset.busy = ''; if (btn) { btn.disabled = false; btn.textContent = btn.dataset.label; }
        }, 4000);
      }
    });
  });

  // A field the browser rejects may sit inside a closed "Advanced" section: open it so the message shows
  document.addEventListener('invalid', function (e) {
    var d = e.target.closest && e.target.closest('details');
    while (d) { d.open = true; d = d.parentElement && d.parentElement.closest('details'); }
  }, true);

  // A choice that shows extra fields (Dashboard: "Compare with → Other dates…")
  document.querySelectorAll('select[data-reveals]').forEach(function (sel) {
    function sync() {
      var on = sel.value === sel.getAttribute('data-reveal-value');
      document.querySelectorAll(sel.getAttribute('data-reveals')).forEach(function (el) {
        el.hidden = !on; el.querySelectorAll('input').forEach(function (i) { i.disabled = !on; });
      });
    }
    sel.addEventListener('change', sync); sync();
  });

  // Selects that apply straight away (Dashboard shop / account)
  document.querySelectorAll('select[data-autosubmit]').forEach(function (sel) {
    sel.addEventListener('change', function () { if (sel.form) sel.form.submit(); });
  });

  // Chart: the numbers for a bar on hover / tap
  document.querySelectorAll('.chart-block').forEach(function (block) {
    var tip = block.querySelector('.chart-tip');
    if (!tip) return;
    function show(col) {
      block.querySelectorAll('.col.is-hover').forEach(function (c) { c.classList.remove('is-hover'); });
      col.classList.add('is-hover');
      var parts = col.getAttribute('data-tip').split('|');
      tip.textContent = '';
      parts.forEach(function (t, i) { var el = document.createElement(i ? 'div' : 'b'); el.textContent = t; tip.appendChild(el); });
      tip.hidden = false;
      var b = block.getBoundingClientRect(), r = col.getBoundingClientRect();
      var x = r.left - b.left + r.width / 2 - tip.offsetWidth / 2;
      x = Math.max(8, Math.min(x, b.width - tip.offsetWidth - 8));
      tip.style.left = x + 'px';
      tip.style.top = (r.top - b.top + 6) + 'px';
    }
    function hide() { tip.hidden = true; block.querySelectorAll('.col.is-hover').forEach(function (c) { c.classList.remove('is-hover'); }); }
    block.querySelectorAll('.col').forEach(function (col) {
      col.addEventListener('mouseenter', function () { show(col); });
      col.addEventListener('click', function () { show(col); });
    });
    block.querySelector('.bars').addEventListener('mouseleave', hide);
  });

  // Sales history import: follow each account's progress, show "Completed", then refresh the page once
  var imp = document.querySelector('[data-import-poll]');
  if (imp) {
    var url = imp.getAttribute('data-import-poll');
    (function tick() {
      fetch(url, {credentials: 'same-origin', cache: 'no-store'}).then(function (r) { return r.json(); }).then(function (d) {
        var busy = false;
        imp.querySelectorAll('li[data-acc]').forEach(function (li) {
          var p = d.accounts[li.getAttribute('data-acc')]; if (!p) return;
          li.setAttribute('data-state', p.state);
          var st = li.querySelector('.istatus'), bar = li.querySelector('.pbar'), fill = bar.querySelector('i');
          var label = document.createElement('span');
          if (p.state === 'queued') { label.className = 'st warn'; label.textContent = 'Waiting to start…'; busy = true; }
          else if (p.state === 'importing') { label.className = 'st info'; label.textContent = 'Importing… ' + p.pct + '%'; busy = true; }
          else if (p.state === 'done') { label.className = 'st ok'; label.textContent = 'Completed'; }
          else if (p.state === 'error') { label.className = 'st bad'; label.textContent = 'Stopped'; }
          st.textContent = ''; st.appendChild(label);
          if (p.state === 'done' && p.stored_from) st.appendChild(document.createTextNode(' · stored from ' + p.stored_from));
          if (p.state === 'error') st.appendChild(document.createTextNode(' · ' + p.message + ' — it will try again with the next collection'));
          bar.classList.toggle('on', p.state !== 'error');
          fill.style.width = p.pct + '%'; bar.setAttribute('aria-valuenow', p.pct);
        });
        if (busy || d.running) setTimeout(tick, 2000);
        else setTimeout(function () { location.reload(); }, 2500);     // everything finished: show the new dates
      }).catch(function () { setTimeout(tick, 4000); });
    })();
  }

  // While a sync runs, check every few seconds and reload when it's done
  var poll = document.querySelector('[data-poll]');
  if (poll) {
    (function check() {
      fetch(poll.getAttribute('data-poll'), {credentials: 'same-origin'})
        .then(function (r) { return r.json(); })
        .then(function (d) { if (!d.running) location.reload(); else setTimeout(check, 3000); })
        .catch(function () { setTimeout(check, 5000); });
    })();
  }
})();
