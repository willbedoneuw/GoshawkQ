# GoshawkQ

A small **test** tool that logs a Telegram account in through **raw TDLib**
(`libtdjson`) and reports **every server step, line by line**, into a private
Telegram bot chat — while deliberately trying to reach the **SMS** delivery of
the login code.

It does two things and nothing else:

1. **Logs in** an account (phone → email/email-code if required → login code →
   2FA password if required), pushing toward the SMS code path.
2. **Saves the session** (TDLib's encrypted database) and can **verify it
   persists** by reopening it without logging in again.

There is no message sending, no contact handling, nothing extra. It is a
diagnostic harness to answer one question: *for this number, does Telegram give
us an SMS code, and if not, exactly where and why does it stop?*

---

## How it works (architecture)

Two independent pieces:

| Piece | What it is | Talks to |
|------|-------------|----------|
| **Control bot** | A normal Bot API bot (long polling, pure standard library) | You, in a private chat |
| **Login engine** | A raw TDLib client via `libtdjson` (ctypes) | Telegram servers |

You send the phone/email/codes to the **control bot**; the bot feeds them to
the **TDLib** client and streams back everything the server does.

> The only external requirement is **libtdjson**. There are **no pip packages**
> to install — everything else is Python's standard library.

---

## Requirements

- **Python 3.10+**
- **TDLib built** on the machine (produces `libtdjson.so`). You said this is
  already running on your terminal, so you likely already have it — you just
  need its path (see below).
- Telegram **API_ID** / **API_HASH** from <https://my.telegram.org>.
- A **bot token** from [@BotFather](https://t.me/BotFather).
- Your **numeric user id** (from [@userinfobot](https://t.me/userinfobot)).
- A **test phone number you own**.

---

## 1. Get / locate `libtdjson`

GoshawkQ needs the compiled TDLib JSON library, `libtdjson.so`.

### If TDLib is already built

Find the file:

```bash
# common places / by name
sudo find / -name 'libtdjson.so*' 2>/dev/null
# or, if the loader already knows it:
ldconfig -p | grep tdjson
```

Note the full path, e.g. `/usr/local/lib/libtdjson.so`. You'll put it in
`.env` as `TDJSON_PATH` (or let auto-discovery find it if it's in a standard
directory).

### If you need to build TDLib

Follow the official build guide for your OS:
<https://tdlib.github.io/td/build.html>. A typical Ubuntu/Debian build:

```bash
sudo apt-get update
sudo apt-get install -y make git zlib1g-dev libssl-dev gperf cmake clang libc++-dev libc++abi-dev
git clone https://github.com/tdlib/td.git
cd td && mkdir build && cd build
cmake -DCMAKE_BUILD_TYPE=Release ..
cmake --build . --target tdjson -j"$(nproc)"
# result: ./libtdjson.so   (copy it somewhere stable, e.g. /usr/local/lib)
sudo cp libtdjson.so /usr/local/lib/ && sudo ldconfig
```

Building can take 20–40 minutes and needs a few GB of RAM. It's a one-time step.

---

## 2. Get the code

```bash
git clone https://github.com/willbedoneuw/GoshawkQ.git
cd GoshawkQ
```

---

## 3. Configure

Copy the example env file and fill it in:

```bash
cp .env.example .env
```

Edit `.env`:

```ini
API_ID=123456
API_HASH=your_api_hash
BOT_TOKEN=123456:AA...          # from @BotFather
OWNER_ID=111111111              # your numeric id, the ONLY allowed user
TDJSON_PATH=/usr/local/lib/libtdjson.so   # leave empty to auto-discover
```

`.env` is git-ignored — it never gets committed.

---

## 4. Run

```bash
python main.py
```

On start it prints which `libtdjson` it loaded and then the bot goes online.
Open the bot in Telegram and send `/start`.

---

## 5. Use it

In the bot chat:

| Command | What it does |
|---------|--------------|
| `/login` | Start a login. The bot asks for the phone, then walks the flow. |
| `/cancel` | Cancel the current attempt and close the client. |
| `/status` | Show what the bot is currently waiting for. |
| `/resend` | Issue one official code resend now. |
| `/accounts` | List stored sessions. |
| `/restore <id>` | Reopen a stored session and confirm it still reaches Ready. |

Typical run:

1. `/login`
2. Bot: *"Send the phone number…"* → you send `+98…`
3. If Telegram requires it: bot asks for the **email**, then the **email code**.
4. Bot shows the **CODE INFO** (current type, next type, timeout).
5. If SMS is offered now → it asks for the SMS code. If SMS is only *next*, it
   waits the server's official timeout and does **one** resend to reach SMS.
6. If the account has 2FA, it asks for the password.
7. On success: **OUTCOME: LOGIN_READY** and the session is saved.
8. Run `/restore <id>` (id shown by `/status` or `/accounts`) to prove the
   session persists without logging in again.

---

## Reading the reports

Everything the server does is streamed into the chat, e.g.:

```
AUTH STATE  authorizationStateWaitCode
CODE INFO
  current : authenticationCodeTypeTelegramMessage
  next    : authenticationCodeTypeSms
  length  : 5
  timeout : 60s
SMS NEXT   SMS is offered as the NEXT method. Waiting 60s, then one resend…
RESEND     issuing resendAuthenticationCode (scheduled after 60s timeout).
AUTH STATE  authorizationStateWaitCode
CODE INFO
  current : authenticationCodeTypeSms
  …
SMS        server is delivering the code by SMS — waiting for it.
```

Every raw server **error** is shown verbatim (`code` + `message`) so you can
see exactly where it stops.

### Final outcome codes

| Outcome | Meaning |
|--------|---------|
| `LOGIN_READY` | Logged in; session saved. |
| `SMS_AVAILABLE_NOW` | SMS was the current code type immediately. |
| `SMS_AVAILABLE_AFTER_RESEND` | SMS reached after the official wait + resend. |
| `SMS_NOT_OFFERED` | Server never offered SMS (current or next). |
| `CLIENT_REQUIREMENT_BLOCKED` | Server demanded Firebase/Play-Integrity attestation, which a raw client can't pass. |
| `EMAIL_STEP_FAILED` | The email verification step failed. |
| `TWO_FACTOR_FAILED` | Wrong 2FA password (you can retry). |
| `RATE_LIMITED` | Telegram FLOOD_WAIT / too many attempts. |
| `NETWORK_FAILURE` | Couldn't reach Telegram. |
| `NUMBER_REJECTED` | Number invalid/banned/without an account. |
| `SESSION_RESTORE_FAILED` | Logged in but the saved session didn't persist. |
| `CANCELLED` | You cancelled. |

---

## What it will and won't do about SMS

It uses **only official means** to push toward SMS: it completes every
prerequisite the server asks for, reads the offered code types, respects the
server's own timeout, and performs **one** official `resendAuthenticationCode`
if SMS is the announced *next* method.

It will **not** spam resends, rotate connections mid-login, spoof an official
client, or fake attestation. Whether SMS is offered is ultimately the Telegram
server's decision. Per Telegram's own docs, non-official clients may simply not
be offered the SMS code type — if that happens you'll see `SMS_NOT_OFFERED` or
`CLIENT_REQUIREMENT_BLOCKED`, which is itself a useful, definitive result.

---

## Privacy / safety notes

- Only `OWNER_ID` can use the bot; everyone else is ignored.
- The phone number is **masked** in all reports (`+98******1234`).
- The SMS code, email code, 2FA password, encryption key and auth key are
  **never** shown or written to disk or logs. Messages containing them are
  **deleted** from the chat right after use.
- The session lives only in the git-ignored `data/` directory.
- One attempt, one TDLib client, one live connection at a time. The tool never
  calls `logOut` (that would destroy the saved session).

---

## Troubleshooting

- **`Could not locate libtdjson`** → set `TDJSON_PATH` in `.env` to the full
  path of `libtdjson.so`.
- **`API_ID_INVALID` in the report** → check `API_ID` / `API_HASH`.
- **Bot never replies** → check `BOT_TOKEN`, and that you're messaging from the
  account whose id is `OWNER_ID`.
- **`RATE_LIMITED`** → you've tried too often; wait out the FLOOD_WAIT before
  retrying.

---

*Test tool. Use only with phone numbers and accounts you own.*
