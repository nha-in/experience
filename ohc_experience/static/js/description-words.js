// A live word count under a box with a minimum. The server applies the same
// rule: only text that was changed must reach it, so an imported description
// left as it was still saves.
(() => {
  const words = text => text.split(/\s+/).filter(Boolean);

  function update(box) {
    const min = Number(box.dataset.minWords);
    const count = words(box.value).length;
    const untouched = words(box.value).join(' ') === words(box.defaultValue).join(' ');
    const hint = document.getElementById(`${box.id}_helptext`);
    if (hint) hint.textContent = `At least ${min} words. ${count} so far.`;
    box.setCustomValidity(
      untouched || count >= min ? '' : `Write at least ${min} words. This has ${count}.`,
    );
  }

  const updateAll = () => document.querySelectorAll('textarea[data-min-words]').forEach(update);

  // Form media runs again whenever HTMX swaps a form in, so listen only once.
  if (!window.descriptionWordsListening) {
    window.descriptionWordsListening = true;
    document.addEventListener('input', event => {
      if (event.target.matches('textarea[data-min-words]')) update(event.target);
    });
    document.addEventListener('DOMContentLoaded', updateAll);
  }
  updateAll();
})();
