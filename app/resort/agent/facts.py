"""FACTS for the agent's cached prompt: ALL descriptive dashboard text for every resort (2026-11-27).

Live bug: "is breakfast included?" got a handoff although the property glimpse (Property.intro) said there is no
restaurant and food can be ordered via Swiggy / Zomato to the gate; the old bot's FACTS left the glimpse out.
Every free-text field is here now: description, glimpse, highlights, address / area, stay info (house rules,
caretaker, Wi-Fi), meal plan, policies, cancellation refund table, check-in / out, early check-in, extra bed, and each
room type's description and amenities. Sentences that state a rupee amount (or the glimpse's {price} slot) are dropped:
amounts come only from the tools. Changes only when the dashboard changes, so it stays in the cached part.
"""

from __future__ import annotations

import re
from typing import Any

from app.resort import availability as av
from app.resort import packages
from app.resort.chat import display_phone
from app.resort.models import PER_PERSON

_SLOT = re.compile(r"\{[a-z_]+\}")


def _clean(bot: Any, text: str) -> str:
    """Dashboard text without placeholders, {price}-slot sentences or sentences that state a rupee amount."""
    if not text or "PLACEHOLDER" in text:
        return ""
    lines = []
    for line in text.split("\n"):
        parts = [s for s in re.split(r"(?<=[.!?])\s+", line) if s.strip() and not _SLOT.search(s)]
        lines.append(" ".join(parts))
    return " ".join(x.strip() for x in bot._no_amounts("\n".join(lines)).split("\n") if x.strip())


def _cancel_text(policy: list[dict]) -> str:
    rows = sorted(policy or [], key=lambda r: -int(r.get("days_before", 0)))
    parts = []
    for r in rows:
        refund = 100 - int(r.get("retention_pct", 0))
        days = int(r.get("days_before", 0))
        when = f"{days}+ days before check-in" if days else "less than that / no-show"
        parts.append(f"{when}: {refund}% of the amount paid refunded")
    return "; ".join(parts)


def _rooms(bot: Any, p: Any) -> list[str]:
    out = []
    for rt in bot.repo.list_room_types(p.id):
        if not av.usable_capacity(rt):
            out.append(f"  ROOM TYPE '{rt.name}': capacity not saved in the dashboard; not offered to guests")
            continue
        line = (f"  ROOM TYPE '{rt.name}': {rt.units} room(s), max {av.room_cap(rt)} adults and {rt.max_children} "
                f"child(ren) per room")
        if rt.room_list:
            line += f", room numbers {', '.join(rt.room_list)} (only to understand a guest who names one; never tell them)"
        line += "."
        if desc := _clean(bot, rt.description):
            line += f" About: {desc}"
        if amen := _clean(bot, rt.amenities):
            line += f" Amenities: {amen}"
        out.append(line)
    return out


