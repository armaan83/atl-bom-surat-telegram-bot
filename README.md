# ✈️🗞️ ATL → Mumbai deals + Surat news — Telegram bot (twice daily)

Sends you a Telegram message **twice a day (10 AM & 10 PM Atlanta time)** with:

1. **Cheapest 3 flight deals** — Atlanta (ATL) → Mumbai (BOM), round-trip economy.
   Searches several departure windows across the next ~6 months ("cheapest anytime"),
   each trip ~14 days, and always shows the 3 cheapest it found.
2. **🎫 Cheapest 3 one-way deals** — same ATL → BOM route as **one-way** fares on the
   sampled departure dates. If the cheapest one-way is **$550 or less** (configurable,
   see below) it is flagged with a **🚨 ONE-WAY DEAL ALERT**.
3. **🔴 From Surat** — latest Surat, Gujarat headlines (Google News)
4. **🌴 Gujarat** — Gujarat news (Google News + DeshGujarat)
5. **🇮🇳 India** — top India headlines (Google News + Times of India + Indian Express)

Runs in the cloud on **GitHub Actions** — the bot itself does not need your Mac
to be on. (The optional fallback trigger in `scripts/fire-update.sh` does need
a scheduler running somewhere; see the schedule note in step 4.)

Example of what each flight line looks like:

```
1. 💰 $945 round-trip — Delta, KLM
     📅 Tue, Feb 09, 2027 → Tue, Feb 23, 2027 (14 days)
     ✈️ ATL → AMS → BOM
     🔗 Check this fare on Google Flights

🎫 One-way: ATL → BOM
🚨 ONE-WAY DEAL ALERT: $512 — at/under the $550 alert threshold!
1. 💰 $512 one-way — Delta, KLM 🚨
     📅 Tue, Feb 09, 2027
     ✈️ ATL → AMS → BOM
     🔗 Check this fare on Google Flights
```

**Tuning the one-way alert:** the $550 threshold is a default. To change it, add a
repo **variable** (Settings → Secrets and variables → Actions → Variables tab)
named `ONE_WAY_ALERT_PRICE_USD` with your number (e.g. `500`), or set it in a
local `.env`-style shell env. One-way alerts ride along in every scheduled update;
you can also run a one-way-only update any time from the Actions tab
(Run workflow → mode `oneway`).

---

## Setup (≈10 minutes, one time)

### 1. Create the Telegram bot

1. In Telegram, open **@BotFather** and send `/newbot`.
2. Give it a name and a username ending in `bot` (e.g. `YourNameATLUpdatesBot`).
3. BotFather replies with an **HTTP API token** like `123456789:AAE...`.
   Copy it — this is `TELEGRAM_BOT_TOKEN` below.
4. Open a chat with your new bot and tap **Start** (or send it any message).
5. Get your numeric chat ID: in your browser open
   `https://api.telegram.org/bot<PASTE_TOKEN_HERE>/getUpdates`
   and look for `"chat":{"id": 123456789}`. That number is `TELEGRAM_CHAT_ID`.

### 2. Create a (private) GitHub repo with these files

Quickest, from this folder on your Mac (needs the `gh` CLI, already at github.com login):

```bash
cd "New Online Trade/telegram-flight-news-bot"
gh repo create atl-bom-surat-telegram-bot --private --source=. --push
```

Or manually: create a new private repo at github.com, then upload/push the
**contents of this folder** (so `.github/workflows/twice-daily.yml` ends up at
the repo root — GitHub only runs workflows from the root).

### 3. Add the secrets

In the repo: **Settings → Secrets and variables → Actions → New repository secret**

| Secret | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | token from BotFather |
| `TELEGRAM_CHAT_ID` | numeric chat id from step 1 |

Optional (later upgrade, see below): `SERPAPI_API_KEY`.

### 4. Test it, then let it run

1. **Actions tab** → enable workflows if GitHub asks.
2. Pick **“Twice-daily ATL to Mumbai deals + Surat news”** → **Run workflow** → mode `test` → Run.
   You should get an immediate Telegram ping: *“✅ Telegram bot connected.”*
3. Run it again with mode `all` to see a full deals + news update.
4. After that it runs itself — see the schedule note below. No further action needed.

> **Schedule (two triggers, one update):**
>
> 1. GitHub's own `schedule` cron fires at **10:00 AM and 10:00 PM Atlanta
>    time** (`timezone: "America/New_York"`, so daylight-saving is automatic).
>    On a **free** plan this only works in a **public** repo, and GitHub still
>    drops runs under load — measured here at 3 of 12 windows, each 3–4 h late.
> 2. `scripts/fire-update.sh` is called by an external scheduler at **10:05**
>    and **22:05** Atlanta. It checks whether GitHub's cron already covered the
>    slot; if not, it dispatches the workflow itself.
>
> A duplicate-send guard in `bot.py` (`MIN_SEND_GAP_MINUTES`, default 360)
> makes sure a slot never produces two updates, so both triggers can coexist.
> To change the times, change both the `cron:` line and the external scheduler.

### Sending to multiple Telegram accounts

Everyone on the recipient list gets every update, identically.

1. Each person opens your bot in Telegram and taps **Start** (required — a bot
   cannot message someone who hasn't started it; sends to them will fail and
   the run log will flag that recipient position).
