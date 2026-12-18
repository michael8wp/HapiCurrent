import { mountReview, reviewPanel } from "../overview/inventory.js";

let controller;
export function render(root) {
    root.innerHTML = `<div class="page-intro"><p class="eyebrow">PAPER · EXCEPTIONS</p>
        <h2>Review Center</h2><p class="muted">Investigate inventory across the selected book. No decisions are applied here.</p></div>${reviewPanel}`;
}
export function mount() {
    controller = new AbortController();
    return mountReview(controller.signal);
}
export function unmount() { controller?.abort(); }
