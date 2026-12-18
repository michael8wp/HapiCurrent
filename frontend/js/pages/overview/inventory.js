import { explain } from "../help/index.js";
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

// Bound DOM work without dropping records or rounding sequence strings.
function evidenceList(parent, label, entries, format) {
    if (!entries.length) return;
    const size = 25;
    const last = Math.floor((entries.length - 1) / size);
    const heading = text(parent, "h4", label);
    const pages = text(parent, "div", "", "history-pages");
    const list = text(parent, "div", "");
    let page = 0;
    function show(index) {
        page = index;
        const start = page * size;
        heading.textContent = `${label} · ${start + 1}–${Math.min(start + size, entries.length)} of ${entries.length}`;
        list.replaceChildren();
        for (const item of entries.slice(start, start + size)) text(list, "p", format(item));
        for (const button of pages.children) button.disabled = button.destination() === page;
    }
    if (last) {
        for (const [name, destination] of [["First", () => 0], ["Previous", () => page - 1],
            ["Next", () => page + 1], ["Last", () => last]]) {
            const button = text(pages, "button", name);
            button.type = "button";
            button.destination = () => Math.min(last, Math.max(0, destination()));
            button.onclick = () => show(button.destination());
            if (name === "Last") button.dataset.last = "";
        }
    }
    show(0);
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
        const term = text(item, "dt", label);
        if (key === "unallocated") explain(term, "unallocated");
        if (key === "current_shortage") explain(term, "shortfall");
        text(item, "dd", quantity(row[key], row.places));
    }
    if (row.intervals.length) {
        const history = text(card, "details", "");
        text(history, "summary", "Review journal history");
        history.ontoggle = () => {
            if (!history.open || history.querySelector(".history-pages")) return;
            evidenceList(history, "Coverage gaps", row.intervals, ([start, end]) =>
                `Breach at #${start} · ${end === null ? "still open" : `covered at #${end}, not resolved`}`);
            evidenceList(history, "Candidate positions (not proof of ownership)", row.candidates, id => id);
        };
        text(history, "p", "Any proposed intervention would be an unsigned draft. No changes can be made here.");
    }
}

function investigate(root, data, signal, expire) {
    text(root, "p", `PAPER · ${data.account} / ${data.book} · ${labels[data.status]}`, "review-alert");
    text(root, "p", `Whole book · Journal #${data.through_sequence ?? "unknown"}`);
    for (const gap of data.gaps) text(root, "p", gap);
    evidenceList(root, "Unattributed orders", data.legacy_orders, id => id);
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
    explain(form.querySelector("h3"), "preview");
    const input = form.querySelector("textarea");
    const button = form.querySelector(":scope > button");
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
            if (signal.aborted) return;
            if (!res.ok) return expire(res.status);
            const draft = await res.json();
            if (signal.aborted) return;
            if (draft.state !== "unsigned_draft" || draft.attestation.kind !== "simulated" || draft.attestation.signature !== null) throw new Error();
            output.replaceChildren();
            const statement = draft.statement;
            text(output, "h3", "Unsigned preview · simulated reviewer", "review-alert");
            text(output, "p", `Investigation only · ${data.account} / ${data.book}`);
            text(output, "p", `Your reason: ${statement.reason}`);
            text(output, "p", "Nothing saved or applied. No signature, transfer or change of ownership.");
            const details = text(output, "details", "", "verification");
            text(details, "summary", "Security and evidence details");
            details.ontoggle = () => {
                if (!details.open || details.childElementCount > 1) return;
                explain(text(details, "p", `Reviewer: ${statement.reviewer.fingerprint}`), "identity");
                explain(text(details, "p", `Statement SHA-256: ${draft.statement_sha256}`), "digest");
                text(details, "pre", JSON.stringify(statement, null, 2));
            };
            output.scrollIntoView({block: "start"});
            input.disabled = button.disabled = false;
        } catch {
            if (!signal.aborted) expire();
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
                const warning = text(content, "p", note, "review-alert");
                explain(warning, data.gaps.length ? "stale" : "authority");
                const open = text(content, "button", "Investigate book");
                open.id = "open-review";
                open.onclick = () => {
                    view = new AbortController();
                    openWorkspace("Inventory review", (root, life) => investigate(root, data, life, expire),
                        AbortSignal.any([signal, view.signal]));
                };
            }
            for (const gap of data.gaps) text(content, "p", gap);
            evidenceList(content, "Unattributed legacy orders", data.legacy_orders, id => id);
            for (const row of data.rows) showRow(content, row);
            if (data.rows.length) text(content, "p", "Linked positions only. Ledger free includes managed units. Do not add these columns together.", "domain-note");
        } catch {
            if (!signal.aborted && id === generation) state("Unavailable", "error", "Could not read inventory evidence. No balances inferred.");
        } finally {
            if (id === generation) button.disabled = false;
        }
    }
    function expire(status) {
        generation++;
        button.disabled = false;
        if (status === 403) return state("Restricted", "empty", "Local review access is no longer available.");
        state("Stale", "stale", "Refresh to check the current book and evidence. Any unsaved note was discarded.");
        explain(content.querySelector("p"), "stale");
    }
    document.addEventListener("visibilitychange", () => { if (document.hidden) expire(); }, {signal});
    window.addEventListener("pagehide", () => expire(), {signal});
    button.addEventListener("click", load, {signal});
    return document.hidden ? expire() : load();
}