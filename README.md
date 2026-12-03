# whatsapp-assistant

A WhatsApp (and website chat) AI assistant that answers a shop's customers in English, Swahili or Sheng, using only that shop's own product list, prices and delivery fees.

Built by JBN Media. The first client is GoHerbal (Nairobi). Each business is one YAML file, so the same code serves any shop.

## How it works

1. A customer messages the WhatsApp number. Meta sends the message to `POST /webhook`.
2. We check Meta's signature, skip delivery statuses, our own echoes and retried webhooks, reply `200` straight away, and mark the message as read.
3. We find the 5 products that best match the message (BM25 keyword search over name, benefits and how-to-use).
4. Claude gets the rules in `prompts/system.md`, the shop facts, those products and the last 10 messages with this customer, and writes a short reply (under 80 words).
5. We send the reply through the WhatsApp Cloud API.

If the model is unsure, it says "let me check with the team". If the API fails, the customer gets the fallback message from the YAML. Images and voice notes get a polite "please type your question".

## Day 2: orders, M-Pesa (Paystack) and human handoff

**Ordering.** For each message, a small structured-output call to Claude says what the customer wants: `order`, `question`, `human`, `complaint` or `other`. For orders it also returns which catalogue products and how many. It never returns a price. Server code checks each product exists, is in stock and has a quantity from 1 to 20, then computes the total from the YAML prices plus the delivery fee. The flow is:

1. "Nataka moringa mbili": the assistant lists the delivery options.
2. The customer picks one. **Rider delivery** asks for a **location pin** (a "Send location" button). The fee is worked out from the estimated road distance to the pick-up point (Pioneer House, Kimathi Street): straight-line distance × `road_factor` (1.3), then the `rider_fees` bands in the YAML (GoHerbal: up to 3 km KES 150, 6 km 200, 10 km 250, 15 km 300, 20 km 400, 25 km 500). Beyond the last band, rider delivery isn't offered and the menu comes back without it. A typed address isn't enough, because there's no paid maps API, so the assistant asks for the pin. After the pin, it asks for an optional house/building/landmark (Skip button).
3. The customer's **full name** (2–5 words; "naitwa…" / "my name is…" is stripped). It's remembered for the next order and offered as a one-tap button. Then the summary: name, items, delivery (with place, km and landmark) and total, plus "Reply YES to pay with M-Pesa".
4. `YES`: the assistant asks which M-Pesa number to charge. The default is their WhatsApp number. Numbers are normalised to `2547XXXXXXXX` / `2541XXXXXXXX`, and anything else is rejected.
5. The assistant charges through Paystack (`POST /charge`, KES, `mobile_money.provider = mpesa`, our own unique reference saved on the order first). The order becomes `awaiting_payment` and the customer is told to check their phone.
6. Paid: the customer gets the card with a **View order** button, plus a **PDF receipt** in the chat (also downloadable from the receipt page). `OWNER_WHATSAPP` gets an alert with the name, items, a Google Maps link to the pin and the landmark.

