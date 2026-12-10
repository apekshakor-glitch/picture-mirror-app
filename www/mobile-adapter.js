/**
 * DaRI AI Mobile & Desktop Helper
 *
 * Provides native device helpers (haptics, hardware back-button, optional backend server URL routing)
 * without mock authentication or local auth bypasses.
 */

(function () {
  const STORAGE_KEY_SERVER_URL = "dariai_server_url";

  const originalFetch = window.fetch.bind(window);
  window.fetch = async function (resource, init) {
    const url = typeof resource === "string" ? resource : (resource && resource.url) || "";
    if (!url.startsWith("/api/")) {
      return originalFetch(resource, init);
    }

    const customServer = localStorage.getItem(STORAGE_KEY_SERVER_URL);
    if (customServer && customServer.startsWith("http")) {
      const fullUrl = customServer.replace(/\/+$/, "") + url;
      const opts = Object.assign({ credentials: "include" }, init);
      return originalFetch(fullUrl, opts);
    }

    return originalFetch(resource, init);
  };

  window.DaRIMobile = {
    isNative: !!window.Capacitor || navigator.userAgent.includes("wv") || navigator.userAgent.includes("Android"),
    vibrate: function (duration = 15) {
      if (navigator.vibrate) {
        try { navigator.vibrate(duration); } catch (e) {}
      }
    },
    setServerUrl: function (url) {
      if (!url) localStorage.removeItem(STORAGE_KEY_SERVER_URL);
      else localStorage.setItem(STORAGE_KEY_SERVER_URL, url.trim());
    },
    getServerUrl: function () {
      return localStorage.getItem(STORAGE_KEY_SERVER_URL) || "";
    }
  };

  document.addEventListener("backbutton", function (e) {
    e.preventDefault();
    const activeScreen = document.querySelector(".screen.active");
    if (!activeScreen) return;
    if (activeScreen.id === "screen-wings") {
      if (window.Capacitor && window.Capacitor.Plugins && window.Capacitor.Plugins.App) {
        window.Capacitor.Plugins.App.exitApp();
      }
    } else {
      const backBtn = activeScreen.querySelector(".back-link, [data-back]");
      if (backBtn) {
        backBtn.click();
      } else if (typeof showScreen === "function") {
        showScreen("wings");
      }
    }
  }, false);
})();
