import { mountReview, reviewPanel } from "./inventory.js";

const currencyFormatters = new Map();
let controller = null;
function formatAmount(value, currency = "USD") {
    if (!Number.isFinite(Number(value))) return "Not valued";
    try {
        if (!currencyFormatters.has(currency)) currencyFormatters.set(currency, new Intl.NumberFormat(undefined, { style: "currency", currency, maximumFractionDigits: 2 }));
        return currencyFormatters.get(currency).format(Number(value));
    } catch { return `${value} ${currency}`; }
}
function setStatus(text, state) {
    const tag = document.querySelector("#overview-paper-status");
    if (!tag) return;
    tag.textContent = text;
    tag.dataset.state = state;
}
function showError(message) {
    setStatus("Unavailable", "error");
    document.querySelector("#overview-paper-equity").textContent = "Unavailable";
    document.querySelector("#overview-paper-positions").textContent = "Unavailable";
    document.querySelector("#overview-paper-asof").textContent = message;
    document.querySelector("#overview-paper-details").textContent = "Paper portfolio could not be loaded. No account or exchange balance was substituted.";
}
function showPortfolio(payload) {
    const equity = document.querySelector("#overview-paper-equity");
    const positions = document.querySelector("#overview-paper-positions");
    const asOf = document.querySelector("#overview-paper-asof");
    const details = document.querySelector("#overview-paper-details");
    if (payload.status === "unconfigured" || !payload.snapshot) {
        setStatus("Unconfigured", "empty");
        equity.textContent = "Not configured";
        positions.textContent = "—";
        asOf.textContent = "No snapshot timestamp";
        details.textContent = "No paper balances or positions have been explicitly configured. Live account data is not connected.";
        return;
    }
    const snapshot = payload.snapshot;
    const currency = snapshot.valuation_currency || "USD";
    equity.textContent = snapshot.total_equity == null ? "Unvalued" : formatAmount(snapshot.total_equity, currency);
    positions.textContent = String(snapshot.positions.length);
    asOf.textContent = snapshot.as_of ? new Date(snapshot.as_of).toLocaleString() : "Timestamp unavailable";
    details.textContent = snapshot.total_equity == null ? `Paper snapshot · valuation unavailable in ${currency}.` : `Paper snapshot · value is in ${currency}; this is not a live account valuation.`;
    setStatus("Paper snapshot", "configured");
}
export function render(root) {
    root.innerHTML = `<div class="page-intro"><p class="eyebrow">PAPER WORKSPACE</p><h2>Trading workspace</h2><p class="muted">Read-only portfolio status and public market tools. No order execution is available.</p></div>
        ${reviewPanel}
        <section class="panel domain-panel" aria-labelledby="overview-paper-title"><div class="panel-heading"><div><p class="eyebrow">PORTFOLIO</p><h3 id="overview-paper-title">Paper portfolio · opening snapshot</h3></div><span id="overview-paper-status" class="status-tag" role="status" aria-live="polite" data-state="loading">Loading</span></div>
            <div class="metric-grid domain-metrics"><article class="metric-card"><span>Paper value</span><strong id="overview-paper-equity">Loading…</strong><small>Only from configured paper snapshot</small></article><article class="metric-card"><span>Opening positions</span><strong id="overview-paper-positions">Loading…</strong><small>Excludes subsequent fills</small></article><article class="metric-card"><span>Snapshot time</span><strong id="overview-paper-asof">Loading…</strong><small>Source timestamp; freshness is not inferred</small></article></div>
            <p id="overview-paper-details" class="domain-note" aria-live="polite">Reading the paper portfolio API…</p></section>
        <div class="panel-grid domain-lower-grid"><article class="panel"><div class="panel-heading"><div><p class="eyebrow">MARKET DATA</p><h3>Public markets</h3></div><span class="status-tag">Read-only</span></div><p class="muted">Coinbase public candles and the scoped ticker are available in Markets.</p><a class="text-link" href="#/markets">Open Markets</a></article>
            <article class="panel"><div class="panel-heading"><div><p class="eyebrow">AUTOMATION</p><h3>Bot activity</h3></div><span class="status-tag">Not connected</span></div><p class="muted">No bot service or activity history is configured.</p></article></div>`;
}
export async function mount() {
    controller = new AbortController();
    const {signal} = controller;
    void mountReview(signal);
    try {
        const response = await fetch("/api/v1/portfolio/paper", { signal });
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.detail?.code || `HTTP ${response.status}`);
        if (!signal.aborted) showPortfolio(payload);
    } catch (error) {
        if (error.name !== "AbortError" && !signal.aborted) showError(error.message);
    }
}
export function unmount() { controller?.abort(); controller = null; }