Each step has **tap buttons**: a "Choose delivery" list, then [💳 Pay with M-Pesa] [❌ Cancel], [✅ Use this number], [✅ I've paid], and [🔁 Retry]. Summaries and receipts use WhatsApp formatting (*bold*, emojis). Typing still works (`1`, `YES`, `PAID`, `RETRY`, `CANCEL`). Each button carries its order number and only works at its own step, so a double tap can't skip the M-Pesa number question and an old button can't act on a newer order. If WhatsApp refuses a button message, the plain-text version with typed instructions is sent instead.

**Order cards.** The order summary and the "payment received" message come with a **receipt card** on top: a picture drawn for each order with the shop name, a status badge (Awaiting payment / Paid), the items, delivery and total, in the customer's language (`app/cards.py`, Inter font in `assets/fonts`). It is uploaded to WhatsApp and sent as the message's image header. The paid message also has a **View order** button that opens a small receipt page, `/o/<random token>` (`app/receipt_page.py`). The link is unguessable, isn't indexed, and masks the M-Pesa number. The page link uses `PUBLIC_BASE_URL`, or Render's own `RENDER_EXTERNAL_URL` automatically. Without either, the paid card goes as a picture with a caption. If drawing or uploading the card fails, the plain text receipt is sent instead. Optional `brand_color` in the business YAML (e.g. `"#1f7a4d"`) colours the cards and the page. On Render's free plan the database resets on restart, so older receipt links stop working after that.

`CANCEL` works at any step. A failed or timed-out charge offers `RETRY` (a new reference each time). The step each phone is on is stored in SQLite, so a restart doesn't lose a half-finished order.

**Getting paid.** `POST /paystack/webhook` checks `x-paystack-signature` (HMAC-SHA512 of the raw body, constant-time compare) and returns `401` on a mismatch. On `charge.success` the order is marked paid only if it is `awaiting_payment`, the amount equals `total_kes * 100`, and the currency is `KES`. A paid order is never processed twice, so repeated webhooks are harmless. Any other case (wrong amount or currency, money for a cancelled or failed order, an unknown reference) is never marked paid: the chat goes to a human and the owner is alerted. If no webhook arrives within `PAYMENT_VERIFY_AFTER_MINUTES` (default 3; Paystack gives M-Pesa 180 s), or the customer says "PAID" / "nimelipa", the assistant calls `GET /transaction/verify/{reference}` and applies the same rules. A charge that is still pending after the wait becomes retryable.

**Human handoff.** The assistant hands the chat to a person when:
- the customer says agent / human / mtu
- a complaint or refund comes up (keyword or the model's classification)
- the assistant can't answer from the shop facts (its reply would be "let me check with the team"), or the model is down
- there is a payment mismatch

On handoff:
- **Customer:** gets one short message saying a person will message them shortly. They can **keep chatting with the assistant** about products and orders, and an order in progress stays where it was.
- **Owner:** `OWNER_WHATSAPP` gets the phone number, the reason, the last 5 messages, a wa.me link to chat with the customer, and a **✅ Resolved** button. The customer never sees any of this. The person replies from their own WhatsApp (the test number is a Cloud API number).
- **While the case is open:** anything else that needs a person (another unanswerable question, "agent" again, a complaint) doesn't open a new case. The customer is reminded the team already has it, and the owner gets the new message as a follow-up.
- **Closing the case:** tap **✅ Resolved** on the alert, or send the assistant "resolved 2547XXXXXXXX" from the owner's phone. Other messages from the owner's phone are treated as a normal chat, which is handy for testing. The old endpoint still works as a backup:

```bash
curl -X POST https://<host>/admin/resume/2547XXXXXXXX -H "Authorization: Bearer $ADMIN_TOKEN"
```

**Language:** each customer gets fixed messages (order steps, buttons, receipts, handoff) in one language only: casual Kenyan Swahili/Sheng if they write that way, English otherwise. It's remembered per phone and follows them if they switch. The wording lives in `app/texts.py`; the business-specific ones (`fallback`, `non_text`, `handoff` and their `_sw` versions) are in the YAML.

### New settings (`.env`)

| Variable | What it's for |
|---|---|
| `PAYSTACK_SECRET_KEY` | JBN Media **test** key (`sk_test_...`). Used to charge and to check webhook signatures. Live keys are refused. Never commit or log it. |
| `OWNER_WHATSAPP` | Number that gets paid-order and handoff alerts, e.g. `2547XXXXXXXX`. |
| `ADMIN_TOKEN` | Protects `POST /admin/resume/{phone}` (`openssl rand -hex 24`). |
| `PAYMENT_VERIFY_AFTER_MINUTES` | Optional, default `3`. |
| `MAX_QTY_PER_ITEM` | Optional, default `20`. Safety cap so a typo can't create a huge charge. |

Two limits of the Meta **test number**: it can only message the 5 verified recipients, so add the owner's number there too. And WhatsApp only allows free-form messages to someone who messaged the number in the last 24 hours, so send the test number a "hi" from the owner's phone before a demo or the alerts won't arrive. Alerts outside that window would need an approved message template.

### Point the Paystack test webhook at your tunnel

1. Start the app and a tunnel (see below) and copy the `https://...` address.
2. Paystack dashboard, **test mode**, **Settings > API Keys & Webhooks** > **Test Webhook URL**: `https://<tunnel>/paystack/webhook`. Save.
3. Meta's webhook must reach the same server. If Meta points at Render, change the callback in **WhatsApp > Configuration** to `https://<tunnel>/webhook` for the demo (same verify token), and switch it back afterwards.
4. Quick-tunnel addresses change on every restart, so update both URLs when that happens.

If Paystack's test webhook doesn't arrive, nothing breaks: after 3 minutes (or when the customer replies `PAID`) the assistant verifies the transaction itself. For M-Pesa, Paystack's test-mode number is `+254 710 000 000`.

### 30-second demo

Before:
- **On Render** (the current setup): Render dashboard > **Manual Deploy > Restart service**. The free plan throws away `assistant.db` on every restart, so the assistant starts with no chats, orders or handoffs. `python scripts/demo_seed.py --check` checks your local `.env` only.
- **On your laptop:** stop uvicorn, run `python scripts/demo_seed.py` (wipes the local chats, orders and handoffs and checks `.env`), then start uvicorn and the tunnel.

From a verified phone:

1. **Question:** "Mko na kitu ya kulala?" → the assistant suggests sleep products with prices.
2. **Order:** "Nataka Lavender Sleep Sachet mbili" → delivery menu → `1` → summary (2 x KES 300 + KES 50 = **KES 650**) → `YES`.
3. **M-Pesa prompt:** `YES` to charge your WhatsApp number (or send `0710 000 000`, the Paystack test number) → "Check your phone 📱".
4. **Paid:** when `charge.success` arrives (or you reply `PAID`), you get "✅ Payment received" and the owner's phone gets "💰 New paid order".
5. **Handoff:** "Nataka kuongea na agent" → "mtu atakutumia message soon", and the owner gets the alert with the last 5 messages and a ✅ Resolved button. The assistant keeps answering other questions; tap Resolved to close the case.

## Website widget

The same assistant as a chat bubble on any website, plus a private demo page per prospect shop. It uses the same core as WhatsApp: the routing between a person, an order and a question (`app/core.py`), the same answer pipeline (`Assistant.answer`), the same rules in `prompts/system.md` (answers only from that shop's catalogue, no health claims, never claims to be a human; the AI disclosure lives in jbnmedia.org's privacy policy and terms) and the same 10-message history.

### Embed it

One script tag, just before `</body>`:

```html
<script src="https://assistant.jbnmedia.org/static/widget.js" data-shop="SHOP_ID" defer></script>
```

The host is the service's `PUBLIC_BASE_URL`. Optional attributes: `data-open="true"` opens the chat on load, and `data-bottom="96"` lifts the bubble that many pixels from the bottom (e.g. above the site's own WhatsApp button). `data-name="Shop name"` and `data-color="#7a1d3f"` make the bubble appear straight away, before the server answers. On Render's free plan the server may be asleep, so a visitor can type at once: they see "Waking up the assistant…", and the message is sent as soon as the server is up (usually within a minute). The page can also call `window.JBNChat.open()`, `.close()` and `.ask("question")`.

`static/widget.js` is one vanilla JS file (about 11 KB, no build step). It runs inside a Shadow DOM, so the site's CSS and the widget's CSS don't touch each other. It shows every message as plain text (`textContent`) and goes full screen on phones (under 480px). A random session id and the last 40 messages are kept in the visitor's `localStorage`. The bubble's name and colour come from `GET /web/config/<shop>`.

The site's own origin must be allowed by CORS (see `CORS_ORIGINS` below, or the shop's `domains`).

