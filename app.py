"""
gx-redeem — category-scoped Personal Training session redemption kiosk.

Barcode scan -> member lookup -> find active PT package -> auto-redeem one
session. No staff/member interaction beyond the scan itself. See README.md
for the full flow and the handoff spec this was built from.
"""

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from flask import Flask, jsonify, render_template, request

if os.path.exists(".env"):
    from dotenv import load_dotenv

    load_dotenv()

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("gx-redeem")

app = Flask(__name__)

# --- Config -----------------------------------------------------------
DAXKO_BASE = "https://api.partners.daxko.com/api/v1"
DAXKO_TOKEN_URL = "https://api.partners.daxko.com/auth/token/"
DAXKO_OAUTH_SCOPE = os.environ.get("DAXKO_OAUTH_SCOPE", "OPS_5413")

DAXKO_CLIENT_ID = os.environ["DAXKO_CLIENT_ID"]
DAXKO_CLIENT_SECRET = os.environ["DAXKO_CLIENT_SECRET"]

BRANCH_ID = os.environ.get("BRANCH_ID", "B725")

# Alper JCC Miami is Eastern time. Redemption timestamps must be sent in
# the branch's local time — Render's server clock is UTC, and Daxko
# rejects timestamps that appear to be in the future when compared
# against local time. Configurable in case this app is ever reused for
# a branch in a different timezone.
BRANCH_TIMEZONE = ZoneInfo(os.environ.get("BRANCH_TIMEZONE", "America/New_York"))

# Which category this kiosk is scoped to. Set per-deployment (env var), so
# you could run multiple instances of this app for different programs
# without touching code. This deployment is Personal Training specifically.
CATEGORY_ID = os.environ["REDEEM_CATEGORY_ID"]  # e.g. "TAG8557"

CACHE_REFRESH_INTERVAL_SECONDS = int(
    os.environ.get("CACHE_REFRESH_INTERVAL_SECONDS", 24 * 60 * 60)
)

# How far back the offering search's as_of window reaches, so offerings that
# have closed to new registrations stay in the cache (see
# refresh_offering_cache). Two years, matching the daxko-mcp connector.
OFFERING_LOOKBACK_DAYS = 730

# Local instructor mapping (Daxko's API has no clean instructor-list
# endpoint outside the cart-registration flow, so this is maintained by
# hand). Override in production via the INSTRUCTORS_JSON env var
# (JSON object of instructor_id -> instructor name) without a code change;
# falls back to these placeholder values otherwise.
#
# TODO: these are TEST/PLACEHOLDER ids. Pull real instructor_ids from
# Daxko admin (or a live cart-registration response) before production use.
_DEFAULT_INSTRUCTORS = {
    "INS22124": "John Doe",
    "INS22125": "Sally Jones",
}
if os.environ.get("INSTRUCTORS_JSON"):
    INSTRUCTORS = json.loads(os.environ["INSTRUCTORS_JSON"])
else:
    INSTRUCTORS = _DEFAULT_INSTRUCTORS

# --- OAuth token cache --------------------------------------------------
_token_cache = {"access_token": None, "expires_at": 0}
_token_lock = threading.Lock()
TOKEN_REFRESH_MARGIN_SECONDS = 60


def get_access_token():
    """Client-credentials OAuth against the Daxko Operations token endpoint.
    Caches the token in memory and refreshes it shortly before it expires.
    """
    with _token_lock:
        if (
            _token_cache["access_token"]
            and time.time() < _token_cache["expires_at"] - TOKEN_REFRESH_MARGIN_SECONDS
        ):
            return _token_cache["access_token"]

        resp = requests.post(
            DAXKO_TOKEN_URL,
            json={
                "client_id": DAXKO_CLIENT_ID,
                "client_secret": DAXKO_CLIENT_SECRET,
                "grant_type": "client_credentials",
                "scope": DAXKO_OAUTH_SCOPE,
            },
            timeout=10,
        )
        if not resp.ok:
            log.error(
                "Daxko OAuth token request failed: %s %s | body: %s",
                resp.status_code, resp.reason, resp.text,
            )
        resp.raise_for_status()
        data = resp.json()
        _token_cache["access_token"] = data["access_token"]
        _token_cache["expires_at"] = time.time() + data.get("expires_in", 3600)
        return _token_cache["access_token"]


# --- Cache of valid package offerings in this category -----------------
_offering_cache = {"offerings": [], "last_refreshed": None}
_offering_cache_lock = threading.Lock()


