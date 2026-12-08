"""The request portal's rules: what requesters may ask for, and how far a request has got."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from urllib.parse import urlsplit

from platewright.core.plan import ActivePlate, DemandPlan

MAX_PER_MODEL = 10_000
MAX_NOTES = 1000


@dataclass(frozen=True)
class CatalogItem:
    slug: str
    name: str
    file_id: int | None
    min_age: int | None
    small_parts: bool
    on_hand: int


def catalog(models: list, plates: list[ActivePlate], on_hand: dict[str, int]) -> list[CatalogItem]:
    """Models a requester may ask for: test print passed, may be handed out, and made by an
    active plate (so the operator can actually print it). Sorted by name."""
    made = {k for p in plates for k, n in p.mix.items() if n > 0}
    return [CatalogItem(slug=m["slug"], name=m["name"], file_id=m["bambuddy_file_id"], min_age=m["min_age"],
                        small_parts=m["small_parts"] == "yes", on_hand=max(on_hand.get(m["slug"], 0), 0))
            for m in sorted(models, key=lambda m: m["name"].lower())
            if m["status"] == "qualified" and m["distribution_ok"] == "yes" and m["slug"] in made]


def parse_request(form: dict, allowed: set[str], today: dt.date) -> tuple[dict[str, int], str, str, list[str]]:
    """(items, due, notes, errors) from the request form: qty_<slug> fields, due, notes."""
    errors: list[str] = []
    items: dict[str, int] = {}
    for slug in sorted(allowed):
        raw = str(form.get(f"qty_{slug}", "") or "").strip()
        if not raw:
            continue
        if not (raw.isascii() and raw.isdigit()):
            errors.append("Quantities are whole numbers.")
            continue
        n = int(raw)
        if n > MAX_PER_MODEL:
            errors.append(f"At most {MAX_PER_MODEL:,} of one kind per request.")
        elif n > 0:
            items[slug] = n
    if not items and not errors:
        errors.append("Ask for at least one.")
    due = str(form.get("due", "") or "").strip()
    try:
        if dt.date.fromisoformat(due) < today:
            errors.append("The date has already passed.")
    except ValueError:
        errors.append("Pick the date you need them by.")
    notes = str(form.get("notes", "") or "").strip()
    if len(notes) > MAX_NOTES:
        errors.append(f"The note is too long (at most {MAX_NOTES} characters).")
    return items, due, notes, list(dict.fromkeys(errors))


@dataclass(frozen=True)
class Progress:
    stage: str  # waiting | declined | cancelled | accepted | printing | ready | delivered
    label: str
    ready: int = 0  # on hand for it plus already out
    total: int = 0

    @property
    def fraction(self) -> float:
        return min(self.ready / self.total, 1.0) if self.total else 0.0


def progress(status: str, demand_status: str | None, plan: DemandPlan | None, agreed_total: int) -> Progress:
    """What the requester sees. After acceptance it follows the demand: parts on hand for it
    (earliest demand first, as everywhere else) plus parts that went out."""
    if status == "requested":
        return Progress("waiting", "Waiting for a reply")
    if status == "declined":
        return Progress("declined", "Not possible")
    if status == "cancelled":
        return Progress("cancelled", "Cancelled")
    if demand_status == "done":
        return Progress("delivered", "Handed over", agreed_total, agreed_total)
    if plan is None:
        return Progress("accepted", "Accepted")
    total = plan.demand.total
    if plan.delivered >= total:
        return Progress("delivered", "Handed over", total, total)
    ready = plan.delivered + plan.covered
    if plan.short == 0:
        return Progress("ready", "Ready", total, total)
    return Progress("printing", f"Being made: {ready} of {total}", ready, total)


# -- model suggestions ----------------------------------------------------------------------

SUGGEST_HOSTS = ("makerworld.com", "printables.com", "thingiverse.com")
MAX_OPEN_SUGGESTIONS = 10


def suggest_host(url: str) -> str | None:
    """The model site a link points at, or None if it isn't one of the accepted ones."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or parts.username or parts.password:
        return None
    return next((h for h in SUGGEST_HOSTS if host == h or host.endswith("." + h)), None)


def parse_suggestion(form: dict, today: dt.date) -> tuple[dict, list[str]]:
    """({url, title, description, qty, due}, errors) from the suggestion form. A quantity is
    optional; with one, a date is needed too."""
    errors: list[str] = []
    url = str(form.get("url", "") or "").strip()
    if len(url) > 500 or not suggest_host(url):
        errors.append("Paste a link to the model's page on MakerWorld, Printables or Thingiverse.")
    title = " ".join(str(form.get("title", "") or "").split())[:120]
    description = str(form.get("description", "") or "").strip()
    if len(description) > MAX_NOTES:
        errors.append(f"The description is too long (at most {MAX_NOTES} characters).")
    raw = str(form.get("qty", "") or "").strip()
    qty = 0
    if raw:
        if not (raw.isascii() and raw.isdigit()):
            errors.append("How many is a whole number.")
        else:
            qty = int(raw)
            if qty > MAX_PER_MODEL:
                errors.append(f"At most {MAX_PER_MODEL:,}.")
    due_raw = str(form.get("due", "") or "").strip()
    due = None
    if due_raw:
        try:
            if dt.date.fromisoformat(due_raw) < today:
                errors.append("The date has already passed.")
            due = due_raw
        except ValueError:
            errors.append("Pick a date, or leave it empty.")
    if qty and not due and not errors:
        errors.append("Say by when you need them.")
    return {"url": url, "title": title, "description": description, "qty": qty, "due": due}, errors


def suggestion_progress(status: str, model_status: str | None, in_catalog: bool) -> Progress:
    """What the requester sees for a suggestion. While added, it follows the model's test print."""
    if status == "suggested":
        return Progress("waiting", "Waiting for a reply")
    if status == "declined":
        return Progress("declined", "Not possible")
    if status == "cancelled":
        return Progress("cancelled", "Cancelled")
    if status == "requested":
        return Progress("accepted", "Now a request")
    if status == "available" or in_catalog:
        return Progress("ready", "Available")
    if model_status == "failed-test":
        return Progress("declined", "Test print failed")
    if model_status == "qualified":
        return Progress("printing", "Getting ready")
    return Progress("printing", "Being tested")
