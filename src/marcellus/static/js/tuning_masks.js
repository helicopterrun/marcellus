// /tuning/masks: day/night switch, overlay layer toggles, apply/disable/remove.
(function () {
  "use strict";
  var view = document.querySelector(".mk-view") || document.createElement("div");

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

  function post(url, body, btn) {
    var msg = btn.parentNode.querySelector(".mk-msg");
    btn.disabled = true;
    if (msg) msg.textContent = "Working…";
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify(body),
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (!r.ok) {
          var d = data && data.detail;
          throw new Error((d && d.message) || "HTTP " + r.status);
        }
        return data;
      });
    }).then(function () {
      var params = new URLSearchParams(location.search);
      params.set("t", String(Date.now()));  // past the page cache
      location.search = params.toString();
    }).catch(function (err) {
      btn.disabled = false;
      if (msg) msg.textContent = err.message;
    });
  }

  document.querySelectorAll(".mk-apply").forEach(function (btn) {
    btn.addEventListener("click", function () {
      post("/tuning/masks/apply", {
        camera: btn.getAttribute("data-camera"),
        proposal: btn.getAttribute("data-proposal"),
        coordinates: JSON.parse(btn.getAttribute("data-coordinates")),
      }, btn);
    });
  });

  document.querySelectorAll(".mk-state").forEach(function (btn) {
    btn.addEventListener("click", function () {
      post("/tuning/masks/actions/" + btn.getAttribute("data-action"),
        { state: btn.getAttribute("data-state") }, btn);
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
