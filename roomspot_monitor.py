#!/usr/bin/env python3
"""Roomspot listing monitor.

Polls the Roomspot portal for listings that are either special offers
(isExtraAanbod == true) or aimed at one of WATCHED_TARGET_GROUPS, diffs
them against a local seen.json state file, and sends a Telegram alert for
every listing that wasn't there before.

If TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set, alerts are printed
to stdout instead of sent.

Usage:
    python roomspot_monitor.py --once          # single poll (CI mode)
    python roomspot_monitor.py                 # poll forever every 5 min
"""

import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

API_URL = "https://www.roomspot.nl/portal/object/frontend/getallobjects/format/json"
DETAIL_URL = "https://www.roomspot.nl/portal/object/frontend/getobject/format/json?id={id}"
STATE_FILE = Path(__file__).parent / "seen.json"
POLL_INTERVAL = 300  # seconds, loop mode only
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) roomspot-monitor/1.0"

# Doelgroep (target group) codes to alert on, in addition to all special offers.
WATCHED_TARGET_GROUPS = {"student", "regulier"}
# Skip listings where what you'd pay each month (total rent minus estimated
# rent allowance) is above this.
MAX_NET_RENT = 600
# Stored in seen.json; when it changes, the next run re-baselines silently
# instead of alerting on every listing the new scope newly matches.
SCOPE = f"extra+{','.join(sorted(WATCHED_TARGET_GROUPS))};net<={MAX_NET_RENT}"

# Huurtoeslag (rent allowance) 2027, single person aged 23+, no children.
# Source: Regeling huurtoeslaggrenzen 2027 (Staatscourant 2026, 39507), as
# summarised by nettokompas.nl / checklijn.nl. Update these every January.
HT_BASISHUUR = 212.70               # own contribution at low income
HT_KWALITEITSKORTINGSGRENS = 517.14  # rent up to here is covered 100%
HT_AFTOPPINGSGRENS = 740.12          # 65% between the two limits, 40% above
HT_HUURGRENS = 959.71                # rent above this is ignored
HT_INCOME_THRESHOLD = 24150          # allowance starts shrinking above this income
HT_INCOME_RATE = 0.27                # per year, of income above the threshold


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat(timespec='seconds')}] {msg}", flush=True)


