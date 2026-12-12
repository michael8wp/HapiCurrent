export function render(root) {
    root.innerHTML = `<div class="page-intro"><p class="eyebrow">MARKET WORKSPACE</p><h2>Explore a market</h2><p class="muted">Market subscriptions are scoped to the selected exchange, pair, and timeframe.</p></div>
        <section class="panel market-panel"><div class="market-toolbar"><label>Exchange<select id="market-exchange"><option value="coinbase">Coinbase</option></select></label><label>Pair<select id="market-symbol" disabled><option value="">Loading Coinbase markets…</option></select></label><label>Timeframe<select id="market-timeframe"><option>1m</option><option>5m</option><option>15m</option><option>1h</option><option>4h</option><option>1d</option></select></label><span id="market-connection" class="status-tag" role="status">Loading markets</span></div>
        <div class="market-live-strip"><div><p class="eyebrow">LIVE LAST PRICE</p><strong id="market-live-price">—</strong></div><p id="market-ticker-meta" class="muted" aria-live="off">Waiting for Coinbase ticker…</p></div>
        <div id="market-chart" class="chart-frame"><div class="chart-message">Loading Coinbase public candle history…</div></div><p id="market-history-status" class="chart-footnote" aria-live="polite">Fetching public candle history…</p><p class="chart-footnote">Historical chart bars come from Coinbase Exchange. The live ticker shows the latest price and trade size separately; it does not update or aggregate chart candles.</p></section>`;
}

let chart = null;
let chartResizeObserver = null;
let candleSeries = null;
let historyController = null;
let marketController = null;
let socket = null;
let subscribedKey = null;
let alive = false;
let localQueueDrop = null;

function subscriptionMessage(type, exchange, symbol, timeframe) {
    return JSON.stringify({ type, channel: "market.ticker", exchange, symbol, timeframe });
}

function selectedMarket() {
    return {
        exchange: document.querySelector("#market-exchange").value,
        symbol: document.querySelector("#market-symbol").value,
        timeframe: document.querySelector("#market-timeframe").value,
    };
}

function setConnectionStatus(text, state) {
    const element = document.querySelector("#market-connection");
    if (!element) return;
    element.textContent = text;
    element.dataset.state = state;
}

function resizeChart() {
    const container = document.querySelector("#market-chart");
    if (!chart || !container) return;
    const width = container.clientWidth;
    const height = container.clientHeight;
    if (width > 0 && height > 0) chart.resize(width, height, true);
}

function updateTicker(data) {
    if (data.symbol !== selectedMarket().symbol) return;
    const price = document.querySelector("#market-live-price");
    const meta = document.querySelector("#market-ticker-meta");
    if (!price || !meta || !Number.isFinite(data.price)) return;
    const previous = price.dataset.value ? Number(price.dataset.value) : NaN;
    price.classList.toggle("is-up", Number.isFinite(previous) && data.price > previous);
    price.classList.toggle("is-down", Number.isFinite(previous) && data.price < previous);
    price.dataset.value = String(data.price);
    price.textContent = `USD ${new Intl.NumberFormat(undefined, { maximumFractionDigits: 8 }).format(data.price)}`;
    const size = new Intl.NumberFormat(undefined, { maximumFractionDigits: 8 }).format(data.last_size);
    const time = new Date(data.time).toLocaleTimeString();
    const baseAsset = data.symbol.split("-")[0];
    meta.textContent = localQueueDrop
        ? localQueueDrop.message
        : `Last trade ${data.side || "—"} · ${size} ${baseAsset} · ${time}`;
}

