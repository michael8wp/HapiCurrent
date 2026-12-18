// One temporary investigation at a time. Closing destroys all local state.
export function openWorkspace(title, render, signal) {
    const dialog = document.createElement("dialog");
    dialog.className = "review-workspace";
    dialog.setAttribute("aria-labelledby", "workspace-heading");
    dialog.innerHTML = `<header><h2 id="workspace-heading"></h2>
        <button type="button" aria-pressed="false">Expand</button>
        <button type="button">Close</button></header><section></section>`;
    dialog.querySelector("h2").textContent = title;
    const [expand, close] = dialog.querySelectorAll("button");
    expand.onclick = () => expand.setAttribute("aria-pressed", dialog.classList.toggle("wide"));
    close.onclick = () => dialog.close();
    const lifetime = new AbortController();
    function destroy() {
        lifetime.abort();
        dialog.close();
        dialog.remove();
    }
    dialog.addEventListener("close", destroy, {once: true});
    signal.addEventListener("abort", destroy, {signal: lifetime.signal});
    render(dialog.querySelector("section"), lifetime.signal);
    document.body.append(dialog);
    dialog.showModal();
}