def fetch_objects() -> list:
    req = urllib.request.Request(API_URL, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.load(resp)
    # The portal wraps the listing array in a "result" key; tolerate both shapes.
    objects = payload.get("result", payload) if isinstance(payload, dict) else payload
    if not isinstance(objects, list):
        raise ValueError(f"Unexpected API response shape: {type(objects).__name__}")
    return objects


def birth_date() -> date | None:
    """Read BIRTH_DATE (YYYY-MM-DD or DD-MM-YYYY) from the environment."""
    raw = os.environ.get("BIRTH_DATE", "").strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    if raw:
        log("BIRTH_DATE is set but not in YYYY-MM-DD or DD-MM-YYYY format; ignoring it")
    return None


def age_on(born: date, day: date) -> int:
    return day.year - born.year - ((day.month, day.day) < (born.month, born.day))


def fetch_age_range(listing_id: str) -> tuple[int, int] | None:
    """Return (minimumAge, maximumAge) from the listing detail; 0 means no limit.

    Returns None if the detail can't be fetched, so the caller can fail open.
    """
    req = urllib.request.Request(DETAIL_URL.format(id=listing_id), headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            detail = json.load(resp).get("result") or {}
        return int(detail.get("minimumAge") or 0), int(detail.get("maximumAge") or 0)
    except Exception as exc:
        log(f"Could not fetch age range for {listing_id}: {exc}")
        return None


def age_fits(age: int, age_range: tuple[int, int]) -> bool:
    low, high = age_range
    return (not low or age >= low) and (not high or age <= high)


def format_age_range(age_range: tuple[int, int] | None) -> str | None:
    if not age_range or not any(age_range):
        return None
    low, high = age_range
    if low and high:
        return f"Age {low}-{high}"
    return f"Age {low}+" if low else f"Age up to {high}"


def target_groups(obj: dict) -> set:
    return {g.get("code") for g in obj.get("doelgroepen") or [] if isinstance(g, dict)}


def rent(obj: dict) -> float | None:
    for key in ("totalRent", "netRent", "price"):
        try:
            return float(obj[key])
        except (KeyError, TypeError, ValueError):
            continue
    return None


def annual_income() -> float:
    """ANNUAL_INCOME from the environment; unset means at or below the threshold."""
    try:
        return float(os.environ.get("ANNUAL_INCOME") or 0)
    except ValueError:
        log("ANNUAL_INCOME is not a number; assuming maximum rent allowance")
        return 0.0


def rent_allowance(obj: dict) -> float:
    """Estimated monthly huurtoeslag for this listing, 0 if it doesn't qualify.

    Based only on the bare rent (netRent): since 2026 service costs don't count.
    """
    if obj.get("huurtoeslagMogelijk") is not True:
        return 0.0
    try:
        bare = min(float(obj["netRent"]), HT_HUURGRENS)
    except (KeyError, TypeError, ValueError):
        return 0.0
    amount = (
        max(0.0, min(bare, HT_KWALITEITSKORTINGSGRENS) - HT_BASISHUUR)
        + 0.65 * max(0.0, min(bare, HT_AFTOPPINGSGRENS) - HT_KWALITEITSKORTINGSGRENS)
        + 0.40 * max(0.0, bare - HT_AFTOPPINGSGRENS)
    )
    amount -= HT_INCOME_RATE * max(0.0, annual_income() - HT_INCOME_THRESHOLD) / 12
    return round(max(0.0, amount), 2)


def net_rent(obj: dict) -> float | None:
    """What you'd actually pay per month: total rent minus estimated allowance."""
    gross = rent(obj)
    return None if gross is None else round(gross - rent_allowance(obj), 2)


def is_affordable(obj: dict) -> bool:
    """Net rent (after allowance) within MAX_NET_RENT.

    Listings with no parseable rent are kept so nothing is missed silently.
    """
    amount = net_rent(obj)
    return amount is None or amount <= MAX_NET_RENT


def is_watched(obj: dict) -> bool:
    in_scope = bool(obj.get("isExtraAanbod")) or bool(target_groups(obj) & WATCHED_TARGET_GROUPS)
    return in_scope and is_affordable(obj)


def watched_listings(objects: list) -> dict:
    """Return {listing_id: listing} for every listing in scope."""
    offers = {}
    for obj in objects:
        if not isinstance(obj, dict) or not is_watched(obj):
            continue
        listing_id = str(obj.get("id") or obj.get("dwellingID") or obj.get("urlKey"))
        offers[listing_id] = obj
    return offers


def listing_url(obj: dict) -> str:
    url_key = obj.get("urlKey")
    if url_key:
        return f"https://www.roomspot.nl/aanbod/te-huur/details/{url_key}"
    return "https://www.roomspot.nl/aanbod/te-huur"


def describe(obj: dict) -> str:
    street = obj.get("street") or obj.get("address") or "Unknown address"
    number = obj.get("houseNumber") or ""
    city = (obj.get("city") or {}).get("name") if isinstance(obj.get("city"), dict) else obj.get("city")
    parts = [f"{street} {number}".strip()]
    if city:
        parts.append(str(city))
    gross = rent(obj)
    if gross is not None:
        allowance = rent_allowance(obj)
        if allowance:
            parts.append(
                f"gross EUR {gross:.2f} | net EUR {net_rent(obj):.2f} after ~EUR {allowance:.2f} allowance"
            )
        else:
            parts.append(f"gross = net EUR {gross:.2f} (no rent allowance)")
    return " | ".join(parts)


def send_telegram(text: str) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log(f"[dry-run] Telegram not configured, would send: {text}")
        return False
    data = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    ).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    with urllib.request.urlopen(req, timeout=30) as resp:
        ok = json.load(resp).get("ok", False)
    if not ok:
        log("Telegram API returned ok=false")
    return ok


def alert(listing_id: str, text: str, label: str = "alert") -> None:
    if send_telegram(text):
        log(f"Sent {label} for {listing_id}")


def load_state() -> set | None:
    """Return seen IDs, or None if there is no state or it was built for another scope."""
    if not STATE_FILE.exists():
        return None
    state = json.loads(STATE_FILE.read_text())
    if state.get("scope") != SCOPE:
        return None
    return set(state.get("ids", []))


def save_state(ids: set) -> None:
    STATE_FILE.write_text(
        json.dumps(
            {
                "scope": SCOPE,
                "ids": sorted(ids),
                "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            },
            indent=2,
        )
        + "\n"
    )


def poll() -> None:
    offers = watched_listings(fetch_objects())
    seen = load_state()

    if seen is None:
        # First run (or scope changed): record what's live now, don't alert on it.
        save_state(set(offers))
        log(f"Baseline ({SCOPE}): {len(offers)} listing(s) currently live")
        return

    new_ids = set(offers) - seen
    born = birth_date()
    age = age_on(born, date.today()) if born else None
    skipped = 0
    for listing_id in sorted(new_ids):
        obj = offers[listing_id]
        age_range = fetch_age_range(listing_id)
        if age is not None and age_range and not age_fits(age, age_range):
            reason = f"{format_age_range(age_range)}, you are {age}"
            log(f"Skipped {listing_id}: {reason}")
            alert(
                listing_id,
                f"Skipped Roomspot listing ({reason})\n{describe(obj)}\n{listing_url(obj)}",
                label="skip notice",
            )
            skipped += 1
            continue
        kind = "special offer" if obj.get("isExtraAanbod") else "listing"
        groups = ", ".join(sorted(g for g in target_groups(obj) if g)) or "unknown"
        lines = [f"New Roomspot {kind} ({groups})!", describe(obj)]
        age_text = format_age_range(age_range)
        if age_text:
            lines.append(age_text)
        lines.append(listing_url(obj))
        alert(listing_id, "\n".join(lines))

    # Age-skipped listings are still marked seen so they aren't re-checked every run.
    save_state(seen | set(offers))
    log(f"Checked: {len(offers)} live, {len(new_ids)} new, {skipped} skipped for age")


TELEGRAM_LIMIT = 4000  # Telegram caps messages at 4096 characters


def closing_date(obj: dict) -> datetime | None:
    try:
        return datetime.strptime(str(obj.get("closingDate")), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def digest() -> None:
    """Send one Telegram summary of every open listing that passes all filters.

    Read-only: does not touch seen.json.
    """
    now = datetime.now()
    born = birth_date()
    age = age_on(born, date.today()) if born else None
    entries = []
    for listing_id, obj in watched_listings(fetch_objects()).items():
        closes = closing_date(obj)
        if closes and closes < now:
            continue
        age_range = fetch_age_range(listing_id)
        time.sleep(0.3)  # be gentle: one detail request per listing
        if age is not None and age_range and not age_fits(age, age_range):
            continue
        lines = [describe(obj)]
        extra = [t for t in (format_age_range(age_range), closes and f"closes {closes:%a %d %b %H:%M}") if t]
        if extra:
            lines.append(" | ".join(extra))
        lines.append(listing_url(obj))
        entries.append((closes or datetime.max, "\n".join(lines)))

    entries.sort(key=lambda e: e[0])
    header = f"Roomspot digest: {len(entries)} open listing(s) that fit your filters, soonest deadline first"
    messages, current = [], header
    for _, text in entries:
        if len(current) + len(text) + 2 > TELEGRAM_LIMIT:
            messages.append(current)
            current = text
        else:
            current += "\n\n" + text
    messages.append(current)
    for n, text in enumerate(messages, 1):
        alert(f"digest part {n}/{len(messages)}", text, label="digest")
    log(f"Digest: {len(entries)} listing(s) in {len(messages)} message(s)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitor Roomspot listings")
    parser.add_argument("--once", action="store_true", help="poll once and exit (for CI)")
    parser.add_argument(
        "--digest", action="store_true", help="send one summary of all open matching listings and exit"
    )
    args = parser.parse_args()

    if args.digest:
        digest()
        return 0

    if args.once:
        poll()
        return 0

    while True:
        try:
            poll()
        except Exception as exc:  # keep the loop alive on transient errors
            log(f"Poll failed: {exc}")
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    sys.exit(main())
