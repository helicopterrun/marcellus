// /tuning/masks: day/night switch and overlay layer toggles.
(function () {
  "use strict";
  var view = document.querySelector(".mk-view");
  if (!view) return;

  document.querySelectorAll("button[data-regime]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var reg = btn.getAttribute("data-regime");
      document.querySelectorAll("button[data-regime]").forEach(function (b) {
        b.classList.toggle("active", b === btn);
      });
      view.querySelectorAll("[data-regime]").forEach(function (el) {
        el.hidden = el.getAttribute("data-regime") !== reg;
      });
    });
  });

  document.querySelectorAll("input[data-layer]").forEach(function (box) {
    box.addEventListener("change", function () {
      var layer = box.getAttribute("data-layer");
      view.querySelectorAll('[data-layer="' + layer + '"]').forEach(function (el) {
        el.classList.toggle("mk-off", !box.checked);
      });
    });
  });
})();
