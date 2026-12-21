(() => {
  const stand = document.getElementById('review-stand');
  function filter() {
    for (const group of document.querySelectorAll('.review-group')) {
      let count = 0;
      for (const row of group.querySelectorAll('[data-stand]')) {
        row.hidden = Boolean(stand.value && row.dataset.stand !== stand.value);
        if (!row.hidden) count++;
      }
      group.querySelector('[data-count]').textContent = count;
      group.querySelector('[data-empty]').hidden = count !== 0;
    }
  }
  stand.addEventListener('change', filter);
  window.addEventListener('pageshow', filter);
  filter();
})();
