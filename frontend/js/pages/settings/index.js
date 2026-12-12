export function render(root) {
    root.innerHTML = `<div class="page-intro"><p class="eyebrow">CONFIGURATION</p><h2>Settings</h2><p class="muted">Credentials must be handled server-side and never persisted in browser storage.</p></div><section class="panel"><div class="panel-heading"><div><p class="eyebrow">CONNECTIONS</p><h3>Exchanges and wallets</h3></div><span class="status-tag">Not configured</span></div><div class="empty-state">Credential entry and secure server-side storage are not implemented. No secrets are requested or stored here.</div></section>`;
}
