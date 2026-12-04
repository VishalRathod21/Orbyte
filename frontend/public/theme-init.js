// Applies the saved theme before first paint. An external file, not an inline script, so the
// production CSP can stay script-src 'self'. The preference is not sensitive (dark/light/system).
(function () {
  try {
    var pref = window.localStorage.getItem("nexus.theme");
    var theme =
      pref === "light" || pref === "dark"
        ? pref
        : pref === "system" && window.matchMedia("(prefers-color-scheme: light)").matches
          ? "light"
          : "dark";
    document.documentElement.setAttribute("data-theme", theme);
  } catch (e) {
    document.documentElement.setAttribute("data-theme", "dark");
  }
})();