def _search_offerings(access_token, as_of=None):
    """All package offerings in CATEGORY_ID at BRANCH_ID, following the
    search's `after` cursor across pages."""
    offerings, after = [], None
    while True:
        params = {
            "category_ids": CATEGORY_ID,
            "offering_types": "package",
            "location_ids": BRANCH_ID,
            "limit": 100,
        }
        if as_of:
            params["as_of"] = as_of
        if after:
            params["after"] = after
        resp = requests.get(
            f"{DAXKO_BASE}/programs/offerings/search",
            headers={"Authorization": f"Bearer {access_token}"},
            params=params,
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        batch = data.get("offerings") or []
        offerings.extend(batch)
        after = data.get("after")
        if not after or not batch:
            return offerings


def refresh_offering_cache():
    """Pull all package-type offerings scoped to CATEGORY_ID.

    Daxko's offering search only returns offerings that are open for
    registration right now. A member's package stays redeemable after its
    offering closes to new sign-ups, so a closed offering must still be in
    this cache. A second search with an `as_of` window (registration window
    touching the last two years) picks those up; the results are merged.
    This is the same approach the daxko-mcp connector uses.

    NOTE: the search API nests program_id under offering["program"]["id"],
    NOT a flat "program_id" key — verified against the OpenAPI spec. We
    flatten it here on ingest so the rest of the app can use simple
    offering["program_id"] / offering["offering_id"] access.
    """
    access_token = get_access_token()

    found = {}
    for offering in _search_offerings(access_token):
        if offering.get("id"):
            found[offering["id"]] = offering
    open_count = len(found)

    lookback_start = datetime.now(BRANCH_TIMEZONE).date() - timedelta(days=OFFERING_LOOKBACK_DAYS)
    as_of = f"{{start:{lookback_start.isoformat()}T00:00:00,end:2099-12-31T23:59:59}}"
    try:
        for offering in _search_offerings(access_token, as_of=as_of):
            if offering.get("id"):
                found.setdefault(offering["id"], offering)
    except requests.RequestException:
        # Keep the currently-open offerings rather than failing the refresh.
        log.exception("Offering search with as_of window failed; caching open offerings only")

    flattened = []
    for offering in found.values():
        program = offering.get("program") or {}
        flattened.append({
            "offering_id": offering.get("id"),
            "program_id": program.get("id"),
            "name": offering.get("name") or program.get("name"),
        })

    with _offering_cache_lock:
        _offering_cache["offerings"] = flattened
        _offering_cache["last_refreshed"] = datetime.now(timezone.utc)
    log.info(
        "Offering cache refreshed: %d offering(s) in category %s "
        "(%d open for registration, %d closed)",
        len(flattened),
        CATEGORY_ID,
        open_count,
        len(flattened) - open_count,
    )


def refresh_offering_cache_loop():
    """Initial synchronous refresh, then periodic background refresh.
    Started as a daemon thread from gunicorn's post_fork hook (or from
    the __main__ block for local dev) — never at bare module import time.
    """
    while True:
        try:
            refresh_offering_cache()
        except requests.RequestException:
            log.exception("Offering cache refresh failed; will retry")
        time.sleep(CACHE_REFRESH_INTERVAL_SECONDS)


def cache_is_ready():
    return _offering_cache["last_refreshed"] is not None


# --- Routes -------------------------------------------------------------


@app.route("/")
def kiosk():
    return render_template("kiosk.html")


@app.route("/healthz")
def healthz():
    # offering_count of 0 means the category search matched nothing, so
    # every scan will fail with no_active_package — check REDEEM_CATEGORY_ID.
    return jsonify({
        "status": "ok",
        "offering_cache_last_refreshed": (
            _offering_cache["last_refreshed"].isoformat()
            if _offering_cache["last_refreshed"]
            else None
        ),
        "offering_count": len(_offering_cache["offerings"]),
    })


@app.route("/api/scan", methods=["POST"])
def scan_member():
    """
    Fully automatic: scan -> lookup -> redeem, no staff/member interaction.
    Returns a result the kiosk UI displays for ~3 seconds then resets.
    Every outcome is also written to the app log as one "Scan result:" line.
    """
    barcode = (request.json or {}).get("barcode", "").strip()
    result = process_scan(barcode)
    log_scan_result(result, barcode)
    return jsonify(result), 200


def log_scan_result(result, barcode):
    """One log line per scan, so each outcome is visible in Render's logs.

    Logs the Daxko member_id, never the member's name. When no member
    matched there is no member_id, so it logs only the barcode's last four
    characters and its length, which is enough to spot a mis-read.
    """
    parts = [f"status={result['status']}"]
    if result.get("reason"):
        parts.append(f"reason={result['reason']}")
    member_id = (result.get("member") or {}).get("member_id")
    if member_id:
        parts.append(f"member={member_id}")
    elif barcode:
        parts.append(f"barcode=...{barcode[-4:]} ({len(barcode)} chars)")
    else:
        parts.append("barcode=(empty)")
    if result.get("offering_name"):
        parts.append(f'offering="{result["offering_name"]}"')
    if result["status"] == "redeemed":
        parts.append(f"remaining={result['remaining_instances']}/{result['total_instances']}")
    if result["status"] == "error":
        parts.append(f'message="{result["message"]}"')
    level = logging.WARNING if result["status"] == "error" else logging.INFO
    log.log(level, "Scan result: %s", " ".join(parts))


def process_scan(barcode):
    """Look up the member, find their package and redeem one session.
    Returns the response dict for /api/scan."""
    if not barcode:
        return {
            "status": "error",
            "reason": "member_not_found",
            "message": "No barcode received",
        }

    try:
        access_token = get_access_token()
        # NOTE: the /members/ search endpoint's active-filter param is
        # named "active_only" (verified against spec), not "is_active_only".
        resp = requests.get(
            f"{DAXKO_BASE}/members/",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"barcode": barcode, "active_only": True},
            timeout=10,
        )
        resp.raise_for_status()
        members = resp.json().get("members", [])
    except requests.RequestException:
        log.exception("Daxko API error during member lookup")
        return {
            "status": "error",
            "reason": "api_error",
            "message": "Unable to process — see front desk",
        }

    if not members:
        return {
            "status": "error",
            "reason": "member_not_found",
            "message": "Member not found",
        }

    member = members[0]
    member_id = member["member_id"]
    member_name = member.get("name", {})

    # The /members/ search response does NOT include photos (verified
    # against spec) — only GET /members/{member_id} does. Fetch it as a
    # separate, best-effort call so a photo-lookup hiccup never blocks
    # a redemption.
    member_photo = fetch_member_photo(member_id, access_token)

    member_summary = {
        "member_id": member_id,
        "first_name": member_name.get("preferred_name") or member_name.get("first_name"),
        "last_name": member_name.get("last_name"),
        "photo_url": member_photo,
    }

    if not cache_is_ready():
        log_failure_note(
            member_id, access_token,
            "Auto-redeem failed: offering cache not yet loaded"
        )
        return {
            "status": "error",
            "reason": "api_error",
            "message": "System not ready — see front desk",
            "member": member_summary,
        }

    try:
        matches = find_active_packages_for_member(member_id, access_token)
    except requests.RequestException as e:
        log.exception("Daxko API error while checking packages for member %s", member_id)
        log_failure_note(
            member_id, access_token,
            f"Auto-redeem API error while checking packages: {e}"
        )
        return {
            "status": "error",
            "reason": "api_error",
            "message": "Unable to process — see front desk",
            "member": member_summary,
        }

    if not matches:
        log_failure_note(
            member_id, access_token,
            "Auto-redeem failed: no active package found in this category"
        )
        return {
            "status": "error",
            "reason": "no_active_package",
            "message": "No active sessions found — see front desk",
            "member": member_summary,
        }

    if len(matches) > 1:
        matches.sort(key=lambda m: m["expiration_date"])

    chosen = matches[0]

    if already_redeemed_today(chosen):
        return {
            "status": "declined",
            "reason": "daily_cap",
            "message": "Already redeemed today",
            "member": member_summary,
            "offering_name": chosen["offering_name"],
        }

    # Instructor attribution is best-effort only — instructor_id is not
    # required by /packages/redeem, and there's no way for an unattended
    # kiosk to actually confirm who delivered the session anyway. A
    # missing or unmapped default instructor should never block a real
    # redemption; it just means this one entry has no instructor on record.
    instructor_id = resolve_instructor_id(chosen["default_instructor_name"])

    redeem_payload = {
        "registration_id": chosen["registration_id"],
        "redemption_datetime": datetime.now(BRANCH_TIMEZONE).strftime("%m-%d-%Y %H:%M:%S"),
    }
    if instructor_id:
        redeem_payload["instructor_id"] = instructor_id

    try:
        redeem_resp = requests.post(
            f"{DAXKO_BASE}/packages/redeem",
            headers={"Authorization": f"Bearer {access_token}"},
            json=redeem_payload,
            timeout=10,
        )
        if not redeem_resp.ok:
            log.error(
                "Daxko redeem request failed: %s %s | payload: %s | body: %s",
                redeem_resp.status_code, redeem_resp.reason, redeem_payload, redeem_resp.text,
            )
        redeem_resp.raise_for_status()
    except requests.RequestException as e:
        log.exception("Daxko API error during redeem for member %s", member_id)
        log_failure_note(
            member_id, access_token,
            f"Auto-redeem API error for {chosen['offering_name']}: {e}"
        )
        return {
            "status": "error",
            "reason": "api_error",
            "message": "Unable to process — see front desk",
            "member": member_summary,
        }

    return {
        "status": "redeemed",
        "member": member_summary,
        "offering_name": chosen["offering_name"],
        "instructor_name": chosen["default_instructor_name"] if instructor_id else None,
        "remaining_instances": chosen["remaining_instances"] - 1,
        "total_instances": chosen["total_instances"],
    }


