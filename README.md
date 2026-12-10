# gx-redeem — Personal Training Check-In Kiosk

Dedicated kiosk (tablet + USB/Bluetooth barcode scanner acting as a
keyboard wedge) that lets a member scan their membership barcode and
automatically redeems one Personal Training session from their package
registration — no staff or member interaction beyond the scan itself.
Members without their card can type the barcode in via the "No ID? Enter
barcode manually" link.

This deployment is scoped to the Personal Training category only
(`REDEEM_CATEGORY_ID`). It structurally cannot see or touch a different
paid program the member happens to also have (e.g. swim lesson packages),
since the offering cache is built from a category-scoped search and each
scan only considers registrations whose offering is in that cache. If
another program needs this same kiosk treatment, deploy a separate
instance with a different `REDEEM_CATEGORY_ID` rather than generalizing
this one.

## Flow

On startup and every `CACHE_REFRESH_INTERVAL_SECONDS`, the app caches the
package offerings in `REDEEM_CATEGORY_ID` via `GET /programs/offerings/search`.
That search only returns offerings currently open for registration, but a
member's package stays redeemable after its offering stops selling. So the
search runs a second time with an `as_of` window reaching back two years
(`{start:YYYY-MM-DDT00:00:00,end:2099-12-31T23:59:59}`, the same approach as
the `daxko-mcp` connector), and the two results are merged.

1. Barcode scanned → `GET /members/?barcode={barcode}&active_only=true`
   → member_id, name. The search response has no photos, so the photo
   comes from a separate, best-effort `GET /members/{member_id}`.
2. `GET /members/{member_id}/registrations?program_type=package` → all of
   the member's package registrations in one call. Keep only those whose
   `(program_id, offering_id)` is in the cached, category-scoped offering
   list, with `session_details.status == "active"` and
   `remaining_instances > 0`. (The per-offering roster endpoint doesn't
   return `session_details`, so it can't be used for this.)
3. If multiple active packages match, auto-pick the one expiring soonest.
4. Check `redeemed_sessions` on the chosen registration for a redemption
   dated today in the branch's local timezone (`BRANCH_TIMEZONE`, not the
   server's UTC clock) — this is both the daily cap (1/day) and the
   duplicate-scan guard.
5. Resolve `instructor_id` from the registration's default
   `instructor_name` via the local `INSTRUCTORS` mapping. Best-effort: if
   the name isn't mapped, the redemption still goes through, just with no
   instructor on record.
6. `POST /packages/redeem` with `registration_id`, `redemption_datetime`
   (branch local time, `MM-DD-YYYY HH:MM:SS` — Daxko rejects timestamps
   that look like they're in the future), and `instructor_id` when known.
7. Return a `status` the kiosk UI maps to a sound cue and on-screen message.

## Response contract (`POST /api/scan`)

| `status` | `reason` | Meaning | Sound | Note logged to Daxko? |
|---|---|---|---|---|
| `redeemed` | — | Success | Success chime | No |
| `declined` | `daily_cap` | Already redeemed today | Soft double-beep | No |
| `error` | `no_active_package` | No active package in this category | Error buzz | Yes |
| `error` | `api_error` | Daxko API call failed / cache not loaded | Error buzz | Yes |
| `error` | `member_not_found` | Barcode didn't match a member | Error buzz | No (no member to attach a note to) |

Failure notes are written via `POST /members/{member_id}/notes` with
`note_type: "Staff Action"`, `author: "gx-redeem kiosk"` — a note, not an
alert, so it doesn't interrupt staff at every future check-in but leaves a
reviewable trail. Note-writing is best-effort and never blocks or crashes
the scan response.

Every scan also writes one `Scan result:` line to the app log (INFO for
`redeemed`/`declined`, WARNING for `error`), for example:

```
Scan result: status=redeemed member=M123 offering="8 Session Package" remaining=5/8
Scan result: status=declined reason=daily_cap member=M123 offering="8 Session Package"
Scan result: status=error reason=member_not_found barcode=...4821 (10 chars) message="Member not found"
```

It carries the Daxko `member_id`, never the member's name. When no member
matched, it logs only the barcode's last four characters and length.
Search Render's logs for `Scan result` to see what each scan did.

## Setup

```bash
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in Daxko credentials + REDEEM_CATEGORY_ID
python app.py           # dev server on http://localhost:5000
```

## Config (env vars)

| Var | Required | Notes |
|---|---|---|
| `DAXKO_CLIENT_ID` / `DAXKO_CLIENT_SECRET` | yes | Same Render env var pattern as `daxko-dashboard` / `jcc-pos` |
| `DAXKO_OAUTH_SCOPE` | no (default `OPS_5413`) | |
| `REDEEM_CATEGORY_ID` | yes | Daxko category/tag ID for Personal Training — confirm exact ID from Daxko admin, don't guess |
| `BRANCH_ID` | no (default `B725`) | Also used as the `location_ids` filter on the offering search |
| `BRANCH_TIMEZONE` | no (default `America/New_York`) | Used for the redemption timestamp and the "already redeemed today" check |
| `INSTRUCTORS_JSON` | no | JSON object `{"instructor_id": "Full Name", ...}` — overrides the hardcoded placeholder mapping without a code change |
| `CACHE_REFRESH_INTERVAL_SECONDS` | no (default 86400) | Offering cache refresh cadence |
| `LOG_LEVEL` | no (default `INFO`) | |
| `PORT` | no (default 10000) | Port gunicorn binds to |

## Deployment (Render)

- Start command: `gunicorn app:app`. Gunicorn picks up `./gunicorn.conf.py`
  automatically (one sync worker, bound to `$PORT`), so
  `gunicorn -c gunicorn.conf.py app:app` is equivalent.
- The offering-cache refresh loop is started as a background thread from
  gunicorn's `post_fork` hook, not at module import time — same fix that
  stabilized `gx-schedule`.
- `GET /healthz` reports when the offering cache was last refreshed and how
  many offerings it holds. Point the Render health check at it. An
  `offering_count` of 0 means the category search matched nothing and every
  scan will fail with `no_active_package` — check `REDEEM_CATEGORY_ID`.
  The log line `Offering cache refreshed: N offering(s) in category ...
  (X open for registration, Y closed)` shows the same thing.
- On Render's free plan the service sleeps after ~15 minutes idle, so the
  first scan after a quiet spell waits for a cold start and a fresh cache
  load. A paid instance avoids this for a kiosk that has to answer
  immediately.

## Known open items

- **`INSTRUCTORS` mapping needs real `instructor_id` values before
  production.** The values in `app.py` are test/placeholder IDs. Set
  `INSTRUCTORS_JSON` once the real IDs are confirmed from Daxko admin or a
  live cart-registration response — no code change needed.
- **No confirmation/undo step** — fully automatic by design, so a mis-scan
  or wrong barcode read means a real redemption happens. A "last
  redemption" quick-undo affordance for staff is a reasonable v2 if this
  becomes a problem in practice; out of scope for v1.
- **`member_not_found` has nowhere to attach an audit note** (no
  `member_id` to attach it to) — fails silently on the audit-trail side by
  design; only the on-screen error is shown.
- **"Expiring soonest" sorts `expiration_date` as text.** That's correct
  for ISO dates (`YYYY-MM-DD`) but wrong across a year boundary if Daxko
  returns `MM/DD/YYYY`. Not yet checked against a live response; only
  matters for members with more than one active package.
- Sound cues are synthesized tones via the Web Audio API
  (`static/kiosk.js`) rather than sourced audio files, so there's nothing
  to deploy/host — swap in real audio files there if a different sound is
  wanted later.
