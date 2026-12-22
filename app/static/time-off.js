(() => {
  document.querySelectorAll('[data-delete-blackout]').forEach(form => {
    form.addEventListener('submit', event => {
      if (!window.confirm('Delete this blackout? Existing time-off requests and approvals will be kept.')) {
        event.preventDefault();
      }
    });
  });
  const blackout = document.querySelector('[data-blackout-form]');
  if (blackout) {
    const allStands = blackout.elements.all_stands;
    if (allStands) {
      function updateStands() {
        blackout.querySelectorAll('[name="locations"]').forEach(input => {
          input.disabled = allStands.checked;
        });
      }
      allStands.addEventListener('change', updateStands);
      updateStands();
    }
  }
  const form = document.querySelector('[data-time-off-form]');
  if (!form) return;
  const full = form.elements.full_day;
  const first = form.elements.first;
  const last = form.elements.last;
  const multiple = form.elements.multiple_days;
  const from = form.elements.from;
  const to = form.elements.to;
  const fullDates = JSON.parse(form.dataset.fullDates);
  const warning = form.querySelector('[data-blackout-warning]');
  const submit = form.querySelector('button');
  function checkBlackout() {
    const end = multiple.checked && last.value ? last.value : first.value;
    const blocked = fullDates.find(item => first.value && first.value <= item.day && item.day <= end &&
      (full.checked || (!from.value && !to.value) ||
       ((from.value || '00:00') < item.end && (to.value || '24:00') > item.start)));
    warning.hidden = !blocked;
    warning.textContent = blocked ? blocked.message : '';
    submit.disabled = Boolean(blocked);
  }
  let dirty = false;
  document.addEventListener('input', () => { dirty = true; });
  document.addEventListener('change', () => { dirty = true; });
  function update(event) {
    if (event && event.target === multiple && multiple.checked) full.checked = true;
    if (event && event.target === full && !full.checked) multiple.checked = false;
    form.querySelector('[data-time-off-last]').hidden = !multiple.checked;
    form.querySelector('[data-first-day-label]').textContent = multiple.checked ? 'First day' : 'Day';
    last.disabled = !multiple.checked;
    last.required = multiple.checked;
    from.disabled = to.disabled = full.checked;
    form.querySelector('[data-partial-times]').hidden = full.checked;
    from.required = to.required = !full.checked;
    last.min = first.value || first.min;
    checkBlackout();
    to.min = from.value;
    to.setCustomValidity(!full.checked && from.value && to.value && to.value <= from.value
      ? 'End time must be after start time.' : '');
  }
  form.addEventListener('input', update);
  form.addEventListener('change', update);
  update();
  form.addEventListener('submit', event => {
    checkBlackout();
    if (submit.disabled) {event.preventDefault(); return;}
    submit.disabled = true;
    submit.textContent = 'Checking your request…';
    form.setAttribute('aria-busy', 'true');
  });
  window.addEventListener('pageshow', () => {
    submit.textContent = 'Submit request';
    checkBlackout();
    form.removeAttribute('aria-busy');
  });
  if (document.querySelector('[data-requests-processing]')) {
    function refresh() {
      if (dirty) return; // Never discard a draft request or blackout edit.
      if (document.visibilityState === 'visible') window.location.reload();
      else window.setTimeout(refresh, 5000);
    }
    window.setTimeout(refresh, 5000);
  }
})();

document.querySelectorAll('.blackout-stand[data-stand]').forEach(stand => {
  const retry = stand.querySelector('[data-retry-counts]');
  if (!retry) return;
  const rows = stand.querySelectorAll('[data-usage]');
  const query = new URLSearchParams({location: stand.dataset.stand});
  let loading = false;
  async function loadCounts() {
    if (loading || !stand.open) return;
    loading = true;
    retry.hidden = true;
    rows.forEach(row => {
      if (row.textContent !== '—') return;
      row.textContent = '…';
      row.title = 'Checking capacity';
    });
    try {
      const started = Date.now();
      while (stand.open) {
        const response = await fetch('/time-off/blackouts/counts?' + query, {cache: 'no-store'});
        if (!response.ok) throw new Error();
        const counts = await response.json();
        rows.forEach(row => {
          if (response.status === 202 && !counts[row.dataset.usage]) return;
          const {used, maximum, unavailable, approved, both} = counts[row.dataset.usage];
          const remaining = maximum - used;
          const status = remaining > 0 ? remaining + ' remaining' :
            remaining === 0 ? 'Full' : (-remaining) + ' over cap';
          row.textContent = String(used);
          row.title = status + ' · Unavailable all day: ' + unavailable +
            ' · Approved time off: ' + approved + (both ? ' · In both groups: ' + both : '');
        });
        if (response.status !== 202) break;
        if (Date.now() - started > 600000) throw new Error();
        await new Promise(resolve => setTimeout(resolve, 5000));
      }
    } catch {
      rows.forEach(row => {
        if (row.textContent !== '…') return;
        row.textContent = '—';
        row.title = 'Couldn’t verify counts. Try again shortly.';
      });
      retry.hidden = false;
    } finally {
      loading = false;
    }
  }
  stand.addEventListener('toggle', loadCounts);
  retry.addEventListener('click', loadCounts);
  loadCounts();
});
