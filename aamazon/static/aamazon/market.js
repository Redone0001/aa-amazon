(() => {
    const market = document.querySelector(".aamazon");
    if (!market) return;
    const format = (amount, digits) => amount.toLocaleString("en-US", {maximumFractionDigits: digits});
    const exact = amount => format(amount, 2) + " ISK";
    // Entire carts and queues can exceed JavaScript's safe integer range in cents.
    const centsOf = text => {
        const [whole, fraction = ""] = text.split(".");
        return BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0"));
    };
    const priceText = (cents, grouped = false) => {
        const fraction = cents % 100n;
        const whole = cents / 100n;
        return (grouped ? whole.toLocaleString("en-US") : String(whole))
            + (fraction ? "." + String(fraction).padStart(2, "0") : "");
    };
    const money = cents => priceText(cents, true) + " ISK";
    const countLabel = (n, noun) => format(n, 0) + " " + noun + (n === 1 ? "" : "s");
    const confirmClaims = event => {
        const claims = event.target;
        const all = event.submitter?.value === "all";
        const selected = all ? [claims.elements.scope.selectedOptions[0]]
            : [...market.querySelectorAll('input[form="claim-orders"][name="chosen"]:checked')];
        if (!selected.length) {
            window.alert("Select at least one order to claim.");
            return false;
        }
        let orders = 0, units = 0, total = 0n;
        for (const {dataset} of selected) {
            orders += Number(dataset.orders || 1);
            units += Number(dataset.units);
            total += centsOf(dataset.isk);
        }
        const scope = all ? "All matching pages" : "Selected orders";
        const question = `Claim ${countLabel(orders, "order")} · ${countLabel(units, "unit")}?\n${money(total)}\n\n${scope}`;
        return window.confirm(question);
    };
    const short = amount => {
        if (amount >= 1e9) return format(amount / 1e9, 3) + " B ISK";
        if (amount >= 1e6) return format(amount / 1e6, 3) + " M ISK";
        return exact(amount);
    };
    const addToCart = async form => {
        const button = form.querySelector("button");
        const feedback = form.nextElementSibling;
        const count = market.querySelector("[data-cart-count]");
        if (button.disabled) return;
        button.disabled = true;
        try {
            const response = await fetch(form.action, {
                method: "POST", body: new FormData(form), headers: {Accept: "application/json"},
                mode: "same-origin", redirect: "error"
            });
            const data = await response.json();
            if (response.ok && data.count) {
                count.hidden = false;
                count.textContent = Math.max(Number(count.textContent), data.count);
                button.querySelector("i").classList.replace("fa-cart-plus", "fa-check");
                feedback.querySelector("span").textContent = "Added · ";
            } else {
                feedback.querySelector("span").textContent = (data.error || "Listing unavailable.") + " ";
            }
        } catch {
            feedback.querySelector("span").textContent = "Check your cart before retrying. ";
        } finally {
            feedback.hidden = false;
            button.disabled = false;
        }
    };
    const cart = market.querySelector("[data-cart]");
    if (cart) {
        const lines = [...cart.querySelectorAll(".cart-line")];
        const update = () => {
            const balances = new Map();
            let total = 0n, units = 0, valid = true;
            for (const line of lines) {
                const quantity = line.querySelector('input[type="number"]');
                const recipient = line.querySelector("select");
                const output = line.querySelector("output");
                if (!quantity.validity.valid || !recipient.value) {
                    output.textContent = "—";
                    valid = false;
                    continue;
                }
                const subtotal = centsOf(line.dataset.price) * BigInt(quantity.valueAsNumber);
                const name = recipient.selectedOptions[0].textContent;
                balances.set(name, (balances.get(name) || 0n) + subtotal);
                output.textContent = money(subtotal);
                total += subtotal;
                units += quantity.valueAsNumber;
            }
            const list = cart.querySelector("[data-balances]");
            list.replaceChildren();
            for (const [name, balance] of balances) {
                const row = document.createElement("div");
                const key = document.createElement("dt");
                const value = document.createElement("dd");
                key.textContent = name;
                value.textContent = money(balance);
                row.append(key, value);
                list.append(row);
            }
            cart.querySelector("[data-cart-total]").textContent = valid ? money(total) : "—";
            cart.querySelector("[data-count]").textContent = valid
                ? countLabel(lines.length, "order") + " · " + countLabel(units, "unit")
                : "Check the quantities and receiving characters.";
        };
        cart.addEventListener("input", update);
        cart.addEventListener("change", update);
        update();
    }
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
        if (button.dataset.copy !== value && button.classList.contains("copied")) {
            button.classList.remove("copied");
            button.querySelector("i").classList.replace("fa-check", "fa-copy");
        }
        button.dataset.copy = value;
        button.disabled = !value;
    };
    for (const form of market.querySelectorAll("[data-prepare]")) {
        const card = form.closest(".delivery-card");
        const choices = [...card.querySelectorAll('input[name="chosen"]')];
        const due = card.querySelector("[data-earliest]");
        const amount = form.querySelector("[data-total]");
        const single = form.querySelector("[data-single]");
        const prepare = form.querySelector('[value="prepare"]');
        const hint = form.querySelector("[data-hint]");
        const combinedHint = hint.textContent;
        const update = () => {
            const selected = choices.filter(input => input.checked);
            const links = selected.map(input => input.closest(".delivery-item").querySelector("[data-order]"));
            const units = selected.reduce((sum, input) => sum + Number(input.dataset.units), 0);
            const total = selected.reduce((sum, input) => sum + centsOf(input.dataset.isk), 0n);
            form.querySelector("[data-count]").textContent =
                selected.length + " of " + countLabel(choices.length, "order") + " selected · " + countLabel(units, "unit");
            amount.textContent = money(total);
            updateCopy(amount, selected.length ? priceText(total) : "");
            updateCopy(form.querySelector("[data-ids]"), links.map(link => link.textContent).join(" "));
            // The server sorts each card by delivery deadline.
            due.hidden = !selected.length;
            if (selected.length) due.querySelector("span").textContent = selected[0].dataset.due;
            single.hidden = selected.length !== 1;
            prepare.hidden = selected.length === 1;
            prepare.disabled = selected.length < 2;
            if (selected.length === 1) {
                single.href = links[0].href;
                single.textContent = "Send " + links[0].textContent + " separately";
                hint.textContent = "Use this order’s own title for a single contract.";
            } else {
                hint.textContent = selected.length ? combinedHint : "Select orders to prepare a contract.";
            }
        };
        card.addEventListener("change", update);
        window.addEventListener("pageshow", update);
        update();
        form.querySelector("[data-selection]").hidden = false;
    }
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
    // AA marks each form as submitting at the target. Cancel before its listener runs.
    market.addEventListener("submit", event => {
        if (event.target.matches(".buy-actions") && window.fetch) {
            event.preventDefault();
            event.stopPropagation();
            addToCart(event.target);
            return;
        }
        const question = event.submitter?.dataset.confirm;
        const proceed = event.target.id === "claim-orders"
            ? confirmClaims(event) : !question || window.confirm(question);
        if (!proceed) {
            event.preventDefault();
            event.stopPropagation();
        }
    }, true);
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
