/* MountyTech theme loader. Put it in <head> so the right theme is set before the page paints.
   The choice is saved as "mt-theme" in the browser, so every MountyTech app on the same site
   (mountytechwv.github.io) shares it: switch in one app, the others follow.
   Values: "denarii-forged" (dark, default), "harbor-light" (light), "auto" (match the device). */
(function () {
  var KEY = "mt-theme", THEMES = ["denarii-forged", "harbor-light", "auto"];
  var mq = window.matchMedia ? matchMedia("(prefers-color-scheme: light)") : null;
  function choice() { var t = null; try { t = localStorage.getItem(KEY); } catch (e) {} return THEMES.indexOf(t) >= 0 ? t : "denarii-forged"; }
  function resolve(t) { return t === "auto" ? (mq && mq.matches ? "harbor-light" : "denarii-forged") : t; }
  function apply() {
    var t = resolve(choice());
    document.documentElement.setAttribute("data-theme", t);
    var m = document.querySelector('meta[name="theme-color"]');
    if (m) m.content = t === "harbor-light" ? "#C9D2DC" : "#0B0B0C";
    document.dispatchEvent(new CustomEvent("mt-theme-change", { detail: t }));
  }
  apply();
  if (mq && mq.addEventListener) mq.addEventListener("change", function () { if (choice() === "auto") apply(); });
  /* Another tab or app on the same site switched themes: follow it */
  addEventListener("storage", function (e) { if (e.key === KEY) apply(); });
  window.MTTheme = {
    list: [["denarii-forged", "Denarii Forged (dark)"], ["harbor-light", "Harbor Light (light)"], ["auto", "Match my device"]],
    get: choice,
    current: function () { return resolve(choice()); },
    set: function (t) { try { localStorage.setItem(KEY, t); } catch (e) {} apply(); }
  };
})();