def fetch_member_photo(member_id, access_token):
    """Best-effort photo lookup via the single-member detail endpoint.
    Never blocks or fails the scan response if it errors out.
    """
    try:
        resp = requests.get(
            f"{DAXKO_BASE}/members/{member_id}",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=5,
        )
        resp.raise_for_status()
        photos = resp.json().get("photos", [])
        return next((p["url"] for p in photos if p.get("type") == "regular"), None)
    except requests.RequestException:
        log.warning("Photo lookup failed for member %s", member_id)
        return None


def already_redeemed_today(package):
    """Check redeemed_sessions for any redemption dated today.

    "Today" is the branch's local date, not the server's: Render's clock is
    UTC, which is already tomorrow from ~7-8pm Eastern onward. Using the
    server date there would miss that evening's earlier redemption and let
    a second one through.
    """
    today = datetime.now(BRANCH_TIMEZONE).strftime("%m/%d/%Y")
    for session in package.get("redeemed_sessions", []):
        if session["redeemed_date"] == today:
            return True
    return False


def resolve_instructor_id(instructor_name):
    for iid, name in INSTRUCTORS.items():
        if name == instructor_name:
            return iid
    return None


def log_failure_note(member_id, access_token, message):
    """Best-effort logging; never let a note failure crash the kiosk response."""
    try:
        requests.post(
            f"{DAXKO_BASE}/members/{member_id}/notes",
            headers={"Authorization": f"Bearer {access_token}"},
            json={
                "note_type": "Staff Action",
                "note": message,
                "author": "gx-redeem kiosk",
            },
            timeout=10,
        )
    except requests.RequestException:
        log.warning("Failed to write audit note for member %s: %s", member_id, message)


