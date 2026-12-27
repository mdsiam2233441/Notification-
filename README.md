# New Release Notification Bot

A Telegram bot that sends subscribers a notification (with image, when available) when a new serial episode is found.

## Files
- `bot.py`: the bot
- `Dockerfile`: build instructions for Railway

## Deploy on Railway
1. Upload `bot.py` and `Dockerfile` to a **private** GitHub repository.
2. On railway.com choose **New Project → Deploy from GitHub repo**.
3. Add these service **Variables**:

| Variable | Value |
|---|---|
| `BOT_TOKEN` | Token from @BotFather |
| `ADMIN_ID` | Your numeric Telegram ID |
| `DB_PATH` | `/data/bot.db` |

4. Add a **Volume** to the service with mount path `/data`.
5. Deploy, then send `/start` to your bot.

Optional variables: `CHECK_MINUTES` (default 15), `SITEMAP_URL` (main site sitemap).

## User commands
| Command | Action |
|---|---|
| `/start` | Turn notifications on |
| `/stop` | Turn notifications off |
| `/latest` | Show recent releases |

## Admin commands
| Command | Action |
|---|---|
| `/panel` | Open the admin panel |
| `/add Serial name \| serial link` | Watch a serial |
| `/check` | Check for new episodes now |
| `/preview link` | See a sample notification |
| `/post link \| serial \| episode name \| episode \| season \| OTT \| language \| DD-MM-YYYY` | Send a notification manually |

To add an image to a manual post, send the photo with the `/post` line as its caption.

After adding a serial, run `/check` once. The first check only saves existing episodes; later ones are sent.

## Limitations
- Automatic updates may not work if a site needs login, blocks bots, or does not use normal links for episodes. Use `/post` in that case.
- Details a site does not provide are shown as `N/A`.
- Each check sends at most 20 notifications per serial; the rest follow in later checks.

## Troubleshooting
- **No links found:** the bot could not read episodes from that page.
- **Conflict** in logs: the same token is running somewhere else.
- **Token leaked:** use `/revoke` in @BotFather and update `BOT_TOKEN`.
- 
