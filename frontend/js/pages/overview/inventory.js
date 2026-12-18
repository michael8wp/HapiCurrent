import { openWorkspace } from "../review/workspace.js";

// A point-in-time paper audit, never an order permission or a live balance.
const labels = {
    healthy: "Covered", deficient: "Shortfall", restored_unresolved: "Restored · unresolved",
    indeterminate: "Evidence incomplete", partial_history: "Partial history",
    no_linked_inventory: "No linked fills", unselected: "No book selected",
};

export const reviewPanel = `
<section class="panel domain-panel" id="inventory-review" aria-labelledby="review-title">
    <div class="panel-heading"><div><p class="eyebrow">PAPER JOURNAL · READ ONLY</p>
        <h3 id="review-title">Inventory review</h3></div>
        <div class="review-actions"><span id="review-state" class="status-tag" role="status">Loading</span>
        <button id="review-refresh" type="button">Refresh</button></div></div>
    <div id="review-content" aria-live="polite"></div>
</section>`;

function text(parent, tag, value, className = "") {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = value;
    parent.append(node);
    return node;
}

function quantity(units, places) {
    if (typeof units !== "string" || !/^-?\d+$/.test(units) || !Number.isInteger(places) || places < 0 || places > 128)
        throw new Error("Invalid inventory amount");
    const sign = units.startsWith("-") ? "−" : "";
    const digits = units.replace(/^-/, "").padStart(places + 1, "0");
    if (!places) return sign + digits;
    const fraction = digits.slice(-places).replace(/0+$/, "");
    return sign + digits.slice(0, -places) + (fraction ? "." + fraction : "");
}