def find_active_packages_for_member(member_id, access_token):
    """
    GET /members/{member_id}/registrations?program_type=package returns
    ALL of the member's package registrations in one call, including
    session_details (redemption counts, PP-prefixed registration_id, etc)
    — the roster endpoint never returns session_details, despite matching
    docs elsewhere; verified directly against a live response.

    Category scoping is preserved by intersecting against the cached,
    CATEGORY_ID-scoped offering list: a registration is only considered a
    match if its (program_id, offering_id) pair is one this kiosk already
    knows belongs to Personal Training. Any package the member has in a
    different category is structurally excluded here, same guarantee as
    before, just enforced client-side instead of via per-offering lookups.
    """
    valid_offering_keys = {
        (o["program_id"], o["offering_id"]) for o in _offering_cache["offerings"]
    }

    resp = requests.get(
        f"{DAXKO_BASE}/members/{member_id}/registrations",
        headers={"Authorization": f"Bearer {access_token}"},
        params={"program_type": "package"},
        timeout=10,
    )
    resp.raise_for_status()
    registrations = resp.json().get("registrations", [])

    matches = []
    for reg in registrations:
        key = (reg.get("program_id"), reg.get("offering_id"))
        if key not in valid_offering_keys:
            continue  # not a Personal Training package — never considered

        session_details = reg.get("session_details")
        if session_details and session_details.get("status") == "active" \
                and session_details.get("remaining_instances", 0) > 0:
            matches.append({
                "program_id": reg.get("program_id"),
                "offering_id": reg.get("offering_id"),
                "offering_name": reg.get("offering_name"),
                "registration_id": session_details["registration_id"],
                "expiration_date": session_details.get("expiration_date", ""),
                "remaining_instances": session_details["remaining_instances"],
                "total_instances": session_details["total_instances"],
                "default_instructor_name": session_details.get("instructor_name"),
                "redeemed_sessions": session_details.get("redeemed_sessions", []),
            })
    return matches


if __name__ == "__main__":
    threading.Thread(target=refresh_offering_cache_loop, daemon=True).start()
    app.run(debug=True)
