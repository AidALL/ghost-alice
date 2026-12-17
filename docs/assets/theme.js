(() => {
  const root = document.documentElement;
  const key = "ghostAliceTheme";

  function readTheme() {
    try {
      const choice = localStorage.getItem(key);
      return ["light", "dark"].includes(choice) ? choice : "system";
    } catch {
      return "system";
    }
  }

  // Choose the palette before the browser loads the page styles.
  root.dataset.theme = readTheme();

  document.addEventListener("DOMContentLoaded", () => {
    const buttons = document.querySelectorAll("[data-theme-choice]");

    function applyTheme(choice) {
      root.dataset.theme = choice;
      for (const button of buttons) {
        button.setAttribute("aria-pressed", String(button.dataset.themeChoice === choice));
      }
    }

    applyTheme(root.dataset.theme);
    for (const button of buttons) {
      button.addEventListener("click", () => {
        applyTheme(button.dataset.themeChoice);
        try {
          localStorage.setItem(key, root.dataset.theme);
        } catch {
          // The current page can still switch themes without storage.
        }
      });
    }

    window.addEventListener("pageshow", (event) => {
      if (event.persisted) applyTheme(readTheme());
    });
  });
})();
