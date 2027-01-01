# AAmazon

An ordering module for Alliance Auth. Sellers offer fitted ships, modules, services and other goods. Buyers can also ask an importer to source a list of items. AAmazon tracks the agreement and delivery. ISK, items and contracts stay in EVE.

[Darkly](docs/darkly-overview.png) · [Flatly](docs/flatly-overview.png) · [Desktop marketplace](docs/screenshots/market.png) · [Phone marketplace](docs/screenshots/market-mobile.png) · [Discord summary](docs/discord-summary.png) · [Immediate DMs](docs/discord-preview.png)

![Marketplace on desktop and phone with AA's Darkly theme](docs/darkly-overview.png)

Version 0.17.1 keeps team claims and returns out of buyers’ AA inboxes and Discord messages. Buyers can follow the assignment in **My orders**. Eligible seeders still receive return alerts according to their preferences.

**Upgrading from 0.17.0** requires installing the wheel, reloading the AA web processes and restarting Celery workers. No database migration or static asset update is required.

**Upgrading from 0.16.0** also requires collecting static files for the [pickup list](docs/screenshots/darkly/pickup-large.png). Refresh open queue pages.

**Upgrading to 0.16.0** requires migration `0011_team_order_adjustments`. Back up your database, install the package, run `python manage.py migrate aamazon`, collect static files and reload AA's web processes and Celery workers. The migration adds order history fields and registers the new permission. Existing orders and permission assignments stay unchanged. No schedule change is needed.

## Install on Alliance Auth 5

This release targets AA 5.7.1 through the 5.x series, Python 3.12–3.14 and django-esi 10.2. Use the same virtual environment as the AA site. From this checkout run `python -m pip install .`, or install the built wheel with `python -m pip install /path/to/aa_amazon-0.17.1-py3-none-any.whl`.

To install the [published release](https://github.com/Redone0001/aa-amazon/releases/tag/v0.17.1) directly, run

```sh
python -m pip install https://github.com/Redone0001/aa-amazon/releases/download/v0.17.1/aa_amazon-0.17.1-py3-none-any.whl
```

Add the following to the site's `settings/local.py`. The Beat entry is for automatic contract checks. Skip that entry if you only want manual trades.

```python
from celery.schedules import crontab

INSTALLED_APPS += ["aamazon"]
CELERYBEAT_SCHEDULE["aamazon-check-contracts"] = {
    "task": "aamazon.tasks.check_contracts",
    "schedule": crontab(minute="*/10"),
    "apply_offset": True,
}
```

For contract tracking, enable the relevant read scopes for AA's EVE SSO application. Each pilot authorizes the scope when connecting a source. The login scopes can stay as they are.

- `esi-contracts.read_character_contracts.v1` for personal contracts
- `esi-contracts.read_corporation_contracts.v1` for corporation contracts

From the AA project directory run these commands, then reload the site's web processes, workers and Beat using the site's normal procedure.

```sh
python manage.py check
python manage.py migrate
python manage.py collectstatic --noinput
```

AA adds the **AAmazon** menu item and mounts the app at `/aamazon/`. Give users a main character and assign permissions via AA groups or states.

| Permission | Access |
| --- | --- |
| `aamazon.basic_access` | Browse, purchase, request imports and view personal orders and manage personal notifications |
| `aamazon.sell` | In addition to basic access, publish, edit, pause and delete your own offers, set stock, see your sales summary and work with teams linked to your AA groups |
| `aamazon.adjust_team_orders` | With basic access, seller permission and active team membership, review and apply current fits and prices to open ship orders for all teams where the user seeds |
| `aamazon.import_goods` | In addition to basic access, view the import desk, quote requests and opt in to alerts |

Both seller roles can connect contract sources. Only grant the importer role to people who may see open requests, including their item lists, appraisal links, delivery locations and notes.

## Shopping cart

1. On **Marketplace**, select the cart icon beside **Order** to add one item and continue browsing. You can also open **Order**, select a character and quantity, add a note and choose **Add to cart**. The original **Place order** button still buys a single listing immediately.
2. Open **Cart**. Each row becomes a separate order. Choose an owned receiving character and quantity for each row. Add the same listing twice to split a purchase between two characters. Review the exact total and the balance for each character. **Save cart** or **Continue shopping** saves edits on this AA account.
3. Select **Place all orders**. AAmazon rechecks listing terms, character ownership, seller availability and stock, including multiple rows for one listing. If a check fails, no purchases or reservations go through. Review the refreshed cart and try again. Prices and stock can change until checkout.
4. **My orders** shows the resulting orders and their deadlines. The normal notifications, withdrawal rules and team claim process apply to each order.

[Desktop cart](docs/screenshots/darkly/cart.png) · [Phone cart](docs/screenshots/cart-mobile.png)

## My orders

**My orders** opens on your active purchases. Each row shows what you ordered, the quantity, the receiving character, the seller or team, status, deadline and price. Select **View** for the order details. Sellers and importers can switch to **Sales** or **Both**.

**Total to pay** uses the agreed unit price and quantity on each purchase in progress or awaiting contract acceptance. The total includes unclaimed team orders and direct trades awaiting confirmation. It covers every page and stays the same when you filter the list. Select **In progress** or **Contracts sent** to see those orders. The copy button gives the exact amount in ISK. Requests and quotes appear in the list and count towards payment once you accept a quote.

Each delivery character has its own total, order count and unit count. Select a character to see their orders, or copy their exact ISK amount to fund that character. An order in a combined contract contributes only its own share.

Open **History** to review completed, withdrawn and declined orders. They stay out of the total. An exchange may take time to appear as completed while contract sync catches up. For a direct trade, confirm receipt on the order.

[Active purchases](docs/screenshots/darkly/orders.png) · [Phone purchases](docs/screenshots/darkly/orders-mobile.png) · [Order history](docs/screenshots/darkly/history.png)

## Team seeding

**Admin setup.** Open **Admin → AAmazon → Seeding teams → Add seeding team**. Enter the public name buyers should see and select an existing AA group. Each group can back one team. Each seeder needs an active account with a main character, `aamazon.basic_access` and `aamazon.sell`. Linking a group changes no permissions. A seller can belong to multiple teams.

**Shared catalogue.** In **AAmazon → Team seeding → Shared listings**, choose **New team listing**. You can also choose the team in **Sell as** when publishing a new listing. Everyone on the team can edit, pause, publish, restock and delete its offers. Buyers see one price, one delivery estimate and one available quantity. If another member enters the same item, fit, location, price and delivery time, AAmazon links to the existing offer. Edit its remaining stock to add units. Personal listings stay independent, including previously published offers.

**Buying from your team.** Select **Buyer view** beside the AAmazon heading in Marketplace or Team seeding. Use **Order** on a shared listing, choose your delivery character and quantity, then check **My orders** for the balance. Sold-out offers support **Notify me**. Another eligible seeder must be available to fulfil the order. The buyer cannot claim their own purchase, including through bulk claims. Your personal offers are hidden while shopping.

Select **Seeder view** to bring back management controls. This choice lasts for the current AA session. Team notifications, permission grants and direct links to seeder tools keep working while you shop.

**Delivery.** Checkout reserves stock once and starts the delivery and withdrawal clocks. Eligible team members get an invitation through their selected AA and Discord channels. The **Order queue** shows the item, quantity, total, location, reference and deadline alongside the buyer’s current AA main and corporation. Search by main or corporation, or copy the main’s name. If the main is missing, the queue shows “Main unavailable”. The selected delivery character and buyer notes stay private until claim. Select **Claim** before sending anything. Only the first successful claimant receives the delivery details and uses their own character or corporation contract sources. The buyer can see which seeder took the order.

**Order queue.** The queue opens on **To claim** with 50 orders per page. Choose 20 or 100 under **Per page**. **To claim** shows the orders you can take, excluding your purchases. **Full pipeline** includes assigned orders and sent contracts. Choose either total to return to that view. **Matching filters** covers the whole filtered result across all pages. All three show compact M/B ISK amounts with exact prices on hover.

**Filtering.** Open **Listings**, search and check as many listings as you like, then **Apply filters**. Combine the selection with location, status and deadline. **Search** finds listing titles, order references, buyers’ mains, corporations, locations and seeders. Switch to **Full pipeline** to find assigned orders by seeder. Sort by deadline, ISK, quantity, listing or buyer. Expand **By listing** to compare matching order counts, units and exact ISK. Select a row to narrow results to one listing. On phones, open **Filters and sorting** to see the controls.

**Bulk claims.** Choose the action that matches how you picked the orders.

- **Review selected** includes checked orders from other pages and filters. **Select page** toggles the eligible rows on this page. **Clear** removes the whole selection. The running total shows ISK, orders, units and how many selected orders are off the page. Review also shows packed m³ per order and updates the total as you uncheck rows. **Claim selected** claims the checked orders immediately. The browser remembers order IDs and revisions per team and user in this tab. Without tab storage, selections last only on the current page.
- **Claim all** covers every eligible order matching the applied filters on every page, regardless of checkboxes. Apply any pending filter changes first. Check the order count, unit count and exact ISK in the confirmation dialog.

Selecting an order does not reserve it. AA removes changed or unavailable orders when you review. If a selected order changes before you claim, the entire claim stops so you can review again. New orders arriving after the page loaded stay in the queue.

**Pickup list.** Open **Review selected** to see how many units of each listing to buy or move. Two orders for two and three Svipuls show as **5 × Svipul**. Check or uncheck orders to update the list, including selections from other pages. **Copy list** copies one line per selected listing with its quantity and delivery location. It omits buyer names, receiving characters and notes.

Listings with matching names have separate IDs. If one listing spans different saved fits or destinations, the list breaks the total down by version. Match the version labels to the order rows below. The numbers are local to this review. A change in price alone does not split a version.

**Packed volume.** Paste one unit’s complete EFT fit or Buy All list into **Description or fitting**. Use English item names, one per line. Include the packaged hull once (the EFT header already supplies it), modules, drones, ammo and other cargo. For Buy All, use an item name and quantity separated by a tab or space, such as `EMP S 1000`. Keep commentary out of the item list. Review reads the description saved at checkout, so later listing edits leave existing orders unchanged. It multiplies the listed contents by the order quantity. Services use 0 m³.

Volume estimates use the optional local EVE static data from `django-eveonline-sde` (`eve_sde`, tested with 2.0.0). If the data is unavailable, the fit lacks a hull or an item cannot be matched, the entire order shows **Unknown**. The m³ subtotal covers known orders only. All selected orders still count toward ISK, units and claims. Volume lookup runs only during review and makes no external requests.

**Handoffs.** Use **Return to team** only if you have not sent a contract or handed over the goods. The button disappears after AA detects a contract or you request direct trade confirmation. The handoff keeps the reservation and original deadlines. **Decline** closes the order and restores reserved stock. Removing a member from the AA group ends their shared catalogue and queue access. Already assigned orders stay with their individual seller, so hand off any unsent orders before removing a seeder. Listings with no eligible seeders are hidden from buyers.

**Team summary** counts the team's assigned and unclaimed orders once per listing. Select a count to see the corresponding queue entries. **My orders** and the personal **Summary** continue to show your own transactions.

[New team listing](docs/screenshots/darkly/team-new.png) · [Shared listings](docs/screenshots/darkly/team-listings.png) · [Buyer view](docs/screenshots/darkly/team-order.png) · [Team queue](docs/screenshots/darkly/team-queue.png) · [Phone queue](docs/screenshots/team-queue-mobile.png) · [Listing filters](docs/screenshots/darkly/team-listing-filter.png) · [Breakdown](docs/screenshots/darkly/team-breakdown.png) · [Review selection](docs/screenshots/darkly/team-review.png)

### Update open ship orders

Grant **Can update fits and prices on open team orders** (`aamazon.adjust_team_orders`) to trusted managers through AA. It applies across all teams where the user is an eligible seeder. Users still need a main character, basic access, seller permission and membership of the team’s linked group. Standard AA superusers also need that membership.

1. Edit the existing ship in **Team seeding → Shared listings** and save. This alone changes future orders. Keep the same listing ID. A new listing with the same name is a separate offer.
2. Check contract sync with the assigned seeders. An unsynced EVE contract may still appear as an open order in AA. AA cannot amend or cancel an EVE contract. After an update, sync ignores earlier contracts even if the price is unchanged.
3. Open **Team seeding → Update orders**. Expand each listing to compare the fits, order references, quantities and exact ISK. Select individual listings or **Select all**. Review the combined totals, then choose **Update selected orders** to apply the change immediately. There is no separate buyer approval step.

Only changed open ship orders for the selected listings are updated, including claimed ones. Prepared and sent contracts, pending direct trades, closed orders, deleted listings and totals above the contract limit are skipped. The delivery character, notes, location, stock, quantity, seeder, deadline and withdrawal time stay the same. If a reviewed order or listing changes before submission, the whole batch stops for a fresh review. Reviews expire after one hour.

Order history records the manager, time, previous fit when changed, and any price difference. The buyer and assigned seeder receive updates through their enabled AA and Discord preferences. Unclaimed orders stay in the queue.

[Desktop review](docs/screenshots/darkly/team-update.png) · [Phone review](docs/screenshots/team-update-mobile.png)

### Combined contracts

1. Open **Team seeding → My contracts**. AAmazon groups your claimed goods by buyer, receiving character and delivery location within the selected team. Services, orders awaiting direct trade confirmation and contracts already detected by ESI stay separate.
2. Check EVE for contracts you already sent that AA may still be syncing. All orders in each suggested group start checked. Uncheck any that aren’t ready. The order count, unit count, earliest due time, ISK total and **Copy selected order IDs** update with your selection. Each checkbox covers one whole order.
3. With at least two orders checked, choose **Prepare combined contract**. Copy the recipient, exact ISK amount and new `AG-` title into a private item exchange in EVE. For one order, use **Send separately** with its original `AA-` title. Unchecked orders stay in **My contracts** with their stock reserved and deadlines unchanged. Later claims cannot change a prepared contract.
4. Use **Split into separate orders** only before issuing the contract. Splitting retires the combined title. ESI matches a prepared group by its title, exact combined price, issuer, recipient and issue time. It tracks all included orders together. Buyers can also confirm the entire delivery manually.
5. If ESI sees an outstanding contract expire or fail, its orders reopen with their original deadlines. Prepare a fresh title before sending again. Preparing a group does not extend the withdrawal lock. If the buyer withdraws an eligible order, the group is dissolved and only that order’s stock is restored.

[Suggested delivery](docs/screenshots/darkly/combine.png) · [Four of five orders](docs/screenshots/darkly/select-orders.png) · [Phone selection](docs/screenshots/darkly/select-orders-mobile.png) · [Prepared contract](docs/screenshots/darkly/prepared.png) · [Phone contract](docs/screenshots/darkly/prepared-mobile.png)


### Notification preferences

Open **AAmazon → Notifications** to choose which updates go to your AA inbox and Discord DMs. Purchases and sales have separate switches. For example, turn off Discord for **I place an order** and leave it on for **Buyer places an order** to keep new sales DMs. Use the checkbox in a column heading to change a whole section. Select **Save changes** to apply your choices, including after **Restore defaults**.

- By default, AA alerts the other party when you take an action. Both parties get automatic contract updates. Discord sends enabled updates when configured and linked. The page shows your link status. If Discord is off for the site, only AA settings can be edited.
- Buyers cannot enable notifications for seeder claims or returns to the team. This applies to both channels, including Discord summaries and retries. The events remain in order history. **Sales → Order returned to my team** controls seeder alerts for other buyers’ orders.
- **Alerts** controls delivery for watched listings and registered importers. Importers still register on the import desk. Choose **Notify me** on individual sold-out listings and manage them under **Watched listings**. A watch ends at the next restock even if both channels are muted.
- Settings apply to your account on this site. Muting a Discord event skips pending retries. Re-enabling it won't replay old messages. An in-flight message may still arrive. Your choices leave the other participant's settings and order history intact.

### Discord schedule

Each user chooses one schedule per site for all their enabled Discord updates. Times use EVE time (UTC). The page shows the next scheduled delivery after saving. No activity means no DM.

| Setting | Delivery |
| --- | --- |
| Every X minutes | A summary every 1–1,440 minutes. The default is every 30 minutes, on the hour and half hour. |
| Fixed daily times | Enter one or more times such as `08:00, 13:30, 20:00`. |
| Interval within a time window | A summary at opening and then every X minutes until closing. For example, 18:00 to 02:00 crosses midnight. Updates outside the window wait for the next opening. |
| Immediately | A separate DM for each enabled event, including individual contract instructions where applicable. |

Each summary shows the latest eligible update per order or watched listing. It groups matching items and shows quantities, prices where relevant and links to AA. For example, a seeder can see new team orders and assigned sales together. The worker rechecks personal preferences, current access, the original Discord link and open invitations. A claimed team invitation or an unavailable restock is skipped. Large summaries link to AA for the remaining items.

Changing the schedule moves unsent updates to the next slot. Switching to immediate delivery sends the waiting updates together on the next queue check. New events then arrive individually. Delivery may lag the displayed time while Beat, workers or Discord handle retries.

[Summary preview](docs/discord-summary.png) · [Window settings](docs/screenshots/darkly/schedule.png) · [Phone settings](docs/screenshots/schedule-mobile.png)

[Darkly desktop](docs/screenshots/darkly/notifications.png) · [Darkly phone](docs/screenshots/darkly/notifications-mobile.png) · [Flatly desktop](docs/screenshots/notifications.png) · [Flatly phone](docs/screenshots/notifications-mobile.png)

### Import alerts

With **AAmazon → Import desk → Register as importer**, users with both `aamazon.basic_access` and `aamazon.import_goods` can turn on alerts for their AA account. A seller with just `aamazon.sell` and basic access needs the importer permission first. Registration is optional and leaves AA permissions unchanged. Select **Unregister** on the same page to stop new alerts. You can still quote requests and receive updates on your own orders.

- By default, each new request from another buyer triggers an AA notification and, when configured, a Discord DM to each eligible registered importer. Existing requests and requests returned to the desk after a quote receive no new alerts.
- **Review request** opens the quote page. If the request has been withdrawn or someone else has already quoted, the link takes you back to the desk.
- The importer DM shows the title, destination, input type and reference. The receiving character, item list, appraisal URL and notes stay in AA. The worker skips stale invitations if the request has changed, eligibility is lost or the importer unregisters.

[Registration](docs/screenshots/darkly/desk.png) · [Registered importer](docs/screenshots/darkly/desk-registered.png) · [Buyer and importer DMs](docs/discord-import.png)

## Discord Multiverse DMs

Discord is optional and off by default. Users can configure each channel in [Notifications](#notification-preferences). [Compare the buyer and seller messages](docs/discord.html) or [view a sample](docs/discord-preview.png). The preview uses fictional orders and opens local Flatly examples.

1. Use the site's existing Discord Multiverse installation (`aadiscordmultiverse`) and bot. The optional `python -m pip install '.[discord]'` installs the integration dependencies from this checkout. Configure Multiverse in AA first if the site does not already use it. AAmazon reuses its `DISCORD_BOT_TOKEN`. Set AA's `SITE_URL` to the public HTTPS address so message titles and buttons open the correct site.
2. Add the following recovery task to the site's `settings/local.py`. Beat dispatches summaries, retries and missed jobs every minute. Immediate delivery also queues an attempt when the transaction commits.

   ```python
   from celery.schedules import crontab

   CELERYBEAT_SCHEDULE["aamazon-discord-recovery"] = {
       "task": "aamazon.tasks.dispatch_pending_discord",
       "schedule": crontab(minute="*"),
   }
   ```

3. Run the normal migration and reload steps above, including the Celery workers and Beat. Upgrading from 0.1.0 adds migration `0002`. Earlier events stay in AA and do not generate retroactive DMs.
4. In **Admin → AAmazon → Marketplace settings → Discord Multiverse server**, select the managed server whose accounts should receive DMs. The field only appears when Multiverse is installed. Select **Off** to stop sending.

By default, both participants receive their own summary. The table describes the individual events and destinations for immediate DMs. In this mode totals include exact ISK, deadlines use Discord timestamps and order references are easy to copy. The links open AA pages where the usual sign-in, permissions and confirmation steps apply.

| Event | DM recipients and destination |
| --- | --- |
| Watched listing back in stock | Each subscribed buyer once, with a **View listing** link |
| Listing ordered, declined or withdrawn | Buyer and seller, with a link to the order |
| Team order placed | Buyer update and a link to the matching queue entry for eligible seeders. The invitation omits the buyer’s details. |
| Team order returned | Eligible seeders get a link to the queue. The buyer is excluded even when they are also a team member. |
| Team order updated | Buyer and assigned seeder, including changed amounts and a link to the order. The assigned seeder’s immediate DM includes the revised contract details. |
| Team order claimed | Only the assigned seeder gets copyable contract details. |
| Import requested | Buyer confirmation and a separate **Review request** invitation for each registered importer except the buyer. |
| Quote submitted or accepted | Buyer and importer. The buyer can open **Review quote**. The importer can copy contract details from an immediate quote DM. |
| Quote declined or retracted | Buyer gets the request link. The former importer gets the import desk link. |
| Import withdrawn | Buyer and any assigned importer |
| ESI detects a contract, completion or reopening | Buyer and seller, with the contract ID and expiry when relevant |
| Direct trade reported or receipt confirmed | Buyer and seller. The buyer can open **Review delivery** before confirming in AA. |

### Copying contract details

With immediate DMs, a new order, submitted or accepted quote, or reopened order gives the seller **Assign to**, **You receive** and **Contract title** as three separate code blocks when a contract is needed. Use [Discord’s Copy Code control](https://discord.com/blog/discord-patch-notes-april-3-2025) where available or select the value manually. Create the private item exchange in EVE. The order link remains available for checking the complete fit, item list or buyer’s note.

The [seller’s order page](docs/screenshots/darkly/delivery.png) includes the same three values with individual copy buttons. Prices copy as exact decimal amounts without thousands separators, abbreviations or currency text. For example, two ships at 235 M ISK each copy as `470000000`. If clipboard access is blocked, the browser shows the value for manual copying.

### Discord DM fallbacks

AA superusers can open **Admin → AAmazon → Discord DM fallbacks** to add an AA user and verified Discord user ID for the configured server. Use this for a server owner who cannot register through Multiverse. Verify both identities before adding a mapping. Delete the entry to revoke it. An entry grants no AA or Discord permissions and does not create a Multiverse registration.

A regular activated registration takes priority. Pending registrations and conflicting identities prevent fallback delivery. This applies to immediate DMs and summaries for new events only. Both forms of delivery still require access to AAmazon and the configured server, and respect personal notification settings.

### Delivery and troubleshooting

- Check **Admin → AAmazon → Discord deliveries** for the order reference, recipient, event, result and retry time. **Sent** means Discord accepted the message. **Skipped** includes muted notifications, stale alerts and failed access or account checks. **Failed** indicates a permanent error or exhausted retries. A blocked DM can fail independently of the other participant's message.
- A user needs active AA access to AAmazon and the selected Multiverse server, with one unambiguous activated Discord account there or an approved DM fallback. Workers recheck access and skip newly linked accounts for earlier events. They never fall back to another guild, a public channel or a username lookup.
- Messages include the item title, receiving character and location when applicable. Notes, fitted ship details, pasted lists and Janice URLs remain on the AA page. The queue receives only a delivery ID. AAmazon clears the pending message body after a final result.
- Workers preserve event order per participant and order. They retry connection failures, server errors and [Discord rate limits](https://docs.discord.com/developers/topics/rate-limits) up to five total attempts, respecting retry delays. A unique event and user pair, a worker lease and a stable [message nonce](https://docs.discord.com/developers/resources/message#create-message) reduce duplicate sends. Discord can still deliver a duplicate if an acknowledgement is lost and the retry falls outside its deduplication window.

## Trading

1. **List an offer.** Set a unit price in ISK, millions or billions. A live preview shows the exact amount. Enter a delivery estimate in hours or days and specify where to meet. The description accepts pasted fittings. Pause or delete a listing to stop new orders.
2. **Place an order.** Select an AA-owned receiving character and a quantity. AAmazon locks in the listing details, price and deadlines at checkout. An order belongs to the two AA users even if they later change their mains. The order history records each transition. AA alerts the other party by default.
3. **Deliver.** Use the contract instructions below, or complete a service or direct trade in game. For a direct trade the seller can request confirmation. The buyer selects **Confirm receipt** after receiving everything. A seller request alone cannot complete the order or extend the deadline.
4. **Withdraw if overdue.** Under **Admin → AAmazon → Marketplace settings**, set the extra hours after estimated delivery. The default is 48. A six-hour listing placed on Monday at 10:00 UTC becomes eligible on Wednesday at 16:00 UTC. Setting the extra hours to zero makes it eligible at the estimate. The setting affects future purchases and newly accepted quotes. An outstanding, unexpired contract keeps withdrawal locked. The seller can decline an unfulfilled order.

Prices are precise to 0.01 ISK, with a maximum order total of 9,999,999,999,999.99 ISK. Compact prices are rounded for browsing. Checkout and contract instructions show the full amount. A quantity can be 1–10,000 and a delivery estimate can be 1 hour to 365 days.

### Deleting a listing

Choose **AAmazon → My listings → Delete**, or open **Edit → Delete listing**. Check the listing number, location, unit price and any open orders. Select **Delete listing** to confirm or **Cancel** to go back. If the details or open order count change before confirmation, review the updated listing first.

- Deleting permanently removes the offer from both the marketplace and My listings. Use **Pause** for temporary changes so you can publish again and keep stock watches.
- Deletion cancels stock watches and pending restock DMs for that listing. Existing orders, contracts, deadlines and order notifications continue normally. A later withdrawal or decline cannot put a deleted listing back on sale.
- AAmazon keeps the listing record when an order or Discord delivery refers to it. The seller's summary marks these sales **Deleted** and keeps separate totals for listings with the same title. Listings without either kind of history are removed from the database.

[My listings](docs/screenshots/darkly/listings.png) · [Delete confirmation](docs/screenshots/darkly/delete-listing.png) · [Phone confirmation](docs/screenshots/delete-listing-mobile.png)

### Stock and alerts

Sellers set **Available stock** when creating or editing a listing. Enter the number of additional units buyers can order now. Use zero for sold out, or leave it blank for unlimited stock. If a sale or cancellation changes stock while a seller edits a listing, AAmazon asks them to review the new count.

Buyers can type a quantity or use **−** and **+**. The exact total updates as they change the quantity. At checkout the server locks the listing and checks the remaining stock. It reserves all requested units together when placing the order. Repeating the same checkout only creates one order. A withdrawal or seller decline restores the reserved units. Contract issuance, reopening and completion leave the stock count unchanged. Orders placed with unlimited stock have no reserved units to return.

Sold-out listings stay visible. Select **Notify me** to receive an alert on your chosen channels. Use **Cancel alert** to opt out. Alerts go out once when the seller restocks, changes to unlimited stock or a cancellation frees units. A paused listing waits until it is published again. An alert does not reserve anything.

[Buy five ships](docs/screenshots/darkly/checkout.png) · [Stock alert](docs/screenshots/darkly/sold-out.png) · [Discord stock alert](docs/discord-stock.png)

### Sales summary

**AAmazon → Summary** shows only sales assigned to the signed-in seller. Select a count to open the corresponding orders. One order for five ships counts as five units and one order. The pipeline combines outstanding quotes, orders in progress and sent contracts. Completed, withdrawn and declined orders are counted separately.

Listings keep separate rows even if they share a title. The summary uses the current listing name and includes earlier sales when a listing is renamed or paused. Assigned imports are grouped by request title, each counting as one unit. Unquoted requests have no seller and remain on the import desk.

[Desktop summary](docs/screenshots/darkly/summary.png) · [Phone summary](docs/screenshots/darkly/summary-mobile.png)

### Imports

A buyer selects **Request import**, pastes a single `https://janice.e-351.com/a/…` appraisal link or a plain item list, and chooses a recipient and destination. The importer opens the shared link or reads the pasted list. AAmazon stores the link without fetching the appraisal, exposing API keys or calculating a markup.

Importers see unquoted requests under **Import desk**. One importer at a time quotes the full delivered price and estimate. After **Send quote**, the importer can [copy the contract details](docs/screenshots/darkly/quote-contract.png) and issue a private item exchange from a character or corporation linked in **Contract sync**.

- While the [contract is outstanding](docs/screenshots/darkly/quote-sent.png), the quote stays pending. It adds nothing to **Total to pay** and starts no deadline. If the contract expires, is rejected or is cancelled, the quote stays open for a replacement.
- When the intended character accepts a matching contract in EVE, the next successful sync accepts the quote and completes the import in one step. Both parties receive a single completion update according to their notification settings. Check the contents, price and location in EVE first.
- The buyer can still choose **Accept quote** in AA. This starts the normal delivery and withdrawal clocks. An existing contract stays linked and still needs acceptance in EVE.
- Until acceptance, the buyer may decline or withdraw, and the importer may retract. **AAmazon cannot cancel an EVE contract.** Cancel or reject it in EVE too. Ending a quote stops tracking its contract. If a buyer has already accepted in EVE, wait for sync before taking any action in AA.

### EVE contracts

- Under **Contract sync**, add any personal issuing characters or a corporation via a character with the necessary EVE access. Choose **Check now** to test a source. The task runs on an AA worker. Refresh the page to see the last check or an access error.
- Create a private **item exchange** in EVE, assigned to the exact receiving character. Use the order reference or prepared group reference as the entire contract title. Charge the corresponding exact total with no reward. Issue it from a connected character or on behalf of a connected corporation after the order is committed or the current import quote is submitted.
- AAmazon matches issuer, personal assignment, reference, price and issue time. An outstanding match shows **Contract sent**. A finished match accepted by the recipient completes the order. Rejected, cancelled, failed or expired contracts reopen the order when observed, preserving its original deadlines.
- **Check the actual contents and pickup location in EVE.** The app tracks the contract header and status. It cannot certify the fitting, items or service. ESI caches and the polling interval can delay updates. If a contract falls outside ESI history or checking fails, the buyer can still confirm receipt manually.

The periodic task dispatches a check per connected source for sellers with active orders. The worker rechecks the token owner, character ownership, scope and corporation association. AA manages credentials and ESI caching. AAmazon retains matched contract IDs and expiry times, along with order history. Disconnecting a source leaves the AA token in place. Use AA's token management to revoke it.

## Local verification

In a development virtual environment with the AA build prerequisites installed, run the following from the repository root.

```sh
python -m pip install -e '.[test]'
python -m pytest -q
python -m pytest -q --ds=tests.settings_race tests/concurrency.py
python -m django check --settings=tests.settings
python -m django makemigrations aamazon --check --dry-run --settings=tests.settings
ruff check aamazon tests
ruff format --check aamazon tests
python -m build --wheel
```

The race tests exercise competing buyers, duplicate submissions, simultaneous claims and checkout during listing deletion with separate file-backed SQLite connections and immediate transactions. The test settings use SQLite, memory caching, the AA URL hooks and the native AA templates. The test settings are for local use only. The optional schema check exercises both paginated operations through django-esi with simulated HTTP replies and the [public ESI specification](https://esi.evetech.net/meta/openapi.json). It does not need a real token.

```sh
mkdir -p .review
curl --fail -H 'X-Compatibility-Date: 2026-11-19' https://esi.evetech.net/meta/openapi.json -o .review/esi-openapi.json
python -m pytest -q tests/openapi.py
```

For the optional Discord checks, use `python -m pip install -e '.[test,discord]'` with your Multiverse distribution available. The integration tests use real Multiverse models, a test-only token and simulated HTTP responses. The preview generator writes `docs/discord-samples.js` from the same message builder the workers use.

```sh
python -m pytest -q --ds=tests.settings_discord tests/multiverse_integration.py tests/digest_integration.py
python -m pytest -q tests/discord_preview.py
```

### Optional webhook preview

From the checkout, run `python -m tests.webhook_preview` for a dry run. Add `--send` to post 33 fictional messages to an authorized Discord test channel. The script asks for the webhook in a hidden terminal prompt. It suppresses mentions and push notifications, uses demo links under `auth.example.test` and verifies each returned message ID, embed and button via [Discord's webhook API](https://docs.discord.com/developers/resources/webhook#execute-webhook). If interrupted, check the last numbered message in the channel before using `--start N` to resume. This exercises the channel rendering separately from Multiverse account selection and DM permissions.

### Browser previews

To regenerate the screenshots, run `python -m playwright install chromium` and `python -m pytest -q tests/review.py`. Set `CHROMIUM_PATH` to an existing Chromium executable if preferred. The browser test starts a temporary local site, uses fictional pilots, exercises the workflows at 390, 1024 and 1440 pixels, and writes desktop and phone images under `docs/screenshots/`. AA's theme loads its usual CDN assets. Open `docs/darkly.html` or `docs/review.html` locally. Add `--ds=tests.settings_discord` to preview the Discord-enabled import desk and notification preferences with mocked delivery. Add `-k darkly` or `-k flatly` to the browser test command to regenerate just one theme.
