const screens = [
    ["market", "Marketplace", "Find listings by item, seller or location. Compare unit prices and delivery times."],
    ["cart", "Shopping cart", "Check quantities, notes and the amount each character needs, then place all orders at once."],
    ["cart-empty", "Empty cart", "Return to the marketplace to add a listing."],
    ["listing", "New listing", "Enter a price in ISK, millions or billions. Check the exact amount before publishing."],
    ["listings", "My listings", "Edit, pause or delete an offer. Existing orders keep their agreed terms."],
    ["delete-listing", "Delete listing", "Check the offer and open order count. Deleting cancels stock alerts and preserves sales history."],
    ["checkout", "Place order", "Choose a receiving character and order up to five available ships."],
    ["sold-out", "Stock alerts", "Join or cancel a one-time alert when a listing sells out."],
    ["notifications", "Notifications", "Choose which updates reach your AA inbox and Discord. Discord summaries run every 30 minutes by default."],
    ["schedule", "Discord schedule", "Set an interval, fixed UTC times or an overnight delivery window. Immediate DMs are also available."],
    ["orders", "My orders", "See how much ISK each delivery character needs. Select a character to filter purchases."],
    ["history", "Order history", "Review completed, withdrawn and declined orders separately from active purchases."],
    ["summary", "Sales summary", "Sellers can compare units and orders in the pipeline with completed sales."],
    ["team-new", "List for a team", "Publish under a shared team name with one price, delivery estimate and stock count."],
    ["team-listings", "Shared listings", "Each authorised seeder can manage the same offers and remaining units."],
    ["buyer-view", "Buyer view", "Order from your team as a buyer. Another eligible seeder claims and delivers the order."],
    ["team-order", "Order from a team", "The buyer’s stock is reserved while the team chooses who will deliver."],
    ["team-queue", "Team queue", "Compare available orders, the full pipeline and filtered results. Keep track of selected ISK and units as you scroll."],
    ["team-update", "Update team orders", "Managers can compare fit changes and the exact totals for claimed and unclaimed orders before applying new terms."],
    ["team-listing-filter", "Filter listings", "Search and check several listings together. Apply filters before claiming every match."],
    ["team-breakdown", "By listing", "Compare order counts, quantities and exact ISK by listing across all matching pages."],
    ["pickup-large", "Pickup list", "See the checked quantities by listing and saved version. Copy the list of items and destinations before you claim."],
    ["team-review", "Review selection", "Check packed m³, ISK and quantities across pages. Uncheck orders to update the totals. Claim selected confirms the checked orders immediately."],
    ["team-pipeline", "Full pipeline", "Check who has claimed each order. Buyer notes and delivery characters stay private until claim."],
    ["combine", "My contracts", "Check grouped items, quantities and notes. Prepare a single contract or send orders separately."],
    ["select-orders", "Choose ready orders", "Prepare four orders for the same pilot now. The unchecked order stays claimed for later."],
    ["prepared", "Combined contract", "Copy one title, exact amount and recipient into a private item exchange in EVE."],
    ["sources", "Contract sync", "Authorize character or corporation contracts and check the status of each source."],
    ["delivery", "Seller delivery", "Copy the order reference for a private contract or request direct trade confirmation."],
    ["sent", "Contract sent", "An outstanding contract is visible to the buyer before the exchange completes."],
    ["receipt", "Direct trade", "The buyer can confirm receipt. The order also shows when withdrawal becomes available."],
    ["import", "Request import", "Share a Janice appraisal link or paste names and quantities for an importer."],
    ["desk", "Import desk", "Importers can register for alerts when a buyer submits a new request."],
    ["desk-registered", "Import alerts", "Unregister to stop alerts. You can still browse requests and send quotes."],
    ["quote", "Send quote", "The importer quotes the total price, including fees, and a delivery estimate."],
    ["quote-contract", "Contract a quote", "Copy the receiving character, exact price and title before the buyer has accepted the quote."],
    ["accept", "Review quote", "The buyer can accept, decline to seek another quote or withdraw the request."],
    ["quote-sent", "Contract pending", "Accepting the matching EVE contract completes the import on sync. AA cannot cancel an EVE contract."]
];
const dark = document.documentElement.dataset.theme === "darkly";
const theme = dark ? "Darkly" : "Flatly";
document.querySelector("main").innerHTML = `
<header>
    <div><h1>AAmazon</h1><small>Alliance Auth 5.7.1 · ${theme} theme</small></div>
    <a id="theme">Switch to ${dark ? "Flatly" : "Darkly"}</a>
    <nav aria-label="Screen review">
        <select id="screen" aria-label="Screen"></select>
        <button data-layout="desktop">Desktop</button>
        <button data-layout="mobile">Phone</button>
        <button data-layout="compare">Compare</button>
    </nav>
</header>
<div class="step">
    <p id="caption" aria-live="polite"></p>
    <button id="prev" aria-label="Previous screen">←</button>
    <span id="position"></span>
    <button id="next" aria-label="Next screen">→</button>
</div>
<div id="panes">
    <a class="wide" target="_blank" rel="noopener"><img alt="Desktop"></a>
    <a class="phone" target="_blank" rel="noopener"><img alt="Phone"></a>
</div>
<footer>These screenshots use fictional pilots, AA icons in place of portraits and simulated contracts. Open any image at full size or use the arrow keys to browse. <a href="discord.html">Preview Discord DMs</a></footer>
`;
const select = document.querySelector("#screen");
const layouts = document.querySelectorAll("[data-layout]");
const panes = document.querySelector("#panes");
screens.forEach(([key, title]) => select.add(new Option(title, key)));
function render(index) {
    select.selectedIndex = (index + screens.length) % screens.length;
    const [key, title, caption] = screens[select.selectedIndex];
    document.querySelector("#theme").href = (dark ? "review.html" : "darkly.html") + "#" + key;
    document.querySelector("#caption").textContent = caption;
    document.querySelector("#position").textContent = (select.selectedIndex + 1) + " / " + screens.length;
    for (const link of panes.children) {
        const mobile = link.classList.contains("phone");
        const img = link.querySelector("img");
        img.alt = theme + " · " + title + (mobile ? " on phone" : " on desktop");
        img.src = link.href = "screenshots/" + (dark ? "darkly/" : "") + key + (mobile ? "-mobile" : "") + ".png";
    }
}
function layout(name) {
    panes.className = name;
    layouts.forEach(btn => btn.setAttribute("aria-pressed", btn.dataset.layout === name));
}
layouts.forEach(btn => btn.onclick = () => layout(btn.dataset.layout));
select.onchange = () => render(select.selectedIndex);
document.querySelector("#prev").onclick = () => render(select.selectedIndex-1);
document.querySelector("#next").onclick = () => render(select.selectedIndex+1);
document.addEventListener("keydown", event => {
    if (event.target === select) return;
    if (event.key === "ArrowRight") render(select.selectedIndex+1);
    if (event.key === "ArrowLeft") render(select.selectedIndex-1);
});
layout(innerWidth <= 600 ? "mobile" : "compare");
render(Math.max(0, screens.findIndex(([key]) => key === location.hash.slice(1))));
