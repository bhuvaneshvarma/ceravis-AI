(function () {
  try {
    var de = document.documentElement;
    de.classList.add("cv-shell");
    if (localStorage.getItem("cv-sidebar-collapsed") === "1")
      de.classList.add("cv-shell-collapsed");
    localStorage.removeItem("cv-session");     // an older version's note: unused now
  } catch (e) {}
})();

(function () {
  var m = location.pathname.match(/^(\/[^/]+)\/ui(?:\/|$)/);
  var PREFIX = (m && m[1]) || "";
  window.CERAVIS_PREFIX = PREFIX;
  // The sign-in page, wherever a page sits (the same /<edge_id> through the tunnel).
  window.CERAVIS_LOGIN = PREFIX + "/ui/login.html";
  // The SERVER decides who is signed in (api/auth): a page opens only for a
  // signed-in browser, and when its gate answers 401 {signin: true} this
  // browser's session has ended (idle, another sign-in, a removal) — go to the
  // sign-in page, with the reason when the server gives one. Any other 401 (a
  // wrong reboot password, a cloud check) is the page's own business.
  var signInPage = /(?:login|welcome)\.html$/.test(location.pathname);

  function signedOut(r) {
    return r.clone().json().then(function (b) { return b && b.signin === true ? b : null; },
                                 function () { return null; });
  }

  function needs(p) {
    return p === "/api" || p.indexOf("/api/") === 0;
  }

  var _fetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    if (PREFIX && typeof input === "string" && input.charAt(0) === "/" && needs(input)) {
      input = PREFIX + input;
    }
    return _fetch(input, init).then(function (r) {
      if (r.status !== 401 || signInPage) return r;
      return signedOut(r).then(function (out) {
        if (out) {
          try { if (out.reason) sessionStorage.setItem("cv-signout-reason", out.reason); } catch (e) {}
          location.replace(window.CERAVIS_LOGIN);
        }
        return r;
      });
    });
  };
})();