2. You collect each person's chat ID: open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` — one `"chat": {"id": …}`
   entry per person who messaged the bot (check `first_name`/`username` in the
   JSON to tell them apart).
3. Add all the IDs to the **`TELEGRAM_CHAT_ID`** secret, comma-separated, e.g.
   `111222333,444555666,777888999` — or keep your own ID there and put the rest
   in a second optional secret, `TELEGRAM_CHAT_IDS`. Negative IDs
   (`-100…`) are group chats: adding the bot to a family group and listing
   that one group ID also works, and everyone in the group sees the updates.
4. **Remove someone:** delete their ID from the secret. If a run shows a
   recipient failure in the Actions log, that account has blocked the bot or
   never tapped Start — fix or remove that ID.

IDs are never printed in logs or messages — only recipient positions (#1, #2…).

---

## How the flight prices work (honest version)

You chose **no API key**, so prices come from the free
[`fast-flights`](https://github.com/AWeirdDev/fast-flights) Google Flights scraper:

- It searches round-trip ATL↔BOM for departure windows ~45, 75, 105, 135, 165 days out
  (14-day trips) and reports the **3 cheapest**, each linking to that exact
  Google Flights search so you can confirm/book.
- Separately it searches **one-way ATL→BOM** on those same departure dates and
  reports the **3 cheapest one-ways**, with a 🚨 alert flag at/under the
  `ONE_WAY_ALERT_PRICE_USD` threshold (default $550).
- Free scraping is **best-effort**: Google sometimes blocks automated checks.
  If a run can't fetch live prices, the bot still sends the update with
  clickable links to check those same windows manually instead of sending nothing.
- Fares change constantly — always confirm the price at the link before booking.

**Optional upgrade (recommended later):** get a free key at
[serpapi.com](https://serpapi.com) (Google Flights API), add it as the
`SERPAPI_API_KEY` repo secret, and the bot automatically switches to that
much more reliable source — no code change needed.

### Using Skyscanner for prices

Skyscanner's **official** Travel API is partner-only: you must apply to their
Partnerships team and be approved as a travel business (their application
reportedly lists a minimum of ~100k monthly active users) — not a realistic
route for a personal bot. The practical route is **SerpApi's
`skyscanner_flights` engine**, which returns Skyscanner prices/deep-links
through the same SerpApi key:

1. Add the `SERPAPI_API_KEY` secret (above).
2. Add a repo **variable** `FLIGHT_SOURCE` = `skyscanner`
   (Settings → Secrets and variables → Actions → Variables tab).
3. Done — round-trip and one-way prices now come from Skyscanner (via SerpApi),
   with Google Flights via SerpApi as automatic fallback, then the free scraper.

Search usage is the same as Google mode (5 round-trip + 5 one-way searches per
scheduled run; check your plan quota at serpapi.com). The bot resolves
Skyscanner's internal ATL/BOM place IDs itself via SerpApi's autocomplete.

Even **without any key**, every update includes a
“🔍 Compare … on Skyscanner” link using the cheapest dates found, so you can
cross-check the Google Flights fares on Skyscanner in one tap.

## News sources (all free, no key)

- 🔴 **Surat:** Google News RSS search “Surat Gujarat” (last 2 days)
- 🌴 **Gujarat:** Google News “Gujarat” + DeshGujarat RSS
- 🇮🇳 **India:** Google News “India news” + Times of India & Indian Express RSS

Headlines already sent are remembered (GitHub Actions cache) so the evening
update doesn't repeat the morning's stories.

## Run it locally (optional)

```bash
pip install -r requirements.txt

python bot.py --dry-run            # print the full update, send nothing
python bot.py --mode flights --dry-run
python bot.py --mode oneway --dry-run
python bot.py --mode news --dry-run
TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=... python bot.py --mode test
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| No Telegram message after a run | Open the Actions run log. A missing-secret error means step 3 isn't done. Check the chat has **started** the bot (step 1.4). |
| `test` mode works, `all` has no live flight prices | Google blocked the free scrape that run; you'll get fallback links. Add `SERPAPI_API_KEY` for reliable prices. |
| Scheduled runs never appear | On a **free** GitHub plan, `schedule` only fires in **public** repos — that is why this repo is public (no secrets are committed, so nothing leaks). A private repo gets manual runs only. Even in a public repo GitHub drops runs, so the external scheduler in step 4 is what guarantees delivery. |
| Scheduled runs stopped after ~2 months | GitHub auto-disables scheduled workflows in inactive public repos after 60 days. Push any commit, or re-enable in the Actions tab. |
| Wrong Telegram chat | Re-check `TELEGRAM_CHAT_ID` from `getUpdates` — group chats have negative IDs. |

## Files

| File | Purpose |
|---|---|
| `bot.py` | All logic: flights, news, Telegram send, de-duplication |
| `.github/workflows/twice-daily.yml` | The update workflow: GitHub's 10 AM / 10 PM cron + manual runs |
| `scripts/fire-update.sh` | External fallback trigger — checks whether GitHub's cron missed the slot, dispatches if so |
| `requirements.txt` | `fast-flights` scraper dependency |
| `.env.example` | Secret names to configure |
