let controller = null;
function setPortfolio(payload) {
    const status = document.querySelector("#analytics-paper-status");
    const content = document.querySelector("#analytics-paper-content");
    const time = document.querySelector("#analytics-paper-time");
    if (payload.status === "unconfigured" || !payload.snapshot) {
        status.textContent = "Unconfigured";
        status.dataset.state = "empty";
        content.textContent = "No paper portfolio has been configured. Analytics will not substitute live balances or example values.";
        time.textContent = "No snapshot timestamp";
        return;
    }
    const snapshot = payload.snapshot;
    status.textContent = "Paper only";
    status.dataset.state = "configured";
    const balanceCount = snapshot.cash_balances.length;
    const positionCount = snapshot.positions.length;
    content.textContent = `${balanceCount} cash balance(s) · ${positionCount} position(s) · ${snapshot.total_equity == null ? "valuation unavailable" : `${snapshot.total_equity} ${snapshot.valuation_currency || "currency unspecified"}`}.`;
    time.textContent = snapshot.as_of ? `Snapshot as of ${new Date(snapshot.as_of).toLocaleString()}` : "Snapshot timestamp unavailable";
}
export function render(root) {
    root.innerHTML = `<div class="page-intro"><p class="eyebrow">PAPER REPORTING</p><h2>Analytics</h2><p class="muted">Only persisted, verified records can support performance reporting.</p></div>
        <section class="panel domain-panel" aria-labelledby="analytics-paper-title"><div class="panel-heading"><div><p class="eyebrow">PORTFOLIO SOURCE</p><h3 id="analytics-paper-title">Paper portfolio status</h3></div><span id="analytics-paper-status" class="status-tag" role="status" aria-live="polite" data-state="loading">Loading</span></div>
            <p id="analytics-paper-content" class="domain-note" aria-live="polite">Loading paper portfolio…</p><p id="analytics-paper-time" class="domain-note">Reading the paper portfolio API…</p></section>
        <section class="panel domain-panel domain-secondary-panel" aria-labelledby="analytics-history-title"><div class="panel-heading"><div><p class="eyebrow">PERFORMANCE</p><h3 id="analytics-history-title">Historical results</h3></div><span class="status-tag" data-state="empty">Unavailable</span></div><p class="empty-state">No verified trade history is available, so returns, win rate, and drawdown are not computed.</p></section>
        <section class="panel domain-panel domain-secondary-panel" aria-labelledby="analytics-risk-title"><div class="panel-heading"><div><p class="eyebrow">RISK EVALUATION</p><h3 id="analytics-risk-title">Inputs required</h3></div><span class="status-tag" data-state="empty">Not evaluated</span></div><p class="muted">Risk evaluation requires explicit policy, quote, portfolio, and venue inputs. No example equity, risk policy, or venue precision is assumed.</p></section>`;
}
export async function mount() {
    controller = new AbortController();
    try {
        const response = await fetch("/api/v1/portfolio/paper", { signal: controller.signal });
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.detail?.code || `HTTP ${response.status}`);
        if (!controller.signal.aborted) setPortfolio(payload);
    } catch (error) {
        if (error.name === "AbortError" || controller?.signal.aborted) return;
        const status = document.querySelector("#analytics-paper-status");
        status.textContent = "Unavailable";
        status.dataset.state = "error";
        document.querySelector("#analytics-paper-content").textContent = `Paper portfolio could not be loaded: ${error.message}`;
        document.querySelector("#analytics-paper-time").textContent = "No current snapshot is shown.";
    }
}
export function unmount() { controller?.abort(); controller = null; }

