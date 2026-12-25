# printkk_connector

Sends confirmed sales orders that contain PrintKK products to PrintKK (print on demand, https://api-docs.printkk.com)
and copies payment state, production status and tracking back. Modelled on `printify_connector` and built to run next to
it in one database.

**Not yet run against PrintKK.** It was written without a PrintKK account or API key, and PrintKK has no sandbox. Everything here
was written from the published documentation (spec `https://api-docs.printkk.com/business`, API 1.0.3, read on
2026-12-24) and is verified by mocked tests only. See "What is verified" and "Open questions" before going live.

## How it works

- A product variant is a PrintKK product when **PrintKK design specification** is set on it (product form, General
  Information, Sales Administrator only). That is the `designSpecificationCode` of one size and colour of a design
  made in the PrintKK account: the order endpoint takes nothing else, no product code and no variant ID.
  **PrintKK design** (`designCode`) is kept beside it for reference. `scripts/printkk-product.py` fills both.
- Confirming a sales order creates the order at PrintKK (`POST /api/v1/order`) with the delivery address of the
  order. Lines without a design specification are ignored. The PrintKK order ID, its cost and its expiry land on
  the order's PrintKK tab and in the chatter.
- A new PrintKK order is **unpaid** (`pendingPayment`) and nothing is produced until it is paid from the prepaid
  PrintKK wallet. With `printkk_connector.pay_from_wallet` = `0` (default) a person pays: the **Pay PrintKK from wallet**
  button on the order, or the PrintKK dashboard. With `1` the order is paid right after it is created
  (`POST /api/v1/pay/wallet`, then `GET /api/v1/pay/{orderId}` to confirm). A paid order can no longer be changed
  or cancelled through the API.
- Confirmation never fails because of PrintKK. A problem is written to **PrintKK problem** and the chatter (once,
  not on every run).
- The scheduled action (every 30 minutes) repeats only the step that failed, named in **PrintKK failed step**:
  `create` creates the order, `pay` pays an order that exists (it is never created a second time), `refresh` reads
  the status again. A problem without a failed step waits for a person: incomplete address, a bad
  `shipping_priority`, an unpaid order that PrintKK cancelled. Fix it and press **Send to PrintKK**.
- The scheduled action also polls every order that is not `completed`, `canceled` or `closed`: one
  `GET /api/v1/order/shipments` for up to 50 orders, one `GET /api/v1/order/{orderId}` each. Status, carrier and
  tracking numbers (all packages, comma-separated) are copied to the order; the numbers are added to the delivery
  order and announced in the chatter. Odoo does not validate the delivery: that stays a human step. PrintKK gives
  no tracking link, only carrier and number.
- Polling only. PrintKK has no webhooks, so Odoo needs no public path.
- Giving a product a design specification later never sends older orders: only orders whose own attempt failed are
  retried.

## With printify_connector

The addon does not depend on `printify_connector` and shares no field with it. An order may hold Printify lines, PrintKK
lines and plain lines: each addon sends only its own lines, records its own problem, and its scheduled action
retries only its own supplier. A failure at one supplier does not stop the other or the confirmation. Both write
tracking to the same delivery order: this addon adds its numbers to whatever is there (`PFY999, KK123`).
`printify_connector` only fills an empty tracking field, so when PrintKK ships first the Printify number is on the order
and in the chatter but not on the delivery.

## Settings (system parameters)

| Key | Value |
|---|---|
| `printkk_connector.api_key` | PrintKK API key (dashboard, Setting, Api Management) |
| `printkk_connector.api_secret` | The secret that signs every request |
| `printkk_connector.base_url` | Default `https://api.printkk.com` |
| `printkk_connector.pay_from_wallet` | `0` (default): orders wait unpaid for a person. `1`: pay each order from the wallet right after creating it |
| `printkk_connector.shipping_priority` | Default `standard,economy,express`. PrintKK wants all three, most wanted first, and picks the first it can use |
| `printkk_connector.send_email` | `0` (default): the customer's e-mail address is not given to PrintKK. `1`: it is. The phone number is always sent when there is one |
| `printkk_connector.recv_window` | Milliseconds a signed request stays valid, default `5000`, at most `60000`. Raise it if PrintKK answers 401 because of clock drift |
| `printkk_connector.rate_limit` | Calls per endpoint and minute this client allows itself, default `50` (PrintKK allows 60) |

## Setup

1. Open a PrintKK account, top up the wallet, create an API key with the Product, Image, Design and Order modules
   (dashboard, Setting, Api Management). If the key is IP-restricted, allow the address Odoo calls from.
2. Install `printkk_connector` (repository README, Install).
3. `scripts/odoo-config.py printkk` copies key and secret into the system parameters. Run it again after replacing
   the key.
4. `scripts/printkk-product.py --search <word>`, `--describe <product code>`, then create a design and its Odoo
   twin (see the script's `--help`).
5. Place one real order with `pay_from_wallet` = `0`, read the cost in the chatter, pay it with the button. Turn
   `pay_from_wallet` on only after that worked.

**Keys expire.** A key can be renewed by 90 days (`PUT /api/v1/auth/renewal`) only while 7 days or less remain; an
expired key (HTTP 410) must be replaced by a new one. Nothing here renews it: put the expiry date in the calendar.

## Signing

Every request carries the header `Api-Key` and an HMAC-SHA256 signature (lowercase hex) of

    <METHOD>\n<PATH>\n<name=value pairs sorted by name, joined with &>

keyed with the API secret. The pairs are the request's own parameters plus `timestamp` (milliseconds) and
`recvWindow`, without `signature`, files, nulls and empty strings. Lists and objects are written the way Java
prints them, `[economy, standard, express]` and `{city=Los Angeles, zipCode=90001}`, in the order they are sent,
not as JSON. A GET carries `timestamp`, `recvWindow` and `signature` in the query string, everything else in the
JSON body. Empty members of nested objects are left out of the body altogether, so nothing ambiguous is signed.

## Duplicates

PrintKK's order endpoint has no external ID and no idempotency key. The only field of ours it gives back is the
free-text `remark`, so the remark is the order number plus the first 8 characters of the database UUID (a test or
restored copy of the database cannot be taken for this one). Before every create the addon searches
`GET /api/v1/order/page` (from two days before the order date, up to 250 orders) for a live order with that remark
and links it instead of creating a second one. If the search cannot run, or there are more than 250 orders to look
through, no order is created. Before every payment the status is read first: an order that is no longer
`pendingPayment` is not paid again.

## Money

PrintKK takes the money from the prepaid wallet when an order is paid. Odoo records nothing about that cost: no
vendor bill is created. **PrintKK total (USD)** on the order is what PrintKK reports (`orderPriceTotal`: products,
shipping, tax), for information.

## Rate limit

PrintKK allows 60 calls a minute per endpoint and answers 429 above that. The client counts its own calls per
endpoint (per Odoo worker process, not across workers). The scheduled action waits for a free slot, waits out one
429 (`Retry-After`, else 20 seconds) and stops polling for that run if it is limited again; a person's click fails
at once with a clear message instead of hanging.

## What is verified

By the tests (HTTP layer mocked, no test talks to PrintKK):

- the string to sign against the two worked examples of the documentation, and the normalisation rules;
- the HMAC against two vectors computed outside this code with `openssl dgst -sha256 -hmac`, and against a
  verbatim copy of the documentation's Python reference. The documentation prints signatures for its examples but
  not the secret behind them, so its own hex values cannot be reproduced;
- request shape (header, query or body placement), error mapping, 429 handling, the client's own limit;
- order payload against the spec, the duplicate guard, payment and its failure modes, retry of only the failed
  step, polling and tracking, and orders shared with `printify_connector` (those three tests skip when `printify_connector`
  is not installed).

`scripts/printkk-product.py` was run against a local stand-in server that checks every signature with the
documentation's algorithm (search, describe, upload, design, task polling), and its Odoo half against a fake.

Nothing was sent to api.printkk.com: the spec marks every endpoint, `general/ping` included, as needing a key.
So **unverified until there is a key**: that PrintKK accepts these signatures at all (above all for nested order
bodies and the multipart upload), every response shape, and everything under "Open questions".

## Open questions the documentation does not answer

- **Shipping price.** There is no quote endpoint. The cost is known only after the order exists (`shippingCost` on
  the order). So a live-rate delivery method cannot be built on this API; charge the customer a fixed or
  table rate. Which of the three shipping types PrintKK picked is reported per package (`shippingType`) but not
  stored here.
- **US duties and tax (`taxationPrice`).** The field is on the order; when it is non-zero, who it covers (US sales
  tax, import duty, both) and whether the parcel arrives duty-paid is not said. It is shown in the chatter line
  after create. Check the first real orders.
- **A failed wallet payment.** Not documented: an HTTP 400, HTTP 200 with `success: false`, or success followed by
  `GET /api/v1/pay/{orderId}` saying `success: false`. All three are treated as "not paid, retry". Whether a short
  wallet leaves the order `pendingPayment` (assumed) is unverified.
- **Expiry of unpaid orders.** `orderExpireTime` exists; how long that is, is not said. An expired order shows as
  `canceled`/`closed` and is sent again only by a person (**Send to PrintKK**).
- **`region`.** Required for every country, format not said. Sent: the state code (`IL`), else the state name,
  else the city for countries where Odoo has no states. PrintKK may want full names.
- **`remark`.** Assumed to come back unchanged in the order list, and to be internal. If PrintKK prints it on the
  packing slip the customer sees the Odoo order number.
- **Time zone.** The documentation says all times are "UTC-8" and nothing confirms that it means what it says.
  Times are only displayed, and searched with a two-day margin, so a different offset does no harm.
- **`orderIds` of the shipments call.** The spec says repeated parameters, the changelog and PrintKK's own client
  say one comma-separated value. The latter is used.
- **Order ID type.** A number in the create answer, a string in the pay request; handled as a string.
- **Refunds and intercepts** (`refundStatus`, `interceptStatus`) are not read. `shipped` is polled until
  `completed`; whether every order reaches `completed` is not said.
- **Catalogue.** No pixel size of a print area, no separate size and colour fields (both are in the specification
  name), and the price is called "original price": whether that is what the wallet is charged is not said. The
  script assumes a design specification has the same name as its catalogue specification to find the cost.

## Tests

`tests/test_api.py` (signing, request shape, errors, rate limit) and `tests/test_printkk.py` (orders, payment,
retries, polling) mock the HTTP layer. Installing `printify_connector` in the same database makes the three
shared-order tests run instead of skip. See the repository README for the commands.
