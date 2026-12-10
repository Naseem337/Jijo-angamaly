"""Per-person packages (Kanthalloor): packages with a duration (1 Night / 2 Days, 2 Nights / 3 Days), an itinerary, food
and inclusions, and stay types (A-Frame, Tent). Everything is configured in the dashboard and stored on the property
(Property.packages): content, the per-person rate for each package and stay (the rate already includes the stay), each
stay's inventory and occupancy, and the BBQ rate and limit. Nothing here is a business value: a missing value stops the
booking (PackageError) instead of falling back to a default.

Pricing: total = configured per-person rate x adults, plus the optional BBQ (kg x configured rate, only when the guest asks).
Advance = the property's advance percentage of the total, rounded as the room pricing rounds it. No tax is added.
Nothing here talks to WhatsApp or the database.
"""

from __future__ import annotations

import copy
import re
import secrets
from datetime import date
from typing import Any

# Technical bound on the number of nights a package can cover (a validation limit, not a business rule). The owner
# chooses the durations they sell in the dashboard; each duration can be used by one package at a time.
MAX_NIGHTS = 30
FIELD_TYPES = ("text", "number", "price", "image", "document")


class PackageError(ValueError):
    """Configuration or capacity that stops a package booking. The text is for the team; the guest is never given a guess."""


def new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(3)}"


def empty_doc() -> dict[str, Any]:
    return {"packages": [], "stays": [], "sections": [], "bbq": {}, "common_text": "", "common_photos": [], "jeep": {}}


def doc_of(prop: Any) -> dict[str, Any]:
    """A copy of the property's package content (lists in display order). Missing keys are empty."""
    raw = prop.packages or {}
    doc = empty_doc()
    for key in ("packages", "stays", "sections"):
        doc[key] = [dict(x) for x in (raw.get(key) or []) if isinstance(x, dict)]
    doc["bbq"] = dict(raw.get("bbq") or {})
    doc["common_text"] = str(raw.get("common_text") or "")  # the food menu and BBQ block, the owner's own words
    doc["common_photos"] = [dict(p) for p in (raw.get("common_photos") or []) if isinstance(p, dict)]
    doc["jeep"] = dict(raw.get("jeep") or {})
    return doc


def _text(form: Any, key: str, limit: int = 400) -> str:
    return str(form.get(key, "") or "").strip()[:limit]


def _lines(form: Any, key: str, limit: int = 20) -> list[str]:
    return [s.strip()[:300] for s in str(form.get(key, "") or "").splitlines() if s.strip()][:limit]


