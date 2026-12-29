(() => {
    const market = document.querySelector(".aamazon");
    if (!market) return;
    const format = (amount, digits) => amount.toLocaleString("en-US", {maximumFractionDigits: digits});
    const exact = amount => format(amount, 2) + " ISK";
    const short = amount => {
        if (amount >= 1e9) return format(amount / 1e9, 3) + " B ISK";
        if (amount >= 1e6) return format(amount / 1e6, 3) + " M ISK";
        return exact(amount);
    };
    const preview = market.querySelector("[data-price-preview]");
    if (preview) {
        const {amount, scale} = preview.closest("form").elements;
        const update = () => {
            const price = amount.valueAsNumber * {B: 1e9, M: 1e6, ISK: 1}[scale.value];
            preview.textContent = price >= 1e6 ? short(price) + " · " + exact(price) : price > 0 ? exact(price) : "";
        };
        amount.addEventListener("input", update);
        scale.addEventListener("change", update);
        update();
    }
    const total = market.querySelector("[data-unit-price]");
    if (total) {
        const quantity = total.closest("form").elements.quantity;
        const update = () => {
            const value = Number(total.dataset.unitPrice) * quantity.valueAsNumber;
            const valid = value > 0 && quantity.validity.valid;
            total.querySelector("strong").textContent = valid ? short(value) : "—";
            total.querySelector("span").textContent = valid && value >= 1e6 ? exact(value) : "";
        };
        quantity.addEventListener("input", update);
        update();
    }
    market.addEventListener("submit", event => {
        const question = event.submitter?.dataset.confirm;
        if (question && !window.confirm(question)) event.preventDefault();
    });
    const copy = market.querySelector("[data-copy]");
    copy?.addEventListener("click", async () => {
        try {
            await navigator.clipboard.writeText(copy.dataset.copy);
            copy.textContent = "Copied";
        } catch {
            window.getSelection().selectAllChildren(copy.previousElementSibling);
            copy.textContent = "Selected";
        }
    });
})();