function showRow(parent, row) {
    const card = text(parent, "article", "", "review-card");
    const owner = row.bot === null ? "Parent" : `Bot · ${row.bot}`;
    text(card, "h4", `${owner} / ${row.asset} — ${labels[row.status]}`);
    const metrics = text(card, "dl", "", "review-metrics");
    for (const [key, label] of Object.entries({current_shortage: "Short now", peak_shortage: "Peak shortage",
        tracked: "Managed", held: "Linked sell holds", free: "Ledger free", unallocated: "Unallocated",
        overcommitted: "Overcommitted"})) {
        const item = text(metrics, "div", "");
        text(item, "dt", label);
        text(item, "dd", quantity(row[key], row.places));
    }
    if (row.intervals.length) {
        const history = text(card, "details", "");
        text(history, "summary", "Review journal history");
        for (const [start, end] of row.intervals)
            text(history, "p", `Breach at #${start} · ${end === null ? "still open" : `covered at #${end}, not resolved`}`);
        text(history, "p", `Candidate positions (not proof of ownership): ${row.candidates.join(", ") || "Unknown"}`);
        text(history, "p", "Any proposed intervention would be an unsigned draft. No changes can be made here.");
    }
}

function investigate(root, data, signal) {
    text(root, "p", `PAPER · ${data.account} / ${data.book} · ${labels[data.status]}`, "review-alert");
    text(root, "p", `Whole book · Journal #${data.through_sequence ?? "unknown"}`);
    for (const gap of data.gaps) text(root, "p", gap);
    if (data.legacy_orders.length) text(root, "p", `Unattributed orders: ${data.legacy_orders.join(", ")}`);
    for (const row of data.rows) showRow(root, row);
    if (data.gaps.length) {
        text(root, "p", "Evidence incomplete. Preview unavailable.");
        return;
    }
    const form = text(root, "form", "");
    form.innerHTML = `<h3>Investigate inventory discrepancy</h3>
        <p>Preview only. No reassignment, override or submission. Closing discards the note.</p>
        <label>Reason for investigation<textarea required maxlength="1000" autocomplete="off"></textarea></label>
        <button>Preview unsigned draft</button>`;
    const input = form.querySelector("textarea");
    const button = form.querySelector("button");
    const output = text(root, "div", "");
    output.setAttribute("role", "status");
    input.oninput = () => output.replaceChildren();
    form.onsubmit = async event => {
        event.preventDefault();
        const reason = input.value.trim();
        if (!reason || button.disabled) return;
        input.disabled = button.disabled = true;
        output.textContent = "Checking evidence…";
        try {
            const res = await fetch("/api/v1/inventory/paper/preview", {
                method: "POST", signal, cache: "no-store", headers: {"Content-Type": "application/json"},
                body: JSON.stringify({snapshot: data.snapshot, reason}),
            });
            if (!res.ok) throw new Error();
            const draft = await res.json();
            if (signal.aborted) return;
            if (draft.state !== "unsigned_draft" || draft.attestation.kind !== "simulated" || draft.attestation.signature !== null) throw new Error();
            output.replaceChildren();
            text(output, "h3", "Unsigned development draft", "review-alert");
            text(output, "p", `Simulated reviewer: ${draft.statement.reviewer.fingerprint}`);
            text(output, "p", "No signature. Nothing saved or applied.");
            text(output, "p", `Statement SHA-256: ${draft.statement_sha256}`);
            text(output, "pre", JSON.stringify(draft.statement, null, 2));
            output.scrollIntoView({block: "start"});
            input.disabled = button.disabled = false;
        } catch {
            if (!signal.aborted) output.textContent = "Preview unavailable. Close and refresh the evidence.";
        }
    };
}

export function mountReview(signal) {
    let view;
    const tag = document.querySelector("#review-state");
    const content = document.querySelector("#review-content");
    const button = document.querySelector("#review-refresh");
    function state(label, tone, note) {
        view?.abort();
        tag.textContent = label;
        tag.dataset.state = tone;
        content.replaceChildren();
        if (note) text(content, "p", note, "domain-note");
    }
    let generation = 0;
    async function load() {
        const id = ++generation;
        button.disabled = true;
        state("Loading", "loading");
        try {
            const response = await fetch("/api/v1/inventory/paper", {signal, cache: "no-store"});
            if (id !== generation || signal.aborted) return;
            if (response.status === 403) return state("Restricted", "empty", "Inventory review requires an enabled local session.");
            if (response.status === 409) return state("Stale", "stale", "Book selection changed. Refresh to review it.");
            if (!response.ok) throw new Error();
            const data = await response.json();
            if (id !== generation || signal.aborted) return;
            if (data.mode !== "paper" || !Object.hasOwn(labels, data.status)) throw new Error();
            if (data.status === "unselected") return state(labels.unselected, "empty", "Select a paper book in the server configuration to inspect its inventory history.");
            state(labels[data.status], data.needs_review ? "incomplete" : "configured",
                `${data.account} / ${data.book} · ${data.through_sequence === null ? "Coverage unknown" : `Through journal #${data.through_sequence}`} · Snapshot only. Refresh to check for changes.`);
            if (data.needs_review) {
                const note = data.status === "restored_unresolved"
                    ? "Balance restored. Management authority still needs review."
                    : "Review required. No inventory has been reassigned.";
                text(content, "p", note, "review-alert");
                const open = text(content, "button", "Investigate book");
                open.id = "open-review";
                open.onclick = () => {
                    view = new AbortController();
                    openWorkspace("Inventory review", (root, life) => investigate(root, data, life),
                        AbortSignal.any([signal, view.signal]));
                };
            }
            for (const gap of data.gaps) text(content, "p", gap);
            if (data.legacy_orders.length) text(content, "p", `Unattributed legacy orders: ${data.legacy_orders.join(", ")}`);
            for (const row of data.rows) showRow(content, row);
            if (data.rows.length) text(content, "p", "Linked positions only. Ledger free includes managed units. Do not add these columns together.", "domain-note");
        } catch {
            if (!signal.aborted && id === generation) state("Unavailable", "error", "Could not read inventory evidence. No balances inferred.");
        } finally {
            if (id === generation) button.disabled = false;
        }
    }
    document.addEventListener("visibilitychange", () => {
        if (document.hidden) {
            generation++;
            button.disabled = false;
            state("Stale", "stale", "Refresh after returning to this tab.");
        }
    }, {signal});
    button.addEventListener("click", load, {signal});
    return load();
}