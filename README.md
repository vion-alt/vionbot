# vion's bot - Telegram-controlled Instagram bot

Control an Instagram account from Telegram. Log in by sending your Instagram session ID (the `sessionid` cookie)
to the bot. Password login is currently broken upstream in the Instagram library ("version out of date"). The account stays hosted across restarts.

You can also let the bot create accounts for you (`/create` or `!create`): it asks for name, username, email and
password, Instagram mails a code, you send the code back, and the new account is hosted and its session saved.

Telegram ID and bot token are in `config.py` (env vars `OWNER_ID` / `BOT_TOKEN` override them).

## Using it

1. Start the bot (see below). Open your bot in Telegram, send `/menu`, tap **Login**.
2. Paste your `sessionid` cookie value as one message (it is deleted right after).
3. Use `!menu` in any Instagram DM/group. Commands must be sent from the hosted account itself or from an admin.

Creating accounts: `/create` (guided, 3 questions) or `/create Name | username | email`. Send the
email code when it asks. `/created` lists what you made, `/cancel` stops. From Instagram: `!create name | username | email`.
New accounts are heavily limited by Instagram at first; give them a day before running swipes on them.

Multiple accounts: send `/login` once per account (each with its own session ID). `/accounts` lists them, `/logout @username` removes one, and `/status` and `/ping` cover all of them. Each account answers `!` commands on its own, with its own admin list. Delay and attack texts are shared.

Admins: `/add @name` and `/dis @name` (Telegram, by Telegram username) and `!add @name` / `!dis @name`
(Instagram, by Instagram username). Granting/revoking is owner only. The two lists are separate.

`!swipe` needs you to reply to the target message. `!swipe1`, `!attack`, `!nclock` work in the chat they are sent in.
Save attack texts with `/add attack <text>` (repeat to build the list).

## Limits, and why the bot does not stop any more

Instagram meters the Android app and the web app separately. The bot runs on the Android surface and, when that
one is blocked, switches to the web surface and keeps going; it retries the Android surface every 10 minutes and
switches back when it clears. A `🔀` line shows up in the log bot, `🔀 web surface` in `/status`.

There is no auto-sleep. On a limit the bot keeps the account alive: each message is retried up to 4 times across
both surfaces, and idle accounts drop to one inbox check per second (busy ones stay fast) so far fewer requests
are spent. Only `/cool` still stops an account, and only because you asked it to.

## Proxies (optional)

Not needed to run. If you want them, create `proxies.txt` next to `main.py`, one per line:

## Media commands

`!tts <text>` replies to your command with a voice note saying exactly that text (`TTS_LANG`, default `en`).
`!song <name>` replies "searching", picks the best match from several results (official audio / Topic channel first,
no live/cover/remix unless asked) and replies with it as an audio message. Order: YouTube, YouTube app clients,
SoundCloud (close matches only), Deezer 30 s preview. If YouTube says "confirm you're not a bot", put a `cookies.txt`
(Netscape format) next to `main.py` or set `SONG_COOKIES`, or set `SONG_PROXY`.

`!ai <question>` asks an AI and replies with the answer. Reply to a message and send `!ai <question>` to ask about that
message. Set at least one free key as an environment variable: `GEMINI_API_KEY` (aistudio.google.com/apikey, best
all-rounder) and/or `GROQ_API_KEY` (console.groq.com/keys, very fast Llama 70B); optional `OPENROUTER_API_KEY` and
paid `ANTHROPIC_API_KEY`. If one provider is rate limited the next one answers.
`!pfp @user` replies to your command with that person's profile picture (also sent to your Telegram).

## Request rate (why DMs got blocked)

Inbox polling is capped per account: one request per `POLL_GAP_IDLE` (1.0 s) while quiet, one per `POLL_GAP_HOT`
(0.2 s) while something is running or a message arrived in the last minute, however many pollers run. Lower values are
faster but Instagram blocks DMs (error 1404006) on accounts that poll at machine speed.

## Realtime (push) mode

Each account keeps one realtime connection to Instagram (`realtime.py`, the same channel the phone app uses). Instagram pushes
every new message down it, the bot reads the message from the push and runs the command: no inbox requests at all while it is
connected (that polling is what causes DM blocks). If the connection drops the bot polls slowly until it is back, then replays
what it missed. Look for `realtime subscribed` in the log bot.
`REALTIME=0` turns it off. `RT_GAP_IDLE=30` adds a safety-net inbox check every 30 s (default 0 = none).
