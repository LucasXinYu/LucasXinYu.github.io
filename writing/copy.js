// Reading the examples never depends on JavaScript or clipboard access.
if (navigator.clipboard && navigator.clipboard.writeText) {
  document.querySelectorAll('.snippet').forEach((snippet) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = 'Copy';
    button.setAttribute('aria-live', 'polite');
    const code = snippet.querySelector('code');
    let reset;
    button.addEventListener('click', async () => {
      clearTimeout(reset);
      try {
        await navigator.clipboard.writeText(code.textContent);
        button.textContent = 'Copied';
      } catch {
        const selection = window.getSelection();
        selection.selectAllChildren(code);
        button.textContent = 'Selected for copying';
      }
      reset = setTimeout(() => { button.textContent = 'Copy'; }, 1800);
    });
    snippet.querySelector('.code-bar').append(button);
  });
}
