/* Toing Web — progressive enhancement only.
   Every action still works without this file (forms post normally); the
   script adds live suggestions, favourite toggles, no-reload add-to-cart,
   cart badge sync and GPS. */
(function () {
  "use strict";

  var money = function (value) {
    var number = Number(value) || 0;
    return "₹" + number.toLocaleString("en-IN", {
      maximumFractionDigits: 2,
      minimumFractionDigits: number % 1 ? 2 : 0,
    });
  };

  function toast(message, kind) {
    var box = document.getElementById("toasts");
    if (!box) return;
    var el = document.createElement("div");
    el.className = "toast " + (kind || "info");
    el.textContent = message;
    box.appendChild(el);
    setTimeout(function () { el.classList.add("out"); }, 3200);
    setTimeout(function () { el.remove(); }, 3600);
  }

  document.querySelectorAll("#toasts .toast").forEach(function (el) {
    setTimeout(function () { el.classList.add("out"); }, 4200);
    setTimeout(function () { el.remove(); }, 4600);
  });

  // ---------------------------------------------------------------- suggestions
  function attachSuggest(input) {
    var form = input.closest("form");
    var wrap = form && form.parentNode;
    if (!wrap || !wrap.classList.contains("search-wrap")) return;

    var panel = document.createElement("div");
    panel.className = "suggest";
    panel.hidden = true;
    wrap.appendChild(panel);
    var timer = null;
    var active = -1;
    var items = [];

    function close() {
      panel.hidden = true;
      active = -1;
    }

    function render(list) {
      panel.innerHTML = "";
      list.forEach(function (s) {
        var button = document.createElement("button");
        button.type = "button";
        button.className = "suggest-item";
        var text = document.createElement("span");
        text.className = "suggest-text";
        text.textContent = s.text;
        button.appendChild(text);
        if (s.tag) {
          var tag = document.createElement("small");
          tag.textContent = s.tag;
          button.appendChild(tag);
        }
        button.addEventListener("click", function () {
          input.value = s.text;
          close();
          form.submit();
        });
        panel.appendChild(button);
      });
      panel.hidden = list.length === 0;
      active = -1;
    }

    input.addEventListener("input", function () {
      var q = input.value.trim();
      clearTimeout(timer);
      if (q.length < 2) {
        items = [];
        close();
        return;
      }
      timer = setTimeout(function () {
        fetch("/api/suggest?q=" + encodeURIComponent(q), {
          headers: { "X-Requested-With": "fetch" },
          credentials: "same-origin",
        })
          .then(function (response) { return response.json(); })
          .then(function (data) {
            items = (data && data.suggestions) || [];
            render(items);
          })
          .catch(close);
      }, 220);
    });

    input.addEventListener("keydown", function (event) {
      if (panel.hidden) return;
      var buttons = panel.querySelectorAll(".suggest-item");
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        var step = event.key === "ArrowDown" ? 1 : -1;
        active = Math.max(0, Math.min(buttons.length - 1, active + step));
        buttons.forEach(function (button, index) {
          button.classList.toggle("on", index === active);
        });
      } else if (event.key === "Enter" && active >= 0 && buttons[active]) {
        event.preventDefault();
        buttons[active].click();
      } else if (event.key === "Escape") {
        close();
      }
    });

    input.addEventListener("blur", function () {
      setTimeout(close, 120);
    });
  }

  document.querySelectorAll('.search-pill input[name="q"]').forEach(attachSuggest);

  // ---------------------------------------------------------------- favourites
  document.querySelectorAll("form.fav-form").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (!window.fetch || !window.FormData) return;
      event.preventDefault();
      var button = form.querySelector(".fav-btn");
      fetch(form.action, {
        method: "POST",
        headers: { "X-Requested-With": "fetch" },
        body: new FormData(form),
        credentials: "same-origin",
      })
        .then(function (response) { return response.json(); })
        .then(function (data) {
          if (!data || !data.ok) throw new Error("Could not save that");
          if (button) {
            button.classList.toggle("on", !!data.added);
            button.setAttribute("aria-pressed", data.added ? "true" : "false");
            button.setAttribute("aria-label", data.added ? "Remove from favourites" : "Save to favourites");
          }
          toast(data.added ? "Saved to favourites" : "Removed from favourites", "ok");
          if (data.added && window.location.pathname === "/favorites") return;
          if (!data.added && window.location.pathname === "/favorites") {
            setTimeout(function () { window.location.reload(); }, 600);
          }
        })
        .catch(function (error) { toast(error.message, "err"); });
    });
  });

  // ---------------------------------------------------------------- cart badge
  function cartTab() {
    return document.querySelector('.tabbar a[href$="/cart"]');
  }

  function setBar(count, total) {
    var badge = document.querySelector("[data-tab-badge]");
    var tab = cartTab();
    if (!count) {
      if (badge) badge.remove();
    } else if (badge) {
      badge.textContent = count;
    } else if (tab) {
      badge = document.createElement("i");
      badge.className = "tab-badge";
      badge.setAttribute("data-tab-badge", "");
      badge.textContent = count;
      tab.appendChild(badge);
    }
    document.querySelectorAll("[data-cart-count]").forEach(function (el) {
      el.textContent = count + (count === 1 ? " item" : " items");
    });
    document.querySelectorAll("[data-cart-total]").forEach(function (el) {
      el.textContent = money(total);
    });
    if (!count) {
      var bar = document.getElementById("cartBar");
      if (bar) bar.remove();
      document.body.classList.remove("with-cta");
    }
  }

  // ---------------------------------------------------------------- add to cart
  document.querySelectorAll("form.add-form").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (!window.fetch || !window.FormData) return; // plain post fallback
      event.preventDefault();
      var button = form.querySelector("button[type=submit]");
      if (!button || button.disabled) return;
      button.disabled = true;
      fetch(form.action, {
        method: "POST",
        headers: { "X-Requested-With": "fetch" },
        body: new FormData(form),
        credentials: "same-origin",
      })
        .then(function (response) { return response.json(); })
        .then(function (data) {
          if (!data || !data.ok) throw new Error((data && data.error) || "Could not add");
          button.dataset.qty = data.qty;
          button.classList.add("in");
          button.textContent = data.qty + " in cart";
          if (data.reset) toast("Started a new cart from " + data.restaurant, "info");
          setBar(data.count, data.total);
        })
        .catch(function (error) {
          toast(error.message, "err");
        })
        .then(function () { button.disabled = false; });
    });
  });

  // ---------------------------------------------------------------- location GPS
  document.querySelectorAll("[data-geo]").forEach(function (button) {
    button.addEventListener("click", function () {
      if (!navigator.geolocation) {
        toast("This browser has no location support.", "err");
        return;
      }
      var label = button.textContent;
      button.disabled = true;
      button.textContent = "Locating…";
      navigator.geolocation.getCurrentPosition(
        function (position) {
          fetch("/api/location", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              lat: position.coords.latitude,
              lng: position.coords.longitude,
            }),
          })
            .then(function (response) { return response.json(); })
            .then(function (data) {
              if (data && data.ok) {
                window.location.href = "/";
                return;
              }
              throw new Error((data && data.error) || "Location not saved");
            })
            .catch(function (error) {
              button.disabled = false;
              button.textContent = label;
              toast(error.message, "err");
            });
        },
        function () {
          button.disabled = false;
          button.textContent = label;
          toast("Location permission denied — pick an area instead.", "err");
        },
        { enableHighAccuracy: true, timeout: 10000, maximumAge: 60000 }
      );
    });
  });

  // ---------------------------------------------------------------- address import
  document.querySelectorAll("[data-import]").forEach(function (button) {
    button.addEventListener("click", function () {
      var row = button.closest(".import-row");
      var input = row && row.querySelector("[data-import-url]");
      var form = button.closest("form");
      var message = form && form.querySelector("[data-import-msg]");
      var url = (input && input.value || "").trim();

      function say(text, bad) {
        if (!message) return;
        message.hidden = false;
        message.textContent = text;
        message.classList.toggle("warn", !!bad);
      }

      if (!url) {
        say("Paste a share link first.", true);
        return;
      }
      if (!window.fetch) {
        say("This browser cannot import a link.", true);
        return;
      }
      button.disabled = true;
      say("Reading the link…");
      fetch("/api/resolve-link", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Requested-With": "fetch" },
        body: JSON.stringify({ url: url }),
        credentials: "same-origin",
      })
        .then(function (response) { return response.json(); })
        .then(function (data) {
          if (!data || !data.ok) throw new Error((data && data.error) || "Link could not be read");
          if (!form) return;
          function fill(name, value) {
            var field = form.querySelector('[name="' + name + '"]');
            if (field && value) field.value = value;
          }
          fill("area", data.text || data.area);
          fill("city", data.city);
          fill("pincode", data.pincode);
          say("Address filled — add the house / flat number to finish.", false);
          var house = form.querySelector('[name="house"]');
          if (house) house.focus();
        })
        .catch(function (error) { say(error.message, true); })
        .then(function () { button.disabled = false; });
    });
  });

  // ---------------------------------------------------------------- digits only
  document.querySelectorAll('input[inputmode="numeric"]').forEach(function (input) {
    input.addEventListener("input", function () {
      var cleaned = input.value.replace(/\D/g, "");
      if (cleaned !== input.value) input.value = cleaned;
    });
  });
})();
