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
    const preferences = market.querySelector("[data-notification-form]");
    if (preferences) {
        const switches = [...preferences.querySelectorAll("[data-channel]")];
        const defaults = preferences.querySelector("[data-notice-defaults]");
        const status = preferences.querySelector("[data-notice-status]");
        const columns = [...preferences.querySelectorAll("[data-all]")].map(master => {
            const panel = master.closest(".notice-panel");
            const inputs = switches.filter(input => panel.contains(input) && input.dataset.channel === master.dataset.all);
            master.hidden = false;
            master.addEventListener("change", () => {
                for (const input of inputs) input.checked = master.checked;
            });
            return {master, inputs};
        });
        const timing = preferences.querySelector("[data-discord-timing]");
        const fields = [...preferences.querySelectorAll("[data-timing]")].map(container => {
            const input = container.querySelector("select, input");
            return {container, input, name: container.dataset.timing, original: input.value};
        });
        const timingChanged = () => fields.some(({input, original}) => !input.disabled && input.value !== original);
        const dirty = () => timingChanged() || switches.some(input => input.checked !== input.defaultChecked);
        const update = () => {
            if (timing) {
                const mode = timing.querySelector("select").value;
                const active = {immediate: [], interval: ["minutes"], daily: ["times"], window: ["minutes", "start", "end"]};
                for (const {container, input, name} of fields) {
                    input.disabled = container.hidden = name !== "mode" && !active[mode]?.includes(name);
                }
                for (const hint of timing.querySelectorAll("[data-mode-help]")) {
                    hint.hidden = hint.dataset.modeHelp !== mode;
                }
                timing.querySelector("[data-current-slot]").hidden = timingChanged();
            }
            for (const {master, inputs} of columns) {
                const count = inputs.filter(input => input.checked).length;
                master.checked = count === inputs.length;
                master.indeterminate = count > 0 && !master.checked;
            }
            status.textContent = dirty() ? "Unsaved changes" : "";
        };
        defaults.hidden = false;
        defaults.addEventListener("click", () => {
            for (const input of switches) input.checked = input.dataset.default === "on";
            for (const {input, name} of fields) {
                input.value = {mode: "interval", minutes: "30", times: "", start: "08:00", end: "22:00"}[name];
            }
            update();
        });
        timing?.addEventListener("input", update);
        preferences.addEventListener("change", update);
        const warn = event => {
            if (dirty()) {
                event.preventDefault();
                event.returnValue = true;
            }
        };
        window.addEventListener("beforeunload", warn);
        preferences.addEventListener("submit", () => window.removeEventListener("beforeunload", warn));
        update();
    }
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
