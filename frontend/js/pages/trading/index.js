export function render(root) {
    root.innerHTML = `<div class="page-intro"><p class="eyebrow">EXECUTION</p><h2>Trading</h2><p class="muted">Order entry stays disabled until authentication, validation, risk checks, and execution are implemented.</p></div>
        <section class="panel"><div class="panel-heading"><div><p class="eyebrow">MANUAL ORDERS</p><h3>Execution controls</h3></div><span class="status-tag status-warning">Disabled</span></div><div class="empty-state">No live or paper order controls are exposed in this shell. Strategy candidate previews are in Bots; those previews do not yet simulate paper fills.</div></section>`;
}

