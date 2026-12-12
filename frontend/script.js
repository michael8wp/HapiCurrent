// HapiCurrent frontend

async function init() {
    const statusEl = document.getElementById('status');
    try {
        const res = await fetch('/api/health');
        const data = await res.json();
        statusEl.textContent = `Status: ${data.status}`;
    } catch (e) {
        statusEl.textContent = `Error: ${e.message}`;
    }
}

init();
