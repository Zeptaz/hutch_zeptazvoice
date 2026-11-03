# Retail hotline: phone demo and test calls

The phone path: **caller → SIP (PJSIP) → Asterisk 20 LTS → `Dial(AudioSocket/...)` → Voice telephony worker → Resolve → retailer platform**.
Asterisk decodes G.711 (A-law on Sri Lankan trunks); the worker receives 8 kHz signed-linear audio and keypad
digits (RFC 4733 DTMF, forwarded by `chan_audiosocket` since Asterisk 20.15).

## 1. Start the services

| Service | Command (from its repository) | Ports |
| --- | --- | --- |
| Resolve | `uvicorn backend.resolve.app.main:app --port 8090` with `RESOLVE_RETAIL_ENABLED=true`, `RETAIL_PROVIDER=mock`, `RETAIL_SECRET_KEY` (32 bytes), `RETAIL_HOTLINE_NUMBERS=1717`, `VOICE_HMAC_SECRET` | 8090 |
| Telephony worker | `uvicorn telephony.server:app --port 8091` with `HUTCH_RESOLVE_BASE_URL=http://<resolve>:8090/api/v1`, `HUTCH_RESOLVE_HMAC_SECRET` (same secret), `TELEPHONY_AUDIOSOCKET_PORT=9092`, and `GEMINI_API_KEY` (or `VOICE_LIVE_BACKEND=fake` for tests) | 8091 control, 9092 AudioSocket |
| Asterisk | `docker compose -f deploy/asterisk/compose.dev.yaml up --build` | 5060/udp SIP, 10000-10099/udp RTP |

`TELEPHONY_CONTROL_ALLOWED_IPS` must include the PBX address (Docker Desktop presents containers as 127.0.0.1).

## 2. Call from a softphone

Register MicroSIP, Zoiper or Linphone to `<this machine>:5060` as user **6001** (password `SIP_6001_PASSWORD`,
default `dev-6001-change-me`) and dial **1717**. Extension 6001 presents caller ID `+94785550039`, which is
registered to synthetic retailer **700121** in the seed. Type `700121#` when asked, then say "what's my wallet
balance". Register a second softphone as **6002** to act as the human agent: say "agent" or press 0 and the call
is queued to 6002.

## 3. Call without a phone (CLI test caller)

```
docker exec <asterisk-container> asterisk -rx "channel originate Local/94785550091@test-dial extension 700149@test-caller"
```

The `test-dial` context presents `+94785550091` as caller ID; `test-caller` waits for the opening prompt, types
`700149#` and plays a stock prompt three times as "speech". With `VOICE_LIVE_BACKEND=fake` each spoken segment is
heard as the next line of `VOICE_FAKE_SCRIPT` (default: balance, last three transactions, goodbye).

Seeded synthetic retailers: run `python scripts/gen_retail_seed.py > NUL` in Resolve to print the tester table
(retailer ID, registered number, PIN). Retailer `N` has ID `700100 + 7N` and number `+9478555 0000 + 13N`.

## 4. Load test without Asterisk

```
python -m loadtest.audiosocket_caller --calls 50 --ramp 20 --retailers-json pairs.json --csv results.csv
```

## Verified (2026-11-03, Windows 11, Docker Desktop, fake Live backend)

* Asterisk 20.15.2 → AudioSocket channel → worker → Resolve → PostgreSQL: keypad retailer ID verified, three spoken
  turns (balance, transactions, goodbye) answered, call ended with disposition `hangup`.
* Asterisk 20.11 does **not** forward DTMF over AudioSocket; use 20.15+ (Alpine 3.23 package) or 22 LTS.
* A real softphone call with real Gemini Live and Sinhala/Tamil speech over 8 kHz audio is **not yet verified**.
