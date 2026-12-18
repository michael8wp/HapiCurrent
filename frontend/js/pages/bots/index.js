import { mountReview, reviewPanel } from "../overview/inventory.js";

let controller = null;
function setStatus(text, state) {
    const tag = document.querySelector("#strategy-preview-status");
    if (!tag) return;
    tag.textContent = text;
    tag.dataset.state = state;
}
function showError(message) {
    setStatus("Unavailable", "error");
    document.querySelector("#strategy-preview-result").textContent = `Strategy evaluation could not be loaded: ${message}`;
    document.querySelector("#strategy-preview-meta").textContent = "No current strategy result is available.";
}
function showResult(payload) {
    const result = document.querySelector("#strategy-preview-result");
    const meta = document.querySelector("#strategy-preview-meta");
    const freshnessLabels = { current: ["Current data", "current"], stale: ["Stale data", "stale"], incomplete: ["Incomplete history", "incomplete"] };
    const [label, state] = freshnessLabels[payload.freshness] || ["Unknown freshness", "error"];
    setStatus(label, state);
    if (payload.freshness === "stale") result.textContent = "The latest closed Coinbase 5m candle is older than the preview freshness limit. No signal is presented as current.";
    else if (payload.freshness === "incomplete") result.textContent = "Coinbase history is incomplete for this strategy’s warm-up requirements. No signal was produced.";
    else if (payload.status === "signal" && payload.signal) result.textContent = `${payload.signal.side} ${payload.signal.symbol} · reference ${payload.signal.entry_price ?? "not supplied"}`;
    else if (payload.status === "no_signal") result.textContent = "No qualifying strategy signal in the current complete history.";
    else result.textContent = "The strategy returned an unrecognized result.";
    const asOf = payload.data_as_of ? new Date(payload.data_as_of).toLocaleString() : "unavailable";
    meta.textContent = `${payload.data_source} public candles · data as of ${asOf} · evaluated ${new Date(payload.evaluated_at).toLocaleString()}`;
}
export function render(root) {
    root.innerHTML = `<div class="page-intro"><p class="eyebrow">STRATEGY TESTING</p><h2>Bots</h2><p class="muted">Evaluate candidates using the latest available public Coinbase candles. This is not a continuous live strategy runner and does not run a bot.</p></div>
        ${reviewPanel}
        <section class="panel domain-panel" aria-labelledby="strategy-preview-title"><div class="panel-heading"><div><p class="eyebrow">UNVALIDATED RESEARCH CANDIDATE</p><h3 id="strategy-preview-title">XRP-USD strategy preview</h3></div><span id="strategy-preview-status" class="status-tag" role="status" aria-live="polite" data-state="loading">Loading</span></div>
            <div class="strategy-summary"><span class="strategy-symbol">XRP-USD</span><div><strong>xrp-donchian48-er24-long-v1</strong><p class="muted">Long-only signal evaluator · completed 5m candles with 1h and 4h gates</p></div></div>
            <p id="strategy-preview-result" class="domain-result" aria-live="polite">Requesting Coinbase public history…</p><p id="strategy-preview-meta" class="domain-note">Evaluation is refreshed when this view opens.</p>
            <p class="domain-disclaimer">This is a signal preview only. It does not simulate paper fills or maintain paper trade results. A paper executor, trade ledger, and lifecycle controls are not part of the current API. The candidate is unvalidated research, not a proven edge or order recommendation.</p></section>
        <section class="panel domain-panel domain-secondary-panel"><div class="panel-heading"><div><p class="eyebrow">BOT LIFECYCLE</p><h3>Not connected</h3></div><span class="status-tag" data-state="empty">Unavailable</span></div><p class="muted">Start/stop controls remain disabled until bot lifecycle, persistence, and risk-gate contracts are implemented.</p></section>`;
}
export async function mount() {
    controller = new AbortController();
    const {signal} = controller;
    void mountReview(signal);
    const evaluatedAt = new Date().toISOString();
    try {
        const response = await fetch("/api/v1/strategy/evaluate", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ strategy_id: "xrp-donchian48-er24-long-v1", symbol: "XRP-USD", evaluated_at: evaluatedAt, max_data_age_seconds: 300 }),
            signal,
        });
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.detail?.code || `HTTP ${response.status}`);
        if (!signal.aborted) showResult(payload);
    } catch (error) {
        if (error.name !== "AbortError" && !signal.aborted) showError(error.message);
    }
}
export function unmount() { controller?.abort(); controller = null; }