function updateFeedStatus(data) {
    if (data.symbol !== selectedMarket().symbol) return;
    if (data.local_queue_drop) localQueueDrop = data;
    const timeframe = selectedMarket().timeframe;
    const labels = {
        connecting: `Connecting · ${data.symbol} ${timeframe}`,
        connected: `Live · ${data.symbol} ${timeframe}`,
        reconnecting: `Reconnecting · ${data.symbol} ${timeframe}`,
        stale: `Stale heartbeat · ${data.symbol}`,
        recovering: `Recovering trades · ${data.symbol}`,
        error: `Feed error · ${data.symbol}`,
    };
    if (localQueueDrop) {
        const state = data.status === "connected" ? "live" : (labels[data.status] || `Feed ${data.status}`);
        setConnectionStatus(`Data loss · ${state} · ${data.symbol}`, "degraded");
        const meta = document.querySelector("#market-ticker-meta");
        if (meta) meta.textContent = localQueueDrop.message || "Local event queue overflow; market data may be incomplete.";
        return;
    }
    setConnectionStatus(labels[data.status] || `Feed ${data.status} · ${data.symbol}`, data.status);
    const meta = document.querySelector("#market-ticker-meta");
    if (data.status === "connected" && meta) {
        meta.textContent = data.message || "Coinbase heartbeat is current.";
    } else if (data.status !== "connected" && meta) {
        meta.textContent = data.message || `Waiting for ${data.symbol} ticker…`;
    }
}

function resetLiveTicker(symbol) {
    localQueueDrop = null;
    const price = document.querySelector("#market-live-price");
    const meta = document.querySelector("#market-ticker-meta");
    if (price) {
        price.textContent = "—";
        price.dataset.value = "";
        price.classList.remove("is-up", "is-down");
    }
    if (meta) meta.textContent = `Waiting for ${symbol} ticker…`;
}

function sendSubscription(type, market) {
    if (socket?.readyState !== WebSocket.OPEN) return;
    socket.send(subscriptionMessage(type, market.exchange, market.symbol, market.timeframe));
}

async function loadMarketCatalog() {
    const selector = document.querySelector("#market-symbol");
    const controller = new AbortController();
    marketController = controller;
    try {
        const response = await fetch("/api/v1/market/products?quote=USD", { signal: controller.signal });
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
        if (!alive || marketController !== controller) return false;
        const products = Array.isArray(payload.products) ? payload.products : [];
        if (!products.length) throw new Error("Coinbase returned no online USD markets.");
        selector.replaceChildren(...products.map((product) => {
            const option = document.createElement("option");
            option.value = product.id;
            option.textContent = product.id;
            return option;
        }));
        selector.value = products.some((product) => product.id === "BTC-USD")
            ? "BTC-USD"
            : products[0].id;
        selector.disabled = false;
        return true;
    } catch (error) {
        if (error.name === "AbortError" || !alive) return false;
        selector.replaceChildren(new Option("Market list unavailable", ""));
        selector.disabled = true;
        setConnectionStatus("Market list unavailable", "error");
        document.querySelector("#market-history-status").textContent = `Could not load Coinbase markets: ${error.message}`;
        return false;
    }
}

async function loadHistory() {
    const market = selectedMarket();
    const status = document.querySelector("#market-history-status");
    const message = document.querySelector("#market-chart .chart-message");
    if (!candleSeries || !alive) return;

    historyController?.abort();
    const controller = new AbortController();
    historyController = controller;
    status.textContent = `Loading ${market.symbol} ${market.timeframe} candles…`;
    try {
        const query = new URLSearchParams({ timeframe: market.timeframe, limit: "200" });
        const response = await fetch(`/api/v1/market/${encodeURIComponent(market.symbol)}/candles?${query}`, { signal: controller.signal });
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
        if (!alive || historyController !== controller) return;
        candleSeries.setData(payload.candles);
        if (payload.candles.length) {
            message.style.display = "none";
            chart?.timeScale().fitContent();
            status.textContent = `Loaded ${payload.candles.length} ${market.symbol} ${market.timeframe} historical candles · ${payload.exchange}`;
        } else {
            message.style.display = "grid";
            message.textContent = "No candle history was returned for this selection.";
            status.textContent = "No historical candles returned.";
        }
        resizeChart();
    } catch (error) {
        if (error.name === "AbortError" || !alive) return;
        message.style.display = "grid";
        message.textContent = `Candle history unavailable: ${error.message}`;
        status.textContent = "Could not load historical candles.";
    }
}