### What it does

| Customer says | Reply |
|---|---|
| A question | Answer from that shop's catalogue. If the assistant isn't sure, the reply also has a wa.me link to the shop. |
| "agent", "human", a complaint, a refund | `handoff: true` and a wa.me link to the shop's WhatsApp number |
| An order, **demo shop** | Order summary from catalogue prices + "In the live version this sends an M-Pesa prompt". Never calls Paystack. |
| An order, **live shop** | Order summary + a **Continue on WhatsApp** button (wa.me link with the order prefilled). The web never takes payment. |

`POST /web/chat` takes `{shop_id, session_id, message}` and returns `{reply, handoff, whatsapp_url, whatsapp_label}`. The message must be 1 to 1,000 characters (else 422), and an unknown or switched-off shop gets 404. Each session and each IP address gets 20 messages per 10 minutes. Over that, it returns 429 with a friendly "please wait" reply. The IP comes from Cloudflare's `CF-Connecting-IP` on Render. The limiter lives in memory, so a restart resets it. Web chats are stored in the same table as WhatsApp chats, under `web:<shop>:<session>`.

### Settings (`.env` / Render Environment)

| Key | GoHerbal service | Demo service (assistant.jbnmedia.org) |
|---|---|---|
| `SHOPS_DIR` | `data/shops/goherbal` | `data/shops/demo` |
| `DEMO_MODE` | `false` (demo shop files are refused) | `true` (serves `/demo/<shop>`) |
| `CORS_ORIGINS` | GoHerbal's site, once web chat is on | `https://jbnmedia.org,https://www.jbnmedia.org` |
| `PUBLIC_BASE_URL` | (Render's URL is used) | `https://assistant.jbnmedia.org` |
| `PAYSTACK_SECRET_KEY` | JBN Media `sk_test_` | JBN Media `sk_test_` (the web never uses it) |
| `WEB_RATE_LIMIT` / `WEB_RATE_WINDOW_SECONDS` | 20 / 600 | 20 / 600 |

Add `http://localhost:5173,http://localhost:8000` to `CORS_ORIGINS` for local development. Each live web shop's `domains` are allowed automatically. Same code on both services; only the environment differs.

### Shop files

One YAML per shop in `SHOPS_DIR`. The file name is the shop id (lowercase letters, digits and dashes), e.g. `data/shops/demo/goherbal.yaml` is `goherbal`. A shop file is a normal business YAML (see "Use it for another business"), plus these web keys:

```yaml
extends: ../../goherbal.yaml   # optional: reuse a business file and override only the keys below
demo: true                     # demo page at /demo/<id>; orders never take payment (needs DEMO_MODE=true)
web: true                      # false = website chat off for this shop (404)
whatsapp_number: "+254 7XX XXX XXX"  # handoff / Continue-on-WhatsApp target (default: handoff_phone)
domains: [https://shop.example]      # the shop's own site, allowed by CORS (live shops only)
brand_color: "#1f7a4d"               # bubble colour (default green)
suggested_questions: [...]           # optional: the demo page's 3 buttons (default: built from the catalogue)
greeting: "..."                      # optional: the widget's first message
benefits_label: What it is           # optional: for services instead of herbs (default "Traditionally used for")
show_stock: false                    # optional: for services, never say "in stock"
logo: /static/<folder>/logo.png      # optional: logo in the chat header and on the demo page (file in static/<folder>/)
logo_alt: "..."                      # optional: the logo's alt text (default: the shop name)
tagline: "..."                       # optional: small line under the logo in the chat header
accent_color: "#E8B400"              # optional: second brand colour (tagline, header rule)
```

Shop images live in `static/<folder>/` and are served at `/static/<folder>/<file>` (png, jpg and webp only). Keep them small: a logo under 60 KB, a photo under 250 KB. An insurance shop can also have `insurance.contact` (name, title, phone, email, `card_image`): asking for the agent's number, email or card (English or Swahili) answers with the card and exactly those details, never the model's.

Products can have `price_text` when a price isn't one number (e.g. "KES 30,000 setup + KES 6,000 every month"). The summary then shows that text and no total. A file that fails to load is logged and skipped, so one typo doesn't take down the other shops.

### Add a demo shop for a prospect

1. Create `data/shops/demo/<shop-id>.yaml` from the prospect's real catalogue, with `demo: true` and `handoff_phone` set to Jessy's number, so testers don't message the shop. Use `null` for anything you don't know.
2. Check it locally: `SHOPS_DIR=data/shops/demo DEMO_MODE=true uvicorn app.main:app --port 8000`, then open `http://localhost:8000/demo/<shop-id>`.
3. Commit, push, and restart the demo service if it doesn't redeploy.
4. Send the prospect `https://assistant.jbnmedia.org/demo/<shop-id>`.

### Insurance agent demo (lead capture instead of orders)

A shop file with an `insurance:` block gets `app/insurance.py` instead of the order flow: e.g. `data/shops/demo/elizabeth-insurance.yaml` (GAISY Insurance Agency, agent Elizabeth), page `/demo/elizabeth-insurance`. Every figure is worked out in code from that block (private comprehensive = value × 3% to 6%, each end lifted to the KES 37,500 minimum; third party KES 7,574; commercial from KES 50,000). The model only answers questions outside the scripted paths (prompt: `prompts/insurance.md`), and a reply with any other figure is replaced by "Let me have Elizabeth confirm that for you". Serious enquiries end with name, phone and best time to call, saved to the `lead` table. No WhatsApp number, no payments.

Leads: `GET /admin/leads/<shop>` (HTML table; `?format=json` too). Send `ADMIN_TOKEN` as a Bearer token, or open it in a browser and type the token as the password (any user name).

Demo pages are `noindex` and listed nowhere. `/demo` with no shop is a 404, so the only way in is the link you send.

### Turn on GoHerbal's website chat (when her site launches)

In `data/shops/goherbal/goherbal.yaml`, set `web: true` and check `domains` is her live site. Push, then add the script tag with `data-shop="goherbal"` to her site, using the GoHerbal service's URL as the host.

## Setup (WSL Ubuntu, Python 3.12)

```bash
cd ~/WORK/whatsapp-ass
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # then fill in the values
```

Test it in the terminal before connecting WhatsApp (only `ANTHROPIC_API_KEY` is needed):

```bash
python -m app.chat           # type questions; Ctrl+D to quit
python -m app.chat --reset   # start a fresh conversation
```

Run the tests (Meta and Anthropic are mocked, so no keys are needed and nothing is sent):

```bash
pytest
RUN_LIVE=1 pytest -m live    # optional: one real call to Anthropic
pip install -r requirements-dev.txt && playwright install chromium   # optional: widget render test (skipped without it) and scripts/record_widget_demo.py
```

Run the webhook server:

```bash
uvicorn app.main:app --port 8000
```

## Expose the webhook locally

Meta needs a public HTTPS URL. Use either tool.

**cloudflared** (no account needed for a quick tunnel):

```bash
# install once
curl -L -o cloudflared.deb https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb
sudo dpkg -i cloudflared.deb
cloudflared tunnel --url http://localhost:8000
```

**ngrok** (free account, then `ngrok config add-authtoken <token>`):

```bash
ngrok http 8000
```

Copy the `https://...` address it prints. Your webhook URL is that address plus `/webhook`. Quick tunnel addresses change each time you restart, so you have to update the URL in Meta when that happens.

## Connect the Meta test number

Use Meta's free **test number** while building. Don't connect a business's real WhatsApp number until the assistant has been checked with real products.

1. Go to [developers.facebook.com](https://developers.facebook.com) > **My Apps** > **Create app** > type **Business**, then add the **WhatsApp** product.
2. **WhatsApp > API Setup**:
   - Copy the **temporary access token** into `WHATSAPP_TOKEN`. It expires after 24 hours; for longer, create a System User token in Business Settings.
   - Copy the test number's **Phone number ID** into `WHATSAPP_PHONE_NUMBER_ID`.
   - Under **To**, add and verify your own phone number. The test number can only message numbers on this list (up to 5).
3. **App settings > Basic**: copy the **App secret** into `WHATSAPP_APP_SECRET`.
4. Choose any random string for `WHATSAPP_VERIFY_TOKEN` (e.g. `openssl rand -hex 16`).
5. Restart `uvicorn` so it reads the new `.env`, and keep the tunnel running.
6. **WhatsApp > Configuration > Webhook > Edit**: paste the callback URL (`https://<tunnel>/webhook`) and your verify token, then click **Verify and save**. Meta calls `GET /webhook`, and the server answers if the tokens match.
7. Under **Webhook fields**, click **Subscribe** next to **messages**.
8. Send a WhatsApp message from your verified phone to the test number. You should see it in the uvicorn log and get a reply.

## Deploy to Render

`render.yaml` describes the service (free plan, Frankfurt region, health check on `/health`).

1. Push this repo to GitHub.
2. Render dashboard > **New** > **Blueprint**, pick the repo, and fill in the five secret values from your `.env` when asked.
3. When the deploy is live, open `https://<service>.onrender.com/health` and check it shows the business name.
4. In Meta, go to **WhatsApp > Configuration > Webhook > Edit** and change the Callback URL to `https://<service>.onrender.com/webhook` (same verify token).
5. Use a **permanent token**, because the temporary one expires after 24 hours. In business.facebook.com go to **Settings > Users > System users**, click **Add** and choose role **Admin**. Assign it the app and the WhatsApp account (full control), then click **Generate token**. Pick the app, set expiry to **Never**, and tick `whatsapp_business_messaging` and `whatsapp_business_management`. Put the token in Render's `WHATSAPP_TOKEN`.

The free plan sleeps after 15 idle minutes, so the first reply after that takes about a minute. Chat memory also resets on each restart. For a paying client, switch to `plan: starter` with a disk (see the comment in `render.yaml`).

If messages reach Meta but never reach the server, the WhatsApp Business Account may not be subscribed to your app. Run `POST https://graph.facebook.com/v21.0/<WABA_ID>/subscribed_apps` with your token.

## Use it for another business

All business details are in a YAML file. The code doesn't need to change.

1. Copy `data/goherbal.yaml` to `data/<client>.yaml`.
2. Fill in name, description, location, hours, delivery, payment methods, handoff phone, the fixed messages (`fallback`, `non_text`, optional `handoff`) and the products. Set any fact you don't know to `null`; the assistant will then say it will check with the team instead of guessing.
3. Set `BUSINESS_FILE=data/<client>.yaml` in that deployment's `.env`.
4. Check the answers with `python -m app.chat --reset` before connecting a number.

Product fields: `name`, `price_kes`, `size`, `benefits`, `how_to_use`, `in_stock`, and optional `keywords` (extra search words, e.g. Swahili or Sheng like `usingizi`, because keyword search only matches words that appear in the product text). Entries marked `placeholder: true` are never shown to customers.

The rules in `prompts/system.md` are written for an herbal shop (no medical claims). Change them if the new client sells something else.

## Project layout

```
app/config.py      settings from .env (Africa/Nairobi timezone)
app/business.py    loads the business YAML
app/retrieval.py   BM25 product search (ProductRetriever interface, so embeddings can replace it)
app/store.py       SQLite: last messages per phone number, handled webhook ids
app/llm.py         Anthropic call
app/assistant.py   the reply pipeline used by both WhatsApp and the CLI
app/whatsapp.py    signature check, webhook parsing, sending replies
app/main.py        FastAPI: WhatsApp webhook, Paystack webhook, admin resume, payment sweeper
app/chat.py        local terminal chat (questions only; ordering runs over WhatsApp)
app/flow.py        conversation: order steps, CANCEL/RETRY, payment rules, handoff cases
app/cards.py       order card pictures (receipt image on WhatsApp messages)
app/receipt_page.py  the "View order" receipt page
app/texts.py       customer-facing wording in English and Swahili (one language per customer)
app/intent.py      Claude structured output: intent + product + quantity (never prices)
app/orders.py      Order, OrderItem and per-phone Conversation tables
app/core.py        channel-agnostic routing (handoff / order / question) shared by WhatsApp and web
app/shops.py       loads the website chat shops (one YAML per shop in SHOPS_DIR)
app/insurance.py   insurance agent demo: estimates, qualifying questions, lead capture, leads table
app/web.py         website chat API, rate limit, demo pages
static/widget.js   the embeddable chat bubble
data/shops/        shop files: demo/ (demo service), goherbal/ (GoHerbal service)
app/paystack.py    M-Pesa charge, transaction verify, webhook signature
app/phone.py       Kenyan M-Pesa number normalisation
scripts/demo_seed.py  reset the DB and check .env before a demo
data/goherbal.yaml GoHerbal facts and its 14 live products
prompts/system.md  assistant rules
```
