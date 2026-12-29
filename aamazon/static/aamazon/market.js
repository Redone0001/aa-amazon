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
    const updateCopy = (field, value) => {
        const button = field.closest(".copy-value").querySelector("[data-copy]");
        button.dataset.copy = value;
        button.disabled = !value;
    };
    const recipient = market.querySelector("select[name=recipient]");
    if (recipient) {
        const update = () => updateCopy(recipient, recipient.selectedOptions[0]?.textContent.trim() || "");
        recipient.addEventListener("change", update);
        update();
    }
    const total = market.querySelector("[data-unit-price]");
    if (total) {
        const quantity = total.closest("form").elements.quantity;
        const steps = market.querySelectorAll("[data-quantity]");
        steps.forEach(button => button.addEventListener("click", () => {
            if (button.dataset.quantity === "1") quantity.stepUp();
            else quantity.stepDown();
            quantity.dispatchEvent(new Event("input", {bubbles: true}));
        }));
        const unitCents = Math.round(Number(total.dataset.unitPrice) * 100);
        const update = () => {
            steps.forEach(button => {
                button.disabled = button.dataset.quantity === "1"
                    ? quantity.valueAsNumber >= Number(quantity.max)
                    : quantity.valueAsNumber <= Number(quantity.min);
            });
            const cents = unitCents * quantity.valueAsNumber;
            const value = cents / 100;
            const valid = cents > 0 && cents <= 999999999999999 && quantity.validity.valid;
            total.querySelector("strong").textContent = valid ? short(value) : "—";
            total.querySelector("span").textContent = valid && value >= 1e6 ? exact(value) : "";
            updateCopy(total, valid ? value.toFixed(2).replace(/\.00$/, "") : "");
        };
        quantity.addEventListener("input", update);
        update();
    }
    market.addEventListener("submit", event => {
        const question = event.submitter?.dataset.confirm;
        if (question && !window.confirm(question)) event.preventDefault();
    });
    const status = market.querySelector("[data-copy-status]");
    market.addEventListener("click", async event => {
        const button = event.target.closest("button[data-copy]");
        if (!button?.dataset.copy || button.disabled) return;
        const value = button.dataset.copy;
        try {
            await navigator.clipboard.writeText(value);
        } catch {
            window.prompt("Copy this value", value);
            return;
        }
        status.textContent = "Copied " + value;
        const icon = button.querySelector("i");
        icon.classList.replace("fa-copy", "fa-check");
        button.classList.add("copied");
        clearTimeout(button.copyTimer);
        button.copyTimer = setTimeout(() => {
            button.classList.remove("copied");
            icon.classList.replace("fa-check", "fa-copy");
        }, 1500);
    });
})();
