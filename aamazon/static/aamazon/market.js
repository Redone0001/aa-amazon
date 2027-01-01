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
    const packedVolume = cm3 => {
        const fraction = String(cm3 % 1000000n).padStart(6, "0").replace(/0+$/, "");
        return (cm3 / 1000000n).toLocaleString("en-US") + (fraction ? "." + fraction : "") + " m³";
    };
    const countLabel = (n, noun) => format(n, 0) + " " + noun + (n === 1 ? "" : "s");
    const setCopyButton = (button, value) => {
        if (button.dataset.copy !== value && button.classList.contains("copied")) {
            button.classList.remove("copied");
            button.querySelector("i").classList.replace("fa-check", "fa-copy");
        }
        button.dataset.copy = value;
        button.disabled = !value;
    };
    const pickup = market.querySelector(".pickup");
    const updatePickup = quantities => {
        if (!pickup) return;
        const lines = [];
        for (const item of pickup.querySelectorAll("li")) {
            let total = 0;
            const details = [];
            for (const variant of item.querySelectorAll("[data-pickup-key]")) {
                const units = quantities.get(variant.dataset.pickupKey) || 0;
                variant.hidden = !units;
                if (!units) continue;
                total += units;
                const count = variant.querySelector("[data-version-units]");
                if (count) count.textContent = format(units, 0) + " ×";
                details.push(variant.textContent.trim());
            }
            item.hidden = !total;
            if (!total) continue;
            const quantity = format(total, 0) + " ×";
            item.querySelector("[data-pickup-units]").textContent = quantity;
            const title = item.querySelector("[data-pickup-title]").textContent;
            lines.push(quantity + " " + title + " — " + details.join(" / "));
        }
        pickup.querySelector("[data-pickup-count]").textContent = countLabel(lines.length, "listing");
        pickup.querySelector("[data-pickup-empty]").hidden = Boolean(lines.length);
        const copy = pickup.querySelector("[data-copy-pickup]");
        copy.hidden = false;
        setCopyButton(copy, lines.join("\n"));
    };
    const adjustments = market.querySelector("#adjust-orders");
    if (adjustments) {
        const all = adjustments.querySelector("[data-all]");
        const boxes = [...adjustments.querySelectorAll('input[name="listing"]')];
        const update = () => {
            const checked = boxes.filter(box => box.checked);
            const total = field => checked.reduce((sum, box) => sum + centsOf(box.dataset[field]), 0n);
            const count = field => checked.reduce((sum, box) => sum + Number(box.dataset[field]), 0);
            all.checked = checked.length === boxes.length;
            all.indeterminate = checked.length > 0 && !all.checked;
            adjustments.querySelector("button").disabled = checked.length === 0;
            adjustments.querySelector("[data-count]").textContent = checked.length
                ? countLabel(checked.length, "listing") + " · " + countLabel(count("orders"), "order")
                    + " · " + countLabel(count("units"), "unit")
                : "Select listings to review the total.";
            adjustments.querySelector("[data-total]").textContent = checked.length
                ? money(total("before")) + " → " + money(total("after")) : "";
        };
        all.parentElement.hidden = false;
        all.addEventListener("change", () => {
            for (const box of boxes) box.checked = all.checked;
        });
        adjustments.addEventListener("change", update);
        window.addEventListener("pageshow", update);
        update();
    }
    const queue = market.querySelector("#claim-orders");
    if (queue) {
        const filters = market.querySelector(".queue-filters");
        if (filters) {
            const formValues = () => new URLSearchParams(new FormData(filters)).toString();
            const applied = formValues();
            const pending = market.querySelector("[data-pending-filters]");
            const claimAll = market.querySelector("#claim-all button");
            const checkFilters = () => {
                const changed = applied !== formValues();
                pending.hidden = !changed;
                if (claimAll) claimAll.disabled = changed;
            };
            filters.addEventListener("input", checkFilters);
            filters.addEventListener("change", checkFilters);
            window.addEventListener("pageshow", checkFilters);
            const toggle = market.querySelector("[data-toggle-filters]");
            const setFilters = open => {
                filters.hidden = !open;
                toggle.setAttribute("aria-expanded", String(open));
            };
            const narrow = window.matchMedia("(max-width: 720px)");
            const layout = () => {
                toggle.hidden = !narrow.matches;
                setFilters(!narrow.matches || Boolean(location.search));
            };
            toggle.addEventListener("click", () => setFilters(filters.hidden));
            narrow.addEventListener("change", layout);
            layout();
            const picker = filters.querySelector(".queue-listing details");
            const search = picker.querySelector('input[type="search"]');
            const listings = [...picker.querySelectorAll('input[name="listing"]')];
            const summary = picker.querySelector("summary");
            const updateListings = () => {
                const names = listings.filter(box => box.checked).map(box => box.labels[0].textContent.trim());
                summary.title = names.join(", ");
                summary.querySelector("span").textContent = names.length > 1
                    ? countLabel(names.length, "listing") + " selected" : names[0] || "All listings";
            };
            const searchListings = () => {
                const term = search.value.trim().toLowerCase();
                for (const box of listings) {
                    box.labels[0].hidden = !box.labels[0].textContent.toLowerCase().includes(term);
                }
                picker.querySelector("[data-no-listings]").hidden = listings.some(box => !box.labels[0].hidden);
            };
            const closePicker = () => {
                picker.open = false;
                summary.focus();
            };
            search.hidden = picker.querySelector(".listing-actions").hidden = false;
            search.addEventListener("input", searchListings);
            picker.addEventListener("change", updateListings);
            picker.addEventListener("toggle", () => {
                if (!picker.open) {
                    search.value = "";
                    searchListings();
                }
            });
            picker.addEventListener("keydown", event => {
                if (event.key === "Escape" || (event.key === "Enter" && event.target === search)) {
                    event.preventDefault();
                    closePicker();
                }
            });
            picker.querySelector("[data-clear-listings]").addEventListener("click", () => {
                for (const box of listings) box.checked = false;
                search.value = "";
                searchListings();
                updateListings();
                checkFilters();
            });
            document.addEventListener("click", event => {
                if (!picker.contains(event.target)) picker.open = false;
            });
            updateListings();
        }
        const review = queue.hasAttribute("data-review");
        const amounts = new Map(Object.entries(JSON.parse(market.querySelector("#queue-amounts").textContent)));
        const key = queue.dataset.selectionKey;
        const boxes = [...market.querySelectorAll('input[form="claim-orders"][name="chosen"]')].filter(input => {
            // An order may have appeared after the server calculated the queue totals.
            input.disabled = !amounts.has(input.dataset.key);
            return !input.disabled;
        });
        const visible = new Set(boxes.map(input => input.dataset.key));
        const page = queue.querySelector("[data-page]");
        const clear = queue.querySelector("[data-clear-selection]");
        const notice = market.querySelector("[data-selection-notice]");
        const warn = text => {
            notice.textContent = text;
            notice.hidden = false;
        };
        // Keep only order IDs and revisions in this tab, never player or delivery details.
        const selected = new Set();
        const update = () => {
            let units = 0, total = 0n, volume = 0n, unknown = 0;
            const quantities = new Map();
            const offPage = [];
            for (const id of selected) {
                const [quantity, amount, cm3, variant] = amounts.get(id);
                units += quantity;
                total += centsOf(amount);
                if (review) {
                    const key = String(variant);
                    quantities.set(key, (quantities.get(key) || 0) + quantity);
                    if (cm3 === null) unknown++;
                    else volume += BigInt(cm3);
                }
                if (!visible.has(id)) offPage.push(id);
            }
            if (!review) queue.elements.off_page.value = offPage.join(" ");
            const checked = selected.size - offPage.length;
            page.checked = checked > 0 && checked === boxes.length;
            page.indeterminate = checked > 0 && checked < boxes.length;
            page.closest("label").hidden = !boxes.length;
            clear.hidden = !selected.size;
            queue.hidden = !boxes.length && !selected.size;
            queue.querySelector('[type="submit"]').disabled = !selected.size;
            queue.querySelector("[data-selected-count]").textContent =
                countLabel(selected.size, "order") + " · " + countLabel(units, "unit");
            queue.querySelector("[data-selected-total]").textContent = money(total) + " selected";
            if (review) {
                updatePickup(quantities);
                const known = packedVolume(volume);
                let label = known + " packed";
                if (unknown) {
                    label = unknown === selected.size ? "Volume unknown"
                        : known + " known · " + format(unknown, 0) + " unknown";
                }
                queue.querySelector("[data-selected-volume]").textContent = label;
            } else {
                queue.querySelector("[data-hidden-count]").textContent = offPage.length
                    ? format(offPage.length, 0) + " off this page" : "";
            }
            try {
                if (selected.size) sessionStorage.setItem(key, JSON.stringify([...selected]));
                else sessionStorage.removeItem(key);
            } catch {
                warn("Tab storage is unavailable. Selections will only last on this page.");
            }
        };
        const select = input => {
            if (input.checked) selected.add(input.dataset.key);
            else selected.delete(input.dataset.key);
        };
        for (const input of boxes) {
            input.addEventListener("change", () => { select(input); update(); });
        }
        page.addEventListener("change", () => {
            for (const input of boxes) {
                input.checked = page.checked;
                select(input);
            }
            update();
        });
        clear.addEventListener("click", () => {
            selected.clear();
            for (const input of boxes) input.checked = false;
            update();
        });
        const restore = () => {
            selected.clear();
            let stored = [];
            try {
                stored = JSON.parse(sessionStorage.getItem(key) || "[]");
            } catch { /* The current page still works without tab storage. */ }
            if (!Array.isArray(stored)) stored = [];
            for (const id of stored) {
                if (amounts.has(id)) selected.add(id);
            }
            if (stored.length > selected.size && !review) {
                warn("Orders that changed or are no longer available were removed from your selection.");
            }
            for (const input of boxes) input.checked = selected.has(input.dataset.key);
            update();
        };
        if (review) {
            // A review can span many pages. Submit one field even for thousands of checks.
            queue.addEventListener("formdata", ({formData}) => {
                formData.set("chosen_ids", formData.getAll("chosen").join(" "));
                formData.delete("chosen");
            });
            boxes.forEach(select);
            update();
        } else {
            restore();
        }
        window.addEventListener("pageshow", event => {
            if (event.persisted) restore();
        });
    }
    const confirmAllClaims = form => {
        const {orders, units, isk} = form.elements.scope.dataset;
        const question = `Claim ${countLabel(Number(orders), "order")} · ${countLabel(Number(units), "unit")}?\n${money(centsOf(isk))}\n\nAll matching pages, regardless of checkboxes`;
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
        setCopyButton(field.closest(".copy-value").querySelector("[data-copy]"), value);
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
        const proceed = event.target.id === "claim-all"
            ? confirmAllClaims(event.target) : !question || window.confirm(question);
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
        status.textContent = button.hasAttribute("data-copy-pickup") ? "Pickup list copied" : "Copied " + value;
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