def _opt(form: Any, key: str, lo: int = 0, hi: int = 1_000_000) -> int | None:
    """A whole number from the form, or None when the owner left it blank (= not configured)."""
    raw = str(form.get(key, "") or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{key.replace('_', ' ')} must be a whole number.") from None
    if not lo <= value <= hi:
        raise ValueError(f"{key.replace('_', ' ')} must be between {lo} and {hi}.")
    return value


def _whole(form: Any, key: str, lo: int = 0, hi: int = 1_000_000) -> int:
    """Only for move steps (order changes, no business value): blank means no move."""
    value = _opt(form, key, lo, hi)
    return 0 if value is None else value


def _required(form: Any, key: str, lo: int = 0, hi: int = 1_000_000) -> int:
    """A whole number the owner must enter: blank or out of range is a validation error, never a silent 0."""
    value = _opt(form, key, lo, hi)
    if value is None:
        raise ValueError(f"{key.replace('_', ' ')} is required.")
    return value


def _find(items: list[dict[str, Any]], item_id: str) -> dict[str, Any]:
    for item in items:
        if item["id"] == item_id:
            return item
    raise ValueError("That item no longer exists. Reload the page and try again.")


def _move(items: list[dict[str, Any]], item_id: str, step: int) -> None:
    i = next((n for n, x in enumerate(items) if x["id"] == item_id), None)
    if i is None:
        raise ValueError("That item no longer exists. Reload the page and try again.")
    j = i + (1 if step > 0 else -1)
    if 0 <= j < len(items):
        items[i], items[j] = items[j], items[i]


def _move_by_ref(photos: list[dict[str, str]], ref: str, step: int) -> None:
    i = next((n for n, p in enumerate(photos) if p["ref"] == ref), None)
    j = (i or 0) + (1 if step > 0 else -1)
    if i is not None and 0 <= j < len(photos):
        photos[i], photos[j] = photos[j], photos[i]


def _new_package(name: str, nights: int) -> dict[str, Any]:
    return {"id": new_id("PK"), "name": name, "nights": nights, "description": "", "rates": {}, "enabled": False,
            "advance_pct": None, "food": "", "inclusions": [], "exclusions": [], "conditions": [], "itinerary": [],
            "photos": []}


def _new_stay(name: str) -> dict[str, Any]:
    return {"id": new_id("ST"), "name": name, "kind": "", "description": "", "enabled": False, "units": None,
            "min_adults": None, "max_adults": None, "max_children": None, "amenities": [], "inclusions": [],
            "conditions": [], "photos": []}


def _new_section(title: str) -> dict[str, Any]:
    return {"id": new_id("SC"), "title": title, "enabled": True, "fields": []}


def _photo_list(item: dict[str, Any]) -> list[dict[str, str]]:
    return item.setdefault("photos", [])


def apply(doc: dict[str, Any], action: str, form: Any, ref: str = "") -> str:
    """Apply one owner action to the doc (in place). Returns a short message; raises ValueError with the reason."""
    packages, stays, sections = doc["packages"], doc["stays"], doc["sections"]
    if action == "pkg_add":
        name = _text(form, "name", 80)
        if not name:
            raise ValueError("A package needs a name.")
        nights = _required(form, "nights", 1, MAX_NIGHTS)
        packages.append(_new_package(name, nights))
        return "Package added. It stays off until it is complete and switched on."
    if action == "pkg_save":
        pkg = _find(packages, _text(form, "id"))
        name = _text(form, "name", 80)
        if not name:
            raise ValueError("A package needs a name.")
        rates: dict[str, int] = {}
        for stay in stays:  # one per-person rate per stay type; blank = not sold with that stay
            rate = _opt(form, f"rate_{stay['id']}", 0, 10_000_000)
            if rate:
                rates[stay["id"]] = rate
        # The package's own advance % (no fallback to the property's): blank = not set, which blocks its payment links
        pkg.update(name=name, nights=_required(form, "nights", 1, MAX_NIGHTS), description=_text(form, "description", 2000),
                   rates=rates, advance_pct=_opt(form, "advance_pct", 1, 100),
                   food=_text(form, "food", 1000), inclusions=_lines(form, "inclusions"),
                   exclusions=_lines(form, "exclusions"), conditions=_lines(form, "conditions"),
                   enabled=str(form.get("enabled")) == "on")
        return "Package saved."
    if action == "pkg_copy":
        src = _find(packages, _text(form, "id"))
        copy = {**src, "id": new_id("PK"), "name": f"{src['name']} (copy)", "enabled": False, "rates": dict(src["rates"]),
                "itinerary": [{**d, "id": new_id("DY"), "items": [{**i, "id": new_id("IT")} for i in d["items"]]}
                              for d in src["itinerary"]],
                "photos": [dict(p) for p in src["photos"]], "inclusions": list(src["inclusions"]),
                "exclusions": list(src["exclusions"]), "conditions": list(src["conditions"])}
        packages.insert(packages.index(src) + 1, copy)
        return "Package copied (off until it is switched on)."
    if action == "pkg_delete":
        doc["packages"] = [p for p in packages if p["id"] != _text(form, "id")]
        return "Package deleted."
    if action == "pkg_move":
        _move(packages, _text(form, "id"), _whole(form, "step", -1, 1))
        return "Order changed."
    if action == "day_add":
        pkg = _find(packages, _text(form, "pkg"))
        pkg["itinerary"].append({"id": new_id("DY"), "title": _text(form, "title", 120) or f"Day {len(pkg['itinerary']) + 1}",
                                 "items": []})
        return "Day added."
    if action in ("day_save", "day_delete", "day_move", "item_add", "item_save", "item_delete", "item_move"):
        pkg = _find(packages, _text(form, "pkg"))
        day = _find(pkg["itinerary"], _text(form, "day"))
        if action == "day_save":
            day["title"] = _text(form, "title", 120) or day["title"]
        elif action == "day_delete":
            pkg["itinerary"] = [d for d in pkg["itinerary"] if d["id"] != day["id"]]
        elif action == "day_move":
            _move(pkg["itinerary"], day["id"], _whole(form, "step", -1, 1))
        elif action == "item_add":
            name = _text(form, "name", 120)
            if not name:
                raise ValueError("An activity needs a name.")
            day["items"].append({"id": new_id("IT"), "name": name, "description": _text(form, "description", 600)})
        else:
            item = _find(day["items"], _text(form, "item"))
            if action == "item_save":
                item.update(name=_text(form, "name", 120) or item["name"], description=_text(form, "description", 600))
            elif action == "item_delete":
                day["items"] = [i for i in day["items"] if i["id"] != item["id"]]
            else:
                _move(day["items"], item["id"], _whole(form, "step", -1, 1))
        return "Itinerary updated."
    if action == "stay_add":
        name = _text(form, "name", 80)
        if not name:
            raise ValueError("A stay type needs a name.")
        stays.append(_new_stay(name))
        return "Stay type added. It stays off until its inventory and occupancy are set and it is switched on."
    if action == "stay_save":
        stay = _find(stays, _text(form, "id"))
        name = _text(form, "name", 80)
        if not name:
            raise ValueError("A stay type needs a name.")
        units = _opt(form, "units", 0, 10_000)
        lo, hi = _opt(form, "min_adults", 1, 100), _opt(form, "max_adults", 1, 100)
        if lo is not None and hi is not None and hi < lo:
            raise ValueError("Maximum adults per unit cannot be less than the minimum.")
        kind = _text(form, "kind", 40)  # the owner's own wording (A-Frame, Tent, Cottage, ... any name): never a fixed list
        stay.update(name=name, kind=kind, description=_text(form, "description", 2000), units=units, min_adults=lo,
                    max_adults=hi, max_children=_opt(form, "max_children", 0, 100), amenities=_lines(form, "amenities"),
                    inclusions=_lines(form, "inclusions"), conditions=_lines(form, "conditions"),
                    enabled=str(form.get("enabled")) == "on")
        return "Stay type saved."
    if action == "stay_delete":
        doc["stays"] = [s for s in stays if s["id"] != _text(form, "id")]
        return "Stay type deleted."
    if action == "stay_move":
        _move(stays, _text(form, "id"), _whole(form, "step", -1, 1))
        return "Order changed."
    if action == "bbq_save":
        rate = _opt(form, "rate_per_kg", 1, 10_000_000)
        limit = _opt(form, "max_kg", 1, 1000)
        if (rate is None) != (limit is None):  # BBQ needs both, or neither (= switched off); half a setting is an error
            raise ValueError("Enter both the price per kg and the most kg, or leave both empty to switch BBQ off.")
        doc["bbq"] = {"rate_per_kg": rate, "max_kg": limit}
        return "BBQ settings saved."
    if action in ("photo_add", "photo_save", "photo_delete", "photo_move", "photo_replace"):
        owner = _find(packages if _text(form, "target") == "pkg" else stays, _text(form, "id"))
        photos = _photo_list(owner)
        if action == "photo_add":
            if not ref:
                raise ValueError("Choose a photo to upload.")
            photos.append({"ref": ref, "caption": _text(form, "caption", 200)})
            return "Photo added."
        photo_ref = _text(form, "ref")
        if photo_ref not in [p["ref"] for p in photos]:
            raise ValueError("That photo no longer exists. Reload the page and try again.")
        if action == "photo_replace":  # new image, same place in the order and the same caption
            if not ref:
                raise ValueError("Choose the replacement photo.")
            slot = next(p for p in photos if p["ref"] == photo_ref)
            slot["ref"] = ref
            return "Photo replaced."
        if action == "photo_save":
            next(p for p in photos if p["ref"] == photo_ref)["caption"] = _text(form, "caption", 200)
            return "Caption saved."
        if action == "photo_delete":
            owner["photos"] = [p for p in photos if p["ref"] != photo_ref]
            return "Photo removed."
        _move_by_ref(photos, photo_ref, _whole(form, "step", -1, 1))
        return "Photo order changed."
    if action == "sec_add":
        title = _text(form, "title", 80)
        if not title:
            raise ValueError("A section needs a title.")
        sections.append(_new_section(title))
        return "Section added."
    if action == "sec_save":
        sec = _find(sections, _text(form, "id"))
        sec.update(title=_text(form, "title", 80) or sec["title"], enabled=str(form.get("enabled")) == "on")
        return "Section saved."
    if action == "sec_delete":
        doc["sections"] = [s for s in sections if s["id"] != _text(form, "id")]
        return "Section deleted."
    if action == "sec_move":
        _move(sections, _text(form, "id"), _whole(form, "step", -1, 1))
        return "Order changed."
    if action in ("field_add", "field_save", "field_delete", "field_move"):
        sec = _find(sections, _text(form, "sec"))
        fields = sec["fields"]
        if action == "field_add":
            label = _text(form, "label", 80)
            kind = _text(form, "type", 20)
            if not label:
                raise ValueError("A field needs a label.")
            if kind not in FIELD_TYPES:
                raise ValueError("The field type must be text, number, price, image or document.")
            fields.append({"id": new_id("FD"), "label": label, "type": kind, "value": "", "description": "", "enabled": True})
            return "Field added."
        item = _find(fields, _text(form, "field"))
        if action == "field_save":
            kind = _text(form, "type", 20) or item["type"]
            if kind not in FIELD_TYPES:
                raise ValueError("The field type must be text, number, price, image or document.")
            item.update(label=_text(form, "label", 80) or item["label"], type=kind, description=_text(form, "description", 600),
                        enabled=str(form.get("enabled")) == "on")
            if kind in ("number", "price"):
                item["value"] = _required(form, "value", 0, 10_000_000)
            elif kind == "image" and ref:
                item["value"] = ref
            elif kind != "image":
                item["value"] = _text(form, "value", 2000)
            return "Field saved."
        if action == "field_delete":
            sec["fields"] = [f for f in fields if f["id"] != item["id"]]
            return "Field deleted."
        _move(fields, item["id"], _whole(form, "step", -1, 1))
        return "Order changed."
    raise ValueError("Unknown action.")


def photo_refs_of(item: dict[str, Any]) -> list[str]:
    """Every photo the owner saved for this package or stay, in the dashboard's order (no cap: all of them are sent)."""
    return [p["ref"] for p in item.get("photos", [])]


def all_refs(obj: Any) -> set[str]:
    """Every uploaded photo reference anywhere in the content (so a removed one's file can be deleted)."""
    if isinstance(obj, str):
        return {obj} if obj.startswith("/resort/media/") else set()
    if isinstance(obj, dict):
        return set().union(*(all_refs(v) for v in obj.values())) if obj else set()
    if isinstance(obj, list):
        return set().union(*(all_refs(v) for v in obj)) if obj else set()
    return set()


# ----------------------------------------------------------------------------- publishing checks

def _capacity_problem(stay: dict[str, Any]) -> str | None:
    units, lo, hi = stay.get("units"), stay.get("min_adults"), stay.get("max_adults")
    if not (isinstance(units, int) and units >= 0 and isinstance(lo, int) and lo >= 1 and isinstance(hi, int) and hi >= lo):
        return f"stay '{stay['name']}': set the units and the minimum and maximum adults per unit"
    return None


def problems_of(doc: dict[str, Any]) -> list[tuple[str, str]]:
    """(item id, problem) for every enabled item that is not complete. Disabled items are never checked."""
    out: list[tuple[str, str]] = []
    seen: dict[int, str] = {}
    for stay in doc["stays"]:
        if stay["enabled"]:
            if (problem := _capacity_problem(stay)):
                out.append((stay["id"], problem))
    for pkg in doc["packages"]:
        if not pkg["enabled"]:
            continue
        label = f"package '{pkg['name']}'"
        if not _pct_ok(pkg.get("advance_pct")):
            out.append((pkg["id"], f"{label}: the advance percentage (1 to 100) is not set"))
        if not (isinstance(pkg["nights"], int) and 1 <= pkg["nights"] <= MAX_NIGHTS):
            out.append((pkg["id"], f"{label}: the number of nights must be from 1 to {MAX_NIGHTS}"))
        elif pkg["nights"] in seen:
            out.append((pkg["id"], f"{label}: '{seen[pkg['nights']]}' already has {pkg['nights']} night(s)"))
        else:
            seen[pkg["nights"]] = pkg["name"]
        for stay in enabled_stays(doc):
            if not _positive(pkg["rates"].get(stay["id"])):
                out.append((pkg["id"], f"{label}: the rate per person for {stay['name']} is missing"))
        if not pkg["description"]:
            out.append((pkg["id"], f"{label}: the description is missing"))
        if not pkg["itinerary"] or not any(d["items"] for d in pkg["itinerary"]):
            out.append((pkg["id"], f"{label}: add the itinerary (at least one day with an activity)"))
    return out


def _positive(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _pct_ok(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 100


# ----------------------------------------------------------------------------- lookup

def enabled_packages(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [p for p in doc["packages"] if p["enabled"]]


def package_for(doc: dict[str, Any], nights: int) -> dict[str, Any] | None:
    return next((p for p in enabled_packages(doc) if p["nights"] == nights), None)


def nights_offered(doc: dict[str, Any]) -> list[int]:
    return sorted({p["nights"] for p in enabled_packages(doc)})


def enabled_stays(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for s in doc["stays"] if s["enabled"]]


def _loose(text: str) -> str:
    """Letters and digits only, lower case: 'a frame', 'A-Frame', 'aframe' all become 'aframe'."""
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def _loose_stay(text: str) -> str:
    """_loose, and the word 'stay' / 'type' dropped: 'tent stay' = 'Tent', 'a frame stay' = 'A-Frame' (live chat, 2026-12-08)."""
    words = [_loose(w) for w in text.casefold().replace("-", " ").split()]
    return "".join(w for w in words if w not in ("stay", "stays", "type"))


def stay_for(doc: dict[str, Any], key: str) -> dict[str, Any] | None:
    """The enabled stay type with this id or name. Case, spaces, dashes and the word 'stay' are ignored ('a frame stay' =
    'A-Frame')."""
    wanted = _loose_stay(key)
    if not wanted:
        return None
    return next((s for s in enabled_stays(doc)
                 if _loose_stay(s["id"]) == wanted or _loose_stay(s["name"]) == wanted), None)


# ----------------------------------------------------------------------------- capacity, allocation, price

def capacity(stay: dict[str, Any]) -> tuple[int, int, int]:
    """(units in stock, minimum adults per unit, maximum adults per unit), all set in the dashboard, else PackageError."""
    problem = _capacity_problem(stay)
    if problem:
        raise PackageError(problem)
    return stay["units"], stay["min_adults"], stay["max_adults"]


def allocate(adults: int, units_free: int, lo: int, hi: int) -> list[int]:
    """Adults per unit: the fewest units that hold the group, each within min and max, spread as evenly as possible.
    PackageError when the group cannot be placed in the units that are free."""
    if adults < 1:
        raise PackageError("no adults")
    k = -(-adults // hi)  # the fewest units that can hold them
    if k * lo > adults:
        raise PackageError(f"{adults} adult(s) cannot fill the units: each needs at least {lo}")
    if k > units_free:
        raise PackageError(f"needs {k} unit(s), {units_free} free")
    base, extra = divmod(adults, k)
    return [base + (1 if i < extra else 0) for i in range(k)]


def rate_for(pkg: dict[str, Any], stay: dict[str, Any]) -> int:
    rate = pkg["rates"].get(stay["id"])
    if not _positive(rate):
        raise PackageError(f"no rate set for {pkg['name']} with {stay['name']}")
    return rate


def bbq_offer(doc: dict[str, Any]) -> tuple[int, int] | None:
    """(rate per kg, the most kg) when both are set in the dashboard; None = BBQ is not offered."""
    bbq = doc.get("bbq") or {}
    rate, limit = bbq.get("rate_per_kg"), bbq.get("max_kg")
    return (rate, limit) if _positive(rate) and _positive(limit) else None


def quote(doc: dict[str, Any], prop: Any, pkg: dict[str, Any], stay: dict[str, Any], adults: int, bbq_kg: int = 0) -> dict[str, Any]:
    """The whole price, from the saved configuration. Raises PackageError when anything needed is missing or out of range.
    The advance % is the PACKAGE's own; the property's advance is never used for packages."""
    if prop.adult_min_age is None:  # the owner's adult age rule decides who is an adult: never guessed
        raise PackageError("the adult age limit is not set in the dashboard (Properties > edit > adults are persons above)")
    rate = rate_for(pkg, stay)
    units, lo, hi = capacity(stay)
    unit_count = len(allocate(adults, units, lo, hi))  # the group must fit the stock at all (the real check is made when holding)
    subtotal = rate * adults
    bbq_amount = 0
    bbq_rate = None
    if bbq_kg:
        offer = bbq_offer(doc)
        if offer is None:
            raise PackageError("BBQ is requested but its rate or limit is not configured")
        bbq_rate, limit = offer
        if bbq_kg > limit:
            raise PackageError(f"BBQ is limited to {limit} kg")
        bbq_amount = bbq_kg * bbq_rate
    total = subtotal + bbq_amount
    if not _pct_ok(pkg.get("advance_pct")):
        raise PackageError(f"the advance percentage for {pkg['name']} has not been saved in the dashboard")
    pct = pkg["advance_pct"]
    advance = round(total * pct / 100)
    return {"rate_pp": rate, "adults": adults, "unit_count": unit_count, "subtotal": subtotal, "bbq_kg": bbq_kg,
            "bbq_rate": bbq_rate, "bbq_amount": bbq_amount, "total": total, "advance_pct": pct, "advance": advance,
            "balance": total - advance}


def unit_line(stay_name: str, units: int) -> str:
    """'1 Tent', '3 Tents', '2 A-Frame'. The units come from allocate (the adults), never from the guest's words.
    The owner's stay names are 'Tent' and 'A-Frame'; the A-Frame name is not pluralised."""
    if stay_name.lower().startswith("tent"):
        return f"{units} {'Tent' if units == 1 else 'Tents'}"
    return f"{units} {stay_name}"


# ----------------------------------------------------------------------------- guest text

def _days(n: int) -> str:
    return f"{n} {'Night' if n == 1 else 'Nights'} / {n + 1} Days"


def _title(pkg: dict[str, Any]) -> str:
    """The package's heading: its name, with the duration added only when the owner's name does not already say it
    (e.g. 'Kanthalloor 2 Nights / 3 Days' must not become '... (2 Nights / 3 Days)')."""
    name = str(pkg["name"])
    if re.search(r"\d+\s*(nights?|days?)\b", name, re.IGNORECASE):
        return f"*{name}*"
    return f"*{name}* ({_days(pkg['nights'])})"


def _block(lines: list[str], title: str, items: list[str]) -> None:
    if items:
        lines += ["", f"*{title}*"] + [f"- {x}" for x in items]


def package_text(pkg: dict[str, Any]) -> str:
    """What the guest reads about a package: description, itinerary, food and inclusions (the owner's own words)."""
    lines = [_title(pkg), "", pkg["description"]]
    if pkg["itinerary"]:
        lines += ["", "*Itinerary*"]
        for n, day in enumerate(pkg["itinerary"], 1):
            lines.append(f"Day {n}: {day['title']}")
            for item in day["items"]:
                lines.append(f"- {item['name']}" + (f": {item['description']}" if item["description"] else ""))
    if pkg["food"]:
        lines += ["", "*Food*", pkg["food"]]
    _block(lines, "Included", pkg["inclusions"])
    _block(lines, "Not included", pkg["exclusions"])
    _block(lines, "Conditions", pkg["conditions"])
    return "\n".join(lines)


_RATE_WORDS = re.compile(r"(?i)(package\s+rate|/\s*person|per\s+person)")


def strip_rate_lines(text: str) -> str:
    """The owner's header without its per-person rate lines (e.g. "<stay> - ₹<rate>/Person", "Package Rate - ₹<rate>/Person").
    A rate lives only in its own stored field (the stay's rate in the package), never in the package text. Every other
    line is kept as written. The Jeep line (₹ per jeep) is not a per-person rate and stays."""
    kept = [ln for ln in str(text or "").split("\n") if not (("₹" in ln or "Rs." in ln) and _RATE_WORDS.search(ln))]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


def header_text(pkg: dict[str, Any]) -> str:
    """Package header and inclusions block (flow step 6a): the owner's words as stored, no itinerary and no food, and no
    rate lines (the rates are sent by the price answer, from their own fields)."""
    lines = [_title(pkg), "", strip_rate_lines(pkg["description"])]
    _block(lines, "Included", pkg["inclusions"])
    _block(lines, "Not included", pkg["exclusions"])
    _block(lines, "Conditions", pkg["conditions"])
    return "\n".join(lines)


def itinerary_text(pkg: dict[str, Any]) -> str:
    """Itinerary block (flow step 6c): day headers exactly as typed ('DAY 1', 'Day - 2'), each activity on its own line,
    its description on the next line."""
    lines: list[str] = []
    for day in pkg["itinerary"]:
        if day["title"]:
            lines.append(day["title"])
        for item in day["items"]:
            lines.append(item["name"])
            if item["description"]:
                lines.append(f"  {item['description']}")
    return "\n".join(lines)


def stay_text(stay: dict[str, Any]) -> str:
    lines = [f"*{stay['name']}*", "", stay["description"]]
    _block(lines, "Amenities", stay.get("amenities") or [])
    _block(lines, "Included", stay["inclusions"])
    _block(lines, "Conditions", stay["conditions"])
    return "\n".join(lines)


def summary_text(pkg: dict[str, Any], stay: dict[str, Any], q: dict[str, Any], check_in: date, check_out: date,
                 adult_age: int) -> str:
    """The enquiry summary. Every amount comes from quote(); the AI never adds one."""
    lines = [
        "Following are the details of your enquiry,", "",
        f"Check in - {check_in:%d %b %Y}", f"Check out - {check_out:%d %b %Y}",
        f"Duration - {_days(pkg['nights'])}",
        f"{q['adults']} Adult{'s' if q['adults'] != 1 else ''} (above {adult_age} years)",
        f"Package - {pkg['name']}", f"Stay - {stay['name']}", unit_line(stay["name"], q["unit_count"]),
        f"Per person - {q['rate_pp']:,}", f"Package total - {q['subtotal']:,} ({q['adults']} x {q['rate_pp']:,})",
    ]
    if q["bbq_kg"]:
        lines.append(f"BBQ - {q['bbq_kg']} kg x {q['bbq_rate']:,}/kg = {q['bbq_amount']:,}")
    lines += [f"Total - {q['total']:,}", f"Advance ({q['advance_pct']}%) - {q['advance']:,}",
              f"Balance at check-in - {q['balance']:,}", "",
              "Please reply to confirm, and we will send the payment link."]
    return "\n".join(lines)


# ----------------------------------------------------------------------------- one Save All for the whole editor

_NESTED_KEY = re.compile(r"^([A-Za-z_]+)((?:\[[^\[\]]*\])+)$")


def parse_nested(pairs: list[tuple[str, str]]) -> dict[str, Any]:
    """Turns the editor's field names into a tree: pk[PK-1][itinerary] -> {"pk": {"PK-1": {"itinerary": "..."}}}.
    Names without brackets (csrf, base_version) are not part of the editor and are ignored here."""
    tree: dict[str, Any] = {}
    for key, value in pairs:
        match = _NESTED_KEY.match(key)
        if not match:
            continue
        path = [match.group(1)] + re.findall(r"\[([^\[\]]*)\]", match.group(2))
        node = tree
        for part in path[:-1]:
            node = node.setdefault(part, {})
        node[path[-1]] = value
    return tree


def _pos(row: dict[str, Any]) -> int:
    try:
        return int(row.get("pos", 0))
    except (TypeError, ValueError):
        return 0


def _rows(tree: Any) -> list[tuple[str, dict[str, Any]]]:
    """Rows in the order the owner left them (the position each row was given before saving)."""
    if not isinstance(tree, dict):
        return []
    return sorted(((k, v) for k, v in tree.items() if isinstance(v, dict)), key=lambda kv: _pos(kv[1]))


def _is_new(item_id: str) -> bool:
    return item_id.startswith("new-")


# The owner writes day headers as "Day 1", "DAY 1", "*Day - 2*": any case, optional asterisks (WhatsApp bold), optional dash.
_DAY_HEADER = re.compile(r"\*?day\s*-?\s*\d+\*?", re.IGNORECASE)


def _kept_id(old_ids: list[str], n: int, prefix: str) -> str:
    """The saved id at this position (so an unchanged itinerary keeps its ids), or a new one past the saved rows."""
    return old_ids[n] if n < len(old_ids) else new_id(prefix)


def _itinerary_days(text: Any, old_days: list[dict[str, Any]], label: str, errors: list[str]) -> list[dict[str, Any]]:
    """The package's whole itinerary, read from its one text box, top to bottom (order kept, blank lines ignored):
    - "Day N" on its own line starts a day; its title is kept exactly as typed.
    - "time – activity" is an activity. The whole line is kept as the name, so the agent reads the time.
    - A line with no " – " is an activity with no time.
    - A line starting with two spaces is the description of the activity above it."""
    old_day_ids = [d["id"] for d in old_days]
    old_item_ids = [i["id"] for d in old_days for i in d["items"]]
    days: list[dict[str, Any]] = []
    item_no = 0
    for raw in str(text or "").replace("\r\n", "\n").split("\n"):
        line = raw.strip()
        if not line:
            continue
        if raw.startswith("  "):
            if not days or not days[-1]["items"]:
                errors.append(f"{label}: a description line (two spaces at the start) must come under an activity.")
                continue
            item = days[-1]["items"][-1]
            item["description"] = f"{item['description']} {line}".strip()
            if len(item["description"]) > 600:
                errors.append(f"{label}: the description of '{item['name']}' is too long.")
            continue
        if _DAY_HEADER.fullmatch(line):
            if len(line) > 120:
                errors.append(f"{label}: the day title '{line[:30]}...' is too long.")
                continue
            days.append({"id": _kept_id(old_day_ids, len(days), "DY"), "title": line, "items": []})
            continue
        if not days:  # activities before any "Day N" line go in a day with no title
            days.append({"id": _kept_id(old_day_ids, 0, "DY"), "title": "", "items": []})
        if len(line) > 120:
            errors.append(f"{label}: the activity '{line[:30]}...' is too long.")
            continue
        days[-1]["items"].append({"id": _kept_id(old_item_ids, item_no, "IT"), "name": line, "description": ""})
        item_no += 1
    return days


def _check(errors: list[str], label: str, fn: Any) -> Any:
    try:
        return fn()
    except ValueError as exc:
        errors.append(f"{label}: {exc}")
        return None


def _photos_of(row: dict[str, Any], label: str, usable: Any, errors: list[str]) -> list[dict[str, str]]:
    """Photo rows in the order the owner left them. A photo must already be saved, or uploaded in this editor."""
    out: list[dict[str, str]] = []
    for _, prow in _rows(row.get("photos")):
        ref = _text(prow, "ref", 200)
        if not ref:
            continue
        if not usable(ref):
            errors.append(f"{label}: a photo is no longer available. Upload it again.")
            continue
        out.append({"ref": ref, "caption": _text(prow, "caption", 200)})
    return out


def _sections_of(tree: dict[str, Any], old: list[dict[str, Any]], ids: dict[str, str], usable: Any,
                 errors: list[str]) -> list[dict[str, Any]]:
    """Custom sections and their fields, in the order the owner left them. Values are checked like every other field."""
    old_by_id = {s["id"]: s for s in old}
    out: list[dict[str, Any]] = []
    for key, srow in _rows(tree.get("sec")):
        if _is_new(key):
            sec = _new_section("")
            sec["id"] = new_id("SC")
            ids[key] = sec["id"]
        elif key in old_by_id:
            sec = copy.deepcopy(old_by_id[key])
        else:
            errors.append("A section no longer exists. Reload the page and try again.")
            continue
        title = _text(srow, "title", 80)
        if not title:
            errors.append("A section needs a title.")
        label = title or "Section"
        old_fields = {f["id"]: f for f in sec.get("fields", [])}
        fields: list[dict[str, Any]] = []
        for fkey, frow in _rows(srow.get("fields")):
            if _is_new(fkey):
                field_id = new_id("FD")
                ids[fkey] = field_id
                base_type = "text"
            elif fkey in old_fields:
                field_id = fkey
                base_type = old_fields[fkey].get("type", "text")
            else:
                errors.append(f"{label}: a field no longer exists. Reload the page and try again.")
                continue
            flabel = _text(frow, "label", 80)
            if not flabel:
                errors.append(f"{label}: a field needs a label.")
            kind = _text(frow, "type", 20) or base_type
            if kind not in FIELD_TYPES:
                errors.append(f"{label}: the field type must be text, number, price, image or document.")
            if kind in ("number", "price"):
                value = _check(errors, f"{label}: {flabel or 'field'}", lambda: _required(frow, "value", 0, 10_000_000))
                value = 0 if value is None else value
            elif kind == "image":
                value = _text(frow, "value", 200)
                if value and not usable(value):
                    errors.append(f"{label}: the image for '{flabel}' is no longer available. Upload it again.")
            else:
                value = _text(frow, "value", 2000)
            fields.append({"id": field_id, "label": flabel, "type": kind, "value": value,
                           "description": _text(frow, "description", 600), "enabled": frow.get("enabled") == "on"})
        sec.update(title=title, enabled=srow.get("enabled") == "on", fields=fields)
        out.append(sec)
    return out


def apply_all(doc: dict[str, Any], tree: dict[str, Any], usable_ref: Any = None) -> tuple[dict[str, Any], dict[str, str], list[str]]:
    """Builds the complete new package content from the editor's state. Returns (new doc, ids given to new rows, errors).
    Nothing is changed in `doc`. Rows missing from the tree are removed. `usable_ref(ref)` tells whether a photo uploaded
    in this editor exists; photos already saved are always usable. If there are any errors the caller must not save."""
    errors: list[str] = []
    ids: dict[str, str] = {}
    old_refs = all_refs(doc)

    def usable(ref: str) -> bool:
        return ref in old_refs or bool(usable_ref and usable_ref(ref))

    old_stays = {s["id"]: s for s in doc["stays"]}
    new_stays: list[dict[str, Any]] = []
    for key, row in _rows(tree.get("st")):
        if _is_new(key):
            stay = _new_stay("")
            stay["id"] = ids[key] = new_id("ST")
        elif key in old_stays:
            stay = copy.deepcopy(old_stays[key])
        else:
            errors.append("A stay type no longer exists. Reload the page and try again.")
            continue
        name = _text(row, "name", 80)
        if not name:
            errors.append("A stay type needs a name.")
        lo, hi = _check(errors, f"{name or 'Stay type'}: minimum adults", lambda: _opt(row, "min_adults", 1, 100)), \
            _check(errors, f"{name or 'Stay type'}: maximum adults", lambda: _opt(row, "max_adults", 1, 100))
        if lo is not None and hi is not None and hi < lo:
            errors.append(f"{name or 'Stay type'}: maximum adults cannot be less than the minimum.")
        stay.update(name=name, kind=_text(row, "kind", 40), description=_text(row, "description", 2000),
                    units=_check(errors, f"{name or 'Stay type'}: units", lambda: _opt(row, "units", 0, 10_000)),
                    min_adults=lo, max_adults=hi,
                    max_children=_check(errors, f"{name or 'Stay type'}: maximum children",
                                        lambda: _opt(row, "max_children", 0, 100)),
                    # the editor does not send these lines: kept as saved when they are not in the request
                    amenities=_lines(row, "amenities") if "amenities" in row else stay.get("amenities", []),
                    inclusions=_lines(row, "inclusions") if "inclusions" in row else stay.get("inclusions", []),
                    conditions=_lines(row, "conditions") if "conditions" in row else stay.get("conditions", []),
                    enabled=row.get("enabled") == "on")
        # The editor always sends "photos_listed" with its photo rows. A request without it keeps the saved photos.
        stay["photos"] = _photos_of(row, name or "Stay type", usable, errors) if "photos_listed" in row else stay.get("photos", [])
        new_stays.append(stay)
    stay_ids = {s["id"] for s in new_stays}

    old_pk = {p["id"]: p for p in doc["packages"]}
    new_pk: list[dict[str, Any]] = []
    for key, row in _rows(tree.get("pk")):
        if _is_new(key):
            pkg = _new_package("", 1)
            pkg["id"] = ids[key] = new_id("PK")
        elif key in old_pk:
            pkg = copy.deepcopy(old_pk[key])
        else:
            errors.append("A package no longer exists. Reload the page and try again.")
            continue
        name = _text(row, "name", 80)
        if not name:
            errors.append("A package needs a name.")
        label = name or "Package"
        rates: dict[str, int] = {}
        raw_rates = row.get("rate") if isinstance(row.get("rate"), dict) else {}
        for stay_key, value in raw_rates.items():
            stay_id = ids.get(stay_key, stay_key)
            if stay_id not in stay_ids:
                continue  # a rate for a stay type that was removed is dropped with it
            rate = _check(errors, f"{label}: rate for stay type", lambda: _opt({"v": value}, "v", 0, 10_000_000))
            if rate:
                rates[stay_id] = rate
        itinerary = _itinerary_days(row.get("itinerary"), pkg.get("itinerary", []), label, errors)
        pkg.update(name=name, rates=rates, itinerary=itinerary,
                   nights=_check(errors, f"{label}: nights", lambda: _required(row, "nights", 1, MAX_NIGHTS)),
                   advance_pct=_check(errors, f"{label}: advance", lambda: _opt(row, "advance_pct", 1, 100)),
                   description=strip_rate_lines(_text(row, "description", 2000)),
                   food=_text(row, "food", 1000) if "food" in row else pkg.get("food", ""),
                   inclusions=_lines(row, "inclusions") if "inclusions" in row else pkg.get("inclusions", []),
                   exclusions=_lines(row, "exclusions") if "exclusions" in row else pkg.get("exclusions", []),
                   conditions=_lines(row, "conditions") if "conditions" in row else pkg.get("conditions", []),
                   enabled=row.get("enabled") == "on")
        pkg["photos"] = _photos_of(row, label, usable, errors) if "photos_listed" in row else pkg.get("photos", [])
        new_pk.append(pkg)

    # BBQ, the food and BBQ text, the Jeep add-on and custom sections are not in the package editor's form. Whatever the
    # form does not send is KEPT as saved (2026-12-10: Save All used to erase them, so the AI lost the owner's BBQ and food).
    if isinstance(tree.get("bbq"), dict):
        bbq_row = tree["bbq"]
        rate = _check(errors, "BBQ rate", lambda: _opt(bbq_row, "rate_per_kg", 1, 10_000_000))
        limit = _check(errors, "BBQ limit", lambda: _opt(bbq_row, "max_kg", 1, 1000))
        if (rate is None) != (limit is None) and not errors:
            errors.append("BBQ: enter both the price per kg and the most kg, or leave both empty to switch BBQ off.")
    else:
        kept_bbq = doc.get("bbq") or {}
        rate, limit = kept_bbq.get("rate_per_kg"), kept_bbq.get("max_kg")
    jeep = dict(doc.get("jeep") or {})
    common_row = tree.get("common") if isinstance(tree.get("common"), dict) else {}
    common_text = str(doc.get("common_text") or "")
    common_photos = (_photos_of(common_row, "Common photos", usable, errors) if "photos_listed" in common_row
                     else doc.get("common_photos", []))
    new_secs = [dict(x) for x in doc.get("sections") or [] if isinstance(x, dict)]
    new_doc = {"packages": new_pk, "stays": new_stays, "sections": new_secs,
               "bbq": {"rate_per_kg": rate, "max_kg": limit} if rate and limit else {},
               "common_text": common_text, "common_photos": common_photos, "jeep": jeep}
    if not errors:
        errors.extend(msg for _, msg in problems_of(new_doc))  # an enabled item must be complete (same rule as before)
    return new_doc, ids, errors
