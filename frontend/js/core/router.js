const routes = {
    "/overview": () => import("../pages/overview/index.js"),
    "/markets": () => import("../pages/markets/index.js"),
    "/trading": () => import("../pages/trading/index.js"),
    "/bots": () => import("../pages/bots/index.js"),
    "/analytics": () => import("../pages/analytics/index.js"),
    "/review": () => import("../pages/review/index.js"),
    "/help": () => import("../pages/help/index.js"),
    "/settings": () => import("../pages/settings/index.js"),
};

let activePage = null;

export async function navigate(path) {
    const normalized = path.startsWith("/help/") ? "/help" : routes[path] ? path : "/overview";
    if (activePage?.unmount) await activePage.unmount();
    document.querySelectorAll("[data-route]").forEach((link) => {
        const selected = link.dataset.route === normalized;
        link.classList.toggle("is-active", selected);
        if (selected) link.setAttribute("aria-current", "page");
        else link.removeAttribute("aria-current");
    });
    const title = normalized.slice(1);
    document.querySelector("#page-title").textContent = title[0].toUpperCase() + title.slice(1);
    activePage = await routes[normalized]();
    await activePage.render(document.querySelector("#page-content"));
    if (activePage.mount) await activePage.mount();
}

export function initRouter() {
    window.addEventListener("hashchange", () => navigate(location.hash.slice(1)));
    if (!location.hash) location.hash = "#/overview";
    else navigate(location.hash.slice(1));
}