export async function mount() {
    alive = true;
    try {
        const library = await import("https://cdn.jsdelivr.net/npm/lightweight-charts@5.0.8/+esm");
        if (!alive) return;
        const container = document.querySelector("#market-chart");
        chart = library.createChart(container, {
            autoSize: false,
            width: container.clientWidth,
            height: container.clientHeight,
            layout: { background: { color: "#101720" }, textColor: "#a7b4c4" },
            grid: { vertLines: { color: "#1c2935" }, horzLines: { color: "#1c2935" } },
            rightPriceScale: { borderColor: "#263441" },
            timeScale: { borderColor: "#263441", timeVisible: true },
        });
        const themeColors = getComputedStyle(document.documentElement);
        const positiveColor = themeColors.getPropertyValue("--positive").trim();
        const negativeColor = themeColors.getPropertyValue("--negative").trim();
        candleSeries = chart.addSeries(library.CandlestickSeries, {
            upColor: positiveColor, downColor: negativeColor, borderVisible: false,
            wickUpColor: positiveColor, wickDownColor: negativeColor,
        });
        if (typeof ResizeObserver !== "undefined") {
            chartResizeObserver = new ResizeObserver(resizeChart);
            chartResizeObserver.observe(container);
        }
        window.addEventListener("resize", resizeChart);
        resizeChart();
    } catch (error) {
        const message = document.querySelector("#market-chart .chart-message");
        if (message) message.textContent = `Chart library could not load: ${error.message}`;
    }
    if (!alive || !(await loadMarketCatalog())) return;
    const protocol = location.protocol === "https:" ? "wss:" : "ws:";
    socket = new WebSocket(`${protocol}//${location.host}/ws/v1`);
    socket.addEventListener("open", () => {
        if (!alive) return;
        const market = selectedMarket();
        subscribedKey = market;
        sendSubscription("subscribe", market);
        setConnectionStatus(`Connecting · ${market.symbol} ${market.timeframe}`, "connecting");
    });
    socket.addEventListener("message", (event) => {
        if (!alive) return;
        let message;
        try {
            message = JSON.parse(event.data);
        } catch {
            return;
        }
        if (message.type === "subscription.ack" && message.data?.symbol === selectedMarket().symbol) {
            const { symbol, timeframe, feed_status: feedStatus } = message.data;
            const labels = {
                connecting: `Connecting · ${symbol} ${timeframe}`,
                connected: `Live · ${symbol} ${timeframe}`,
                disconnected: "Not subscribed",
            };
            setConnectionStatus(labels[feedStatus] || `Subscription requested · ${symbol} ${timeframe}`, feedStatus || "connecting");
        } else if (message.type === "market.feed_status") {
            updateFeedStatus(message.data);
        } else if (message.type === "market.ticker") {
            updateTicker(message.data);
        } else if (message.type === "market.trades_recovered") {
            for (const trade of message.data?.trades || []) updateTicker(trade);
        } else if (message.type === "subscription.error") {
            setConnectionStatus("Subscription rejected", "error");
        }
    });
    socket.addEventListener("close", () => {
        if (!alive) return;
        setConnectionStatus("Feed disconnected", "disconnected");
        const meta = document.querySelector("#market-ticker-meta");
        if (meta) meta.textContent = "Coinbase ticker connection closed.";
    });
    socket.addEventListener("error", () => {
        if (alive) setConnectionStatus("Feed connection failed", "error");
    });
    for (const selector of ["#market-exchange", "#market-symbol", "#market-timeframe"]) {
        document.querySelector(selector).addEventListener("change", () => {
            const next = selectedMarket();
            if (subscribedKey) sendSubscription("unsubscribe", subscribedKey);
            subscribedKey = next;
            resetLiveTicker(next.symbol);
            sendSubscription("subscribe", next);
            setConnectionStatus(`Connecting · ${next.symbol} ${next.timeframe}`, "connecting");
            loadHistory();
        });
    }
    loadHistory();
}

export function unmount() {
    alive = false;
    marketController?.abort();
    marketController = null;
    historyController?.abort();
    historyController = null;
    if (subscribedKey) sendSubscription("unsubscribe", subscribedKey);
    socket?.close();
    socket = null;
    chartResizeObserver?.disconnect();
    chartResizeObserver = null;
    window.removeEventListener("resize", resizeChart);
    chart?.remove();
    chart = null;
    candleSeries = null;
    subscribedKey = null;
}
