# whatsapp-assistant

A WhatsApp AI assistant that answers a shop's customers in English, Swahili or Sheng, using only that shop's own product list, prices and delivery fees.

Built by JBN Media. The first client is GoHerbal (Nairobi). Each business is one YAML file, so the same code serves any shop.

## How it works

1. A customer messages the WhatsApp number. Meta sends the message to `POST /webhook`.
2. We check Meta's signature, skip delivery statuses, our own echoes and retried webhooks, reply `200` straight away, and mark the message as read.
3. We find the 5 products that best match the message (BM25 keyword search over name, benefits and how-to-use).
4. Claude gets the rules in `prompts/system.md`, the shop facts, those products and the last 10 messages with this customer, and writes a short reply (under 80 words).
5. We send the reply through the WhatsApp Cloud API.

If the model is unsure, it says "let me check with the team". If the API fails, the customer gets the fallback message from the YAML. Images and voice notes get a polite "please type your question".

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

Use Meta's free **test number** while building. Don't connect a business's real WhatsApp number until the bot has been checked with real products.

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
2. Fill in name, description, location, hours, delivery, payment methods, handoff phone, the two fixed messages and the products. Set any fact you don't know to `null`; the bot will then say it will check with the team instead of guessing.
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
app/main.py        FastAPI webhook
app/chat.py        local terminal chat
data/goherbal.yaml GoHerbal facts (products still placeholders)
prompts/system.md  assistant rules
```
