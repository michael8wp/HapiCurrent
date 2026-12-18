import { topics, byId } from "./topics.js";

let serial = 0;
function article(parent, topic) {
    const card = document.createElement("article");
    card.className = "help-card";
    card.innerHTML = `<h3></h3><p></p><p></p><button type="button"></button>`;
    const [heading, brief, body, related] = card.children;
    heading.textContent = topic.title;
    brief.textContent = topic.brief;
    body.textContent = topic.body;
    related.textContent = `Related: ${byId.get(topic.related).title}`;
    related.onclick = () => {
        const next = article(parent, byId.get(topic.related));
        card.replaceWith(next);
        next.querySelector("h3").focus();
    };
    heading.tabIndex = -1;
    if (parent.classList.contains("help-results")) {
        const link = document.createElement("a");
        link.href = `#/help/${topic.id}`;
        link.textContent = topic.title;
        heading.replaceChildren(link);
        const jump = document.createElement("a");
        jump.href = `#/help/${topic.related}`;
        jump.textContent = related.textContent;
        related.replaceWith(jump);
    }
    parent.append(card);
    return card;
}

function readHere(trigger, topic) {
    // Keep the article inside the owning workspace so disposal also removes it.
    const dialog = document.createElement("dialog");
    dialog.className = "help-article";
    dialog.setAttribute("aria-label", "Review help");
    dialog.innerHTML = `<button type="button">Back to review</button>`;
    dialog.querySelector("button").onclick = () => dialog.close();
    article(dialog, topic);
    dialog.onclose = () => {
        dialog.remove();
        trigger.focus({preventScroll: true});
    };
    (trigger.closest("dialog") || trigger.parentElement).append(dialog);
    dialog.showModal();
}

export function explain(parent, id) {
    const topic = byId.get(id);
    const trigger = document.createElement("button");
    const note = document.createElement("span");
    note.id = `explanation-${++serial}`;
    note.className = "info-note";
    note.popover = "auto";
    note.textContent = topic.brief;
    trigger.type = "button";
    trigger.className = "info-toggle";
    trigger.dataset.help = id;
    trigger.textContent = "🛈";
    trigger.setAttribute("aria-label", `About ${topic.title}`);
    trigger.setAttribute("aria-controls", note.id);
    trigger.setAttribute("aria-expanded", "false");
    trigger.popoverTargetElement = note;
    note.onbeforetoggle = event => {
        const opening = event.newState === "open";
        trigger.setAttribute("aria-expanded", String(opening));
        if (!opening) return;
        const box = trigger.getBoundingClientRect();
        note.style.left = `${Math.max(12, Math.min(innerWidth - 344, box.left))}px`;
        note.style.top = `${Math.max(12, Math.min(innerHeight - 200, box.bottom + 6))}px`;
    };
    const more = document.createElement("button");
    more.type = "button";
    more.className = "learn-more";
    more.textContent = "Learn more →";
    more.onclick = () => {
        note.hidePopover();
        readHere(trigger, topic);
    };
    note.append(more);
    parent.append(trigger, note);
}

export function render(root) {
    root.innerHTML = `<div class="page-intro"><p class="eyebrow">OFFLINE REFERENCE · PAPER</p>
        <h2>Review help</h2><label>Search topics <input type="search" autocomplete="off"></label></div>
        <section class="help-results"></section>`;
    const input = root.querySelector("input");
    const results = root.querySelector(".help-results");
    function search() {
        results.replaceChildren();
        const query = input.value.trim().toLowerCase();
        for (const topic of topics) {
            if (`${topic.title} ${topic.brief} ${topic.body}`.toLowerCase().includes(query)) article(results, topic);
        }
        if (!results.childElementCount) results.textContent = "No matching topics. Try balance, fingerprint or signature.";
    }
    input.oninput = search;
    if (!location.hash.startsWith("#/help/")) return search();
    const topic = byId.get(location.hash.slice("#/help/".length));
    if (topic) article(results, topic);
    else results.textContent = "Topic not found. Search this version of Help.";
    const all = document.createElement("a");
    all.href = "#/help";
    all.textContent = "All topics";
    results.append(all);
}