def _package_knowledge(bot: Any, p: Any) -> list[str]:
    """Per-person resorts (Kanthalloor): the owner's own description and itinerary of every ON package and stay, so the
    agent can answer from them. Amounts in the owner's text are stripped; the only prices are the stored RATE lines."""
    if p.pricing != PER_PERSON or not p.packages:
        return []
    doc = packages.doc_of(p)
    out = ["  PACKAGE KNOWLEDGE (owner's own text; read it before answering any question about a package, a stay, the "
           "itinerary, timings or what a day has; answer in the guest's language, quoting times and names exactly):"]
    for stay in packages.enabled_stays(doc):
        if stay.get("units") and stay.get("min_adults") and stay.get("max_adults"):
            cap = f"{stay['units']} unit(s), each holding {stay['min_adults']} to {stay['max_adults']} adults"
        else:
            cap = "capacity not saved"
        desc = _clean(bot, stay.get("description", ""))
        out.append(f"  STAY '{stay['name']}' ({cap})" + (f": {desc}" if desc else ""))
        for label, key in (("Amenities", "amenities"), ("Included", "inclusions"), ("Conditions", "conditions")):
            items = [_clean(bot, str(x)) for x in stay.get(key) or [] if str(x).strip()]
            if items := [x for x in items if x]:
                out.append(f"  STAY '{stay['name']}' {label.lower()}: " + "; ".join(items))
    for pkg in packages.enabled_packages(doc):  # the stored per-person rates: the only prices the AI may state
        for stay in packages.enabled_stays(doc):
            if rate := pkg["rates"].get(stay["id"]):
                out.append(f"  RATE: {stay['name']} in '{pkg['name']}' = ₹{rate:,} per person")
    for pkg in packages.enabled_packages(doc):
        out.append(f"  PACKAGE '{pkg['name']}' ({pkg['nights']} night(s) / {pkg['nights'] + 1} days):")
        if desc := _clean(bot, pkg.get("description", "")):
            out.append(f"    About: {desc}")
        for label, key in (("Food", "food"), ("Included", "inclusions"), ("Not included", "exclusions"),
                           ("Conditions", "conditions")):
            value = pkg.get(key)
            items = value if isinstance(value, list) else [value or ""]
            if text := "; ".join(x for x in (_clean(bot, str(i)) for i in items if str(i).strip()) if x):
                out.append(f"    {label}: {text}")
        for day in pkg.get("itinerary", []):
            title = day.get("title") or "Activities"
            out.append(f"    {title}:")
            for item in day.get("items", []):
                line = f"      - {_clean(bot, item['name'])}"
                if extra := _clean(bot, item.get("description", "")):
                    line += f" ({extra})"
                out.append(line)
    offer = packages.bbq_offer(doc)
    out.append("  BBQ: " + (f"offered at ₹{offer[0]:,} per kg, up to {offer[1]} kg, charged on top of the package" if offer
                            else "not offered"))
    if text := _clean(bot, doc.get("common_text", "")):
        out.append(f"  FOOD AND BBQ (owner's text): {text}")
    jeep = doc.get("jeep") or {}
    if jeep.get("enabled"):
        out.append("  JEEP SAFARI: offered (its price and capacity from get_add_ons)")
    for sec in doc.get("sections") or []:
        if not sec.get("enabled"):
            continue
        items = [f"{f['label']}: {_clean(bot, str(f['value']))}" for f in sec.get("fields") or []
                 if f.get("enabled") and f.get("value")]
        if items:
            out.append(f"  SECTION '{sec['title']}': " + "; ".join(items))
    return out if len(out) > 1 else []


def build_facts(bot: Any) -> str:
    out = bot._closed_facts()
    for p in bot._places():
        numbers = ", ".join(display_phone(n) for n in p.contact_numbers) or "not set"
        out.append(f"PLACE '{bot._place_label(p)}' (property name {p.name})")
        if area := ", ".join(x for x in (p.address, p.city) if x):
            out.append(f"  Address / area: {area}")
        if p.map_url:
            out.append(f"  Location (Google Maps link, send it when the guest asks where it is): {p.map_url}")
        for label, text in (("About", p.description), ("Property description (glimpse)", p.intro)):
            if t := _clean(bot, text):
                out.append(f"  {label}: {t}")
        if good := [h for h in (_clean(bot, h) for h in p.highlights) if h]:
            out.append(f"  Good points: {'; '.join(good)}")
        if meal := _clean(bot, p.meal_plan):
            out.append(f"  Food (owner's code word, never say it to the guest; tell them in plain words): {meal}")
        if info := _clean(bot, p.stay_info):
            out.append(f"  Stay info / house rules: {info}")
        if pol := _clean(bot, p.policies):
            out.append(f"  Policies: {pol}")
        if cancel := _cancel_text(p.cancel_policy):
            out.append(f"  Cancellation refund: {cancel}")
        out.append(f"  Adults: persons above {p.adult_min_age} years (the owner's age rule; children are not asked or counted)"
                   if p.adult_min_age is not None else "  Adults: the age rule is not saved yet (packages cannot be booked)")
        out.append(f"  Check-in {p.checkin_time}, check-out {p.checkout_time}. To confirm a booking the guest pays "
                   "an advance online now; the rest is paid at the property. (The advance amount comes only from the tools.)")
        if p.extra_bed_rate:
            out.append("  Extra bed: available (its cost comes only from the tools).")
        if p.early_checkin_time and p.early_checkin_rate:
            out.append(f"  Early check-in (only if asked): from {bot._short_time(p.early_checkin_time)}; the "
                       "charge comes only from prepare_booking / create_booking.")
        out.append(f"  Team's phone/WhatsApp numbers: {numbers}")
        if entries := [a for a in (p.owner_answers or []) if a.get("topic") and a.get("text")]:
            out.append("  OWNER KNOWLEDGE (the owner's own answers for this property, 2026-12-10). A guest's question on one "
                       "of these topics, in any language → owner_answer(topic) sends the text word for word. Any other question "
                       "on these subjects → answer in plain words from the text:")
            for a in entries:
                text = _clean(bot, a["text"]) or "(see owner_answer)"
                out.append(f"    - '{a['topic']}' (also asked as: {a.get('examples') or a['topic']}): {text}")
        out += _rooms(bot, p)
        out += _package_knowledge(bot, p)
    return "\n".join(out)
