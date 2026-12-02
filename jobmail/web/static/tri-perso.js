// L25 — Tri perso, revue UX M1 : après « Marquer comme traité » (POST puis 303), la page
// revient à la même position de défilement, met le focus sur l'élément suivant (ancre posée
// par le serveur) et fait lire le message de confirmation (role="status").
// Sans JavaScript, l'ancre suffit : le navigateur défile jusqu'à l'élément suivant.
(() => {
  const KEY = "jobmail.tri-perso.scroll";
  const params = new URLSearchParams(window.location.search);

  // Avant chaque envoi d'un formulaire de la page : retenir la position.
  document.querySelectorAll(".perso-page form.perso-form").forEach((form) => {
    form.addEventListener("submit", () => {
      try { sessionStorage.setItem(KEY, String(window.scrollY)); } catch (_) { /* privé */ }
    });
  });

  const close = document.querySelector("[data-perso-toast-close]");
  const toast = document.getElementById("perso-statut");
  if (close && toast) {
    close.addEventListener("click", () => {
      toast.hidden = true;
      document.querySelector(".perso-page")?.classList.remove("has-perso-toast");
    });
  }

  // L26 : pendant un tri, le bandeau suit la progression ; à la fin, la page se recharge
  // pour montrer le bilan et les nouveaux éléments.
  const running = document.querySelector("[data-perso-running]");
  if (running) {
    const runId = running.getAttribute("data-perso-running");
    const text = running.querySelector("[data-perso-run-text]");
    const poll = async () => {
      let state = null;
      try {
        const resp = await fetch("/api/tri-perso/statut", { cache: "no-store" });
        if (resp.ok) state = await resp.json();
      } catch (_) { /* serveur arrêté : on réessaie */ }
      if (state && (!state.running || String(state.run_id) !== runId)) {
        window.location.reload();
        return;
      }
      if (state && text) {
        const icon = text.querySelector("i");
        text.textContent = " " + state.text;
        if (icon) text.prepend(icon);
        const bar = running.querySelector("[data-perso-progress]");
        if (bar && state.percent !== null) {
          bar.value = state.percent;
          bar.textContent = state.percent + " %";
        }
      }
      window.setTimeout(poll, 5000);
    };
    window.setTimeout(poll, 5000);
  }

  if (!params.has("fait")) return;
  let saved = null;
  try {
    saved = sessionStorage.getItem(KEY);
    sessionStorage.removeItem(KEY);
  } catch (_) { /* privé */ }

  const targetId = decodeURIComponent(window.location.hash.slice(1));
  const target = targetId ? document.getElementById(targetId) : null;
  if ("scrollRestoration" in window.history) window.history.scrollRestoration = "manual";

  function place() {
    if (saved !== null) window.scrollTo(0, Number(saved) || 0);
    if (!target) return;
    if (!target.hasAttribute("tabindex")) target.setAttribute("tabindex", "-1");
    // Position gardée : l'élément suivant prend la place de celui qui vient de partir.
    target.focus({ preventScroll: saved !== null });
    // … sauf s'il est hors de l'écran ou sous le message (fin de liste, autre section).
    const rect = target.getBoundingClientRect();
    const covered = toast && !toast.hidden ? toast.getBoundingClientRect().height + 16 : 0;
    if (rect.top < 0 || rect.top > window.innerHeight - covered - 40) {
      target.scrollIntoView({ block: "center" });
    }
  }
  place();
  // Le navigateur défile vers l'ancre au chargement complet : on repasse après lui.
  if (document.readyState === "complete") window.setTimeout(place, 0);
  else window.addEventListener("load", () => window.setTimeout(place, 0), { once: true });

  // Un message présent au chargement n'est pas toujours lu : on le repose dans la zone live.
  const status = document.querySelector("[data-perso-status]");
  if (status && status.textContent.trim()) {
    const text = status.textContent.trim();
    status.textContent = "";
    window.setTimeout(() => { status.textContent = text; }, 150);
  }

  // Un rechargement ne doit pas redire le message : l'adresse redevient /tri-perso.
  window.history.replaceState(null, "", window.location.pathname + window.location.hash);
})();
