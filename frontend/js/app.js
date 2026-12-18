import { initRouter } from "./core/router.js";

const navigation = [
    ["overview", "Overview"], ["markets", "Markets"], ["trading", "Trading"],
    ["bots", "Bots"], ["analytics", "Analytics"], ["review", "Review"], ["settings", "Settings"], ["help", "Help"],
];

function renderShell() {
    document.querySelector("#app-shell").innerHTML = `
        <aside class="sidebar">
            <a class="brand" href="#/overview" aria-label="HapiCurrent home"><span class="brand-mark">H</span><span>Hapi<span class="brand-current">Current</span></span></a>
            <div class="sidebar-label">WORKSPACE</div>
            <nav class="main-nav" aria-label="Main navigation">
                ${navigation.map(([path, label]) => `<a href="#/${path}" data-route="/${path}"><span class="nav-indicator"></span>${label}</a>`).join("")}
            </nav>
            <div class="sidebar-bottom"><span class="connection-dot"></span><span>Local development</span></div>
        </aside>
        <main class="workspace">
            <header class="topbar"><div><span class="eyebrow">HAPI CURRENT / WORKSPACE</span><h1 id="page-title">Overview</h1></div><div class="topbar-right"><span class="mode-pill">PAPER MODE</span><span class="user-badge">HC</span></div></header>
            <section id="page-content" class="page-content" aria-live="polite"></section>
            <footer class="app-footer"><span>Development shell · No live orders or balances connected</span><span id="system-status">Checking API…</span></footer>
        </main>`;
}

async function checkApi() {
    const status = document.querySelector("#system-status");
    try {
        const response = await fetch("/api/v1/health");
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        status.textContent = "API connected";
        status.classList.add("is-online");
    } catch {
        status.textContent = "API unavailable";
    }
}

renderShell();
initRouter();
checkApi();
