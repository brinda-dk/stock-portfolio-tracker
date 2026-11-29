document.querySelectorAll("[data-password-toggle]").forEach((toggle) => {
    toggle.addEventListener("click", () => {
        const input = document.getElementById(toggle.dataset.passwordToggle);
        const isPassword = input.type === "password";
        input.type = isPassword ? "text" : "password";
        toggle.textContent = isPassword ? "Hide" : "Show";
    });
});

const quantityInput = document.getElementById("quantity");
const priceInput = document.getElementById("price_per_share");
const totalElement = document.getElementById("transaction-total");
const stockSelect = document.getElementById("stock_id");

function updateTransactionTotal() {
    if (!quantityInput || !priceInput || !totalElement) {
        return;
    }
    const total = Number(quantityInput.value) * Number(priceInput.value);
    const currency = stockSelect?.selectedOptions[0]?.dataset.currency;
    if (!Number.isFinite(total) || total <= 0) {
        totalElement.textContent = "—";
    } else if (currency) {
        totalElement.textContent = total.toLocaleString(undefined, {
            style: "currency",
            currency,
        });
    } else {
        totalElement.textContent = `Unit unknown: ${total.toLocaleString(undefined, {
            maximumFractionDigits: 2,
        })}`;
    }
}

quantityInput?.addEventListener("input", updateTransactionTotal);
priceInput?.addEventListener("input", updateTransactionTotal);
stockSelect?.addEventListener("change", updateTransactionTotal);

document.querySelectorAll("[data-range]").forEach((button) => {
    button.addEventListener("click", () => {
        const endInput = document.querySelector('input[name="end_date"]');
        const startInput = document.querySelector('input[name="start_date"]');
        if (!endInput || !startInput) return;
        const endDate = endInput.value ? new Date(`${endInput.value}T00:00:00`) : new Date();
        if (Number.isNaN(endDate.getTime())) return;
        const startDate = new Date(endDate);
        startDate.setDate(startDate.getDate() - Number(button.dataset.range));
        const toIso = (value) => {
            const year = value.getFullYear();
            const month = String(value.getMonth() + 1).padStart(2, "0");
            const day = String(value.getDate()).padStart(2, "0");
            return `${year}-${month}-${day}`;
        };
        startInput.value = toIso(startDate);
        endInput.value = toIso(endDate);
        button.closest("section")?.querySelector("form.history-filters")?.submit();
    });
});

const stockFilter = document.getElementById("stock-filter");
const stockFilterStatus = document.getElementById("stock-filter-status");

stockFilter?.addEventListener("input", () => {
    const searchTerm = stockFilter.value.trim().toLowerCase();
    let visibleCount = 0;

    Array.from(stockSelect.options).forEach((option, index) => {
        if (index === 0) {
            return;
        }
        const matches = option.dataset.search.toLowerCase().includes(searchTerm);
        option.hidden = !matches;
        visibleCount += matches ? 1 : 0;
    });

    if (stockFilterStatus) {
        stockFilterStatus.textContent = `${visibleCount} stock${visibleCount === 1 ? "" : "s"} match`;
    }
    if (stockSelect.value && stockSelect.selectedOptions[0].hidden) {
        stockSelect.value = "";
    }
});

const providerSearchInput = document.getElementById("stock-search");
const providerSearchStatus = document.getElementById("provider-search-status");
const providerSearchResults = document.getElementById("provider-search-results");
let providerSearchTimer = null;
let providerSearchController = null;

function escapeHtml(value) {
    const element = document.createElement("span");
    element.textContent = value == null ? "" : String(value);
    return element.innerHTML;
}

function renderProviderResults(payload) {
    if (!providerSearchResults) return;
    if (!payload.results.length) {
        providerSearchResults.innerHTML = `
            <div class="empty-result panel-card">
                <span class="empty-icon">◇</span>
                <h2>Stock search</h2>
                <p>${escapeHtml(payload.message || "No verified securities found.")}</p>
            </div>`;
        return;
    }

    providerSearchResults.innerHTML = `<div class="stock-grid">${payload.results.map((stock) => `
        <article class="stock-card">
            <div class="stock-card-top">
                <span class="stock-symbol">${escapeHtml(stock.symbol)}</span>
                <span class="exchange-tag">${escapeHtml(stock.exchange_name)}</span>
            </div>
            <h2>${escapeHtml(stock.company_name)}</h2>
            <div class="stock-details">
                <div><span>Country</span><strong>${escapeHtml(stock.country || "Not available")}</strong></div>
                <div><span>Currency</span><strong>${escapeHtml(stock.currency || "Not available")}</strong></div>
                <div><span>Type</span><strong>${escapeHtml(stock.instrument_type || "Not available")}</strong></div>
                <div><span>MIC</span><strong>${escapeHtml(stock.mic_code || "Not available")}</strong></div>
            </div>
            <form method="post" action="/stocks/add">
                <input type="hidden" name="csrf_token" value="${escapeHtml(document.querySelector('input[name="csrf_token"]')?.value || "")}">
                <input type="hidden" name="symbol" value="${escapeHtml(stock.symbol)}">
                <input type="hidden" name="company_name" value="${escapeHtml(stock.company_name)}">
                <input type="hidden" name="exchange_name" value="${escapeHtml(stock.exchange_name)}">
                <button class="watch-button" type="submit">Add to stock database <span>＋</span></button>
            </form>
        </article>`).join("")}</div>`;
}

providerSearchInput?.addEventListener("input", () => {
    const query = providerSearchInput.value.trim();
    clearTimeout(providerSearchTimer);
    providerSearchController?.abort();
    if (!query) {
        providerSearchStatus.textContent = "";
        return;
    }
    providerSearchStatus.textContent = "Searching verified market listings…";
    providerSearchTimer = setTimeout(async () => {
        providerSearchController = new AbortController();
        try {
            const response = await fetch(`/stocks/search?q=${encodeURIComponent(query)}`, {
                headers: { "Accept": "application/json" },
                signal: providerSearchController.signal,
            });
            const payload = await response.json();
            providerSearchStatus.textContent = payload.message || `${payload.results.length} verified result${payload.results.length === 1 ? "" : "s"} found`;
            renderProviderResults(payload);
        } catch (error) {
            if (error.name !== "AbortError") {
                providerSearchStatus.textContent = "Stock search is temporarily unavailable.";
            }
        }
    }, 450);
});
