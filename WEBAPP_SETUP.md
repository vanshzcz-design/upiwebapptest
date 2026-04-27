# Telegram Web App version

This project now includes a Telegram Web App frontend.

## What changed

- Added `templates/telegram_webapp.html` — mobile Telegram Web App UI.
- Added `telegram_webapp.py` — Flask API for:
  - user dashboard
  - balance/referral link
  - daily bonus
  - UPI withdrawal request
  - redeem-code withdrawal
  - gift code claim/create
  - task list and task proof submission
- Updated `web_server.py` to register the Web App routes.
- Updated `core.py` main keyboard to show **🚀 Open Web App** when `PUBLIC_BASE_URL` is set.

## Important

Telegram Web Apps cannot run without a Telegram bot launcher. The bot remains as the secure launcher/backend, but users can do the main work inside the Web App.

## Railway environment variables

Set these in Railway:

```env
BOT_TOKEN=your_bot_token_here
ADMIN_ID=7353041224
PUBLIC_BASE_URL=https://your-railway-domain.up.railway.app
BOT_USERNAME=RealUpilootbot
DB_PATH=/data/bot_database.db
```

`PUBLIC_BASE_URL` must be HTTPS. After deployment, open your bot and press `/start`. The keyboard will show **🚀 Open Web App**.

## Local testing

For normal Telegram Web App auth, open from Telegram only.

For local/dev browser testing only, you can temporarily set:

```env
ALLOW_WEBAPP_DEV_LOGIN=1
```

Then open:

```text
http://localhost:8000/app?uid=7353041224
```

Do not enable `ALLOW_WEBAPP_DEV_LOGIN` in production.
