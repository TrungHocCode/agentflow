"""Deterministic business-report assembly from pricing pages; no model calls, no I/O.

Model output is untrusted: facts and role points are kept only when the page text or
the fact payload can anchor them by number and, for plans/features, by exact wording.
"""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, Field

from app.modules.competitive_intelligence.models import Contract

NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
CURRENCY = re.compile(r"[$€£¥₫₹₩]|\b(?:usd|eur|gbp|jpy|vnd|inr|aud|cad|chf|cny|sgd|đ)\b",
                      re.IGNORECASE)
FREE_PRICES = {"free", "custom", "contact us"}
MAX_PRICING_SOURCES = 8

ISO_CODE = re.compile(r"\b(?:usd|eur|gbp|jpy|vnd|inr|krw|aud|cad|chf|cny|sgd)\b", re.IGNORECASE)
PREFIXED_CURRENCY = re.compile(r"(?<![A-Za-z])(AU\$|A\$|CA\$|C\$|S\$)", re.IGNORECASE)
PREFIXED_CODES = {"AU$": "AUD", "A$": "AUD", "CA$": "CAD", "C$": "CAD", "S$": "SGD"}
SYMBOL_CODES = (("$", "USD"), ("€", "EUR"), ("£", "GBP"), ("¥", "JPY"),
                ("₫", "VND"), ("₹", "INR"), ("₩", "KRW"))
PRICE_RANGE = re.compile(r"\d\s*[-–—]\s*\d")
AMOUNT = re.compile(r"\d+(?:[.,]\d+)*")

# A baseline run compares nothing, so any claimed change is invented by the model.
_CHANGE_CLAIM = re.compile(
    r"\b(?:introduc(?:e|es|ed|ing)|launch(?:es|ed|ing)?|newly|recently|no\s+longer|unchanged"
    r"|now\s+(?:offers|includes|has|costs|charges|supports)"
    r"|new\s+(?:plans?|tiers?|options?|features?|pricing|prices?)"
    r"|(?:added|adds)\s+a"
    r"|(?:raised|lowered|increased|decreased|cut|dropped|changed|reduced)\s+(?:\w+\s+){0,2}?(?:prices?|pricing))\b",
    re.IGNORECASE,
)
# With no own pricing facts, any statement of what the user's product offers, costs or lacks is invented.
_OWN_CLAIM_VERB = (
    r"(?:lacks?|lacking|is\s+missing|misses|offers?|includes?|provides?|costs?|charges?|is\s+priced"
    r"|(?:does\s+not|doesn't|do\s+not|don't)\s+(?:offer|have|include|provide|support)|has\s+no|have\s+no"
    r"|(?:is|are)\s+(?:cheaper|pricier|more\s+expensive|more\s+affordable|free))\b"
)
_HEDGE = re.compile(r"\b(?:should|could|may|might|if|whether|consider|confirm|check|verify|unknown|unclear)\b",
                    re.IGNORECASE)
_SENTENCE_END = re.compile(r"(?<=[.!?;])\s+")


def _own_claim(text: str, own_name: str) -> bool:
    """True when a sentence states as fact what the user's own product offers, costs or lacks."""
    names = [r"(?:the\s+)?(?:user's|your|our)\s+product", r"\bwe"]
    if own_name.strip():
        names.append(re.escape(own_name.strip()))
    claim = re.compile(rf"(?:{'|'.join(names)})\W+(?:\w+\W+){{0,3}}?{_OWN_CLAIM_VERB}", re.IGNORECASE)
    return any(claim.search(part) and not _HEDGE.search(part) for part in _SENTENCE_END.split(text))


def _price_currency(price: str) -> str | None:
    """Return the currency code named by the price, if any; an explicit code wins."""
    match = ISO_CODE.search(price)
    if match:
        return match.group(0).upper()
    prefixed = PREFIXED_CURRENCY.search(price)
    if prefixed:
        return PREFIXED_CODES[prefixed.group(1).upper()]
    for symbol, code in SYMBOL_CODES:
        if symbol in price:
            return code
    if "đ" in price.casefold():
        return "VND"
    return None


def _first_amount(price: str) -> float | None:
    """Read the first number, treating 3-digit groups after a separator as thousands."""
    if PRICE_RANGE.search(price):
        return None
    match = AMOUNT.search(price)
    if match is None:
        return None
    parts = re.split(r"([.,])", match.group(0))
    integer, fraction, index = parts[0], "", 1
    while index < len(parts):
        group = parts[index + 1]
        if len(group) == 3:
            integer += group
        else:
            fraction = group + "".join(parts[extra] for extra in range(index + 2, len(parts), 2))
            break
        index += 2
    return float(f"{integer}.{fraction}") if fraction else float(integer)


def parse_price(price: str) -> tuple[float, str] | None:
    """Return (amount, currency code) for one price string; None when either is unclear."""
    if not price:
        return None
    currency = _price_currency(price)
    if currency is None:
        return None
    amount = _first_amount(price)
    if amount is None:
        return None
    return amount, currency


class PlanFact(BaseModel):
    """One pricing plan as written on the page; every field is required for the local model."""

    name: str
    price: str
    billing: str
    features: list[str]


class PricingFacts(BaseModel):
    """The model-facing pricing extraction; all fields required so nothing stays optional."""

    has_free_plan: bool
    plans: list[PlanFact]


class RolePoint(BaseModel):
    """One model interpretation anchored to a competitor fact."""

    competitor: str
    fact: str
    meaning: str


class RoleDraft(BaseModel):
    """The model-facing role answer, kept plain so the local model fills every field."""

    points: list[RolePoint]


class PointCheck(BaseModel):
    """One review verdict for a numbered point; plain fields for the local model."""

    point: int
    verdict: Literal["supported", "contradicted", "not_in_facts"]


class ReviewDraft(BaseModel):
    """The model-facing fact-check answer, one verdict per checked point."""

    checks: list[PointCheck]


class PlanRow(Contract):
    """One priced plan as stored for the report; price_usd is computed by code."""

    name: str
    price: str
    billing: str
    features: list[str] = Field(default_factory=list)
    price_usd: float | None = None


class ProductFacts(Contract):
    """Verified pricing facts for one run source."""

    product: str
    kind: Literal["own", "competitor"]
    source_label: str = ""
    source_url: str = ""
    has_free_plan: bool | None = None
    plans: list[PlanRow] = Field(default_factory=list, max_length=20)


def convert_facts(facts: list[ProductFacts],
                  usd_rates: dict[str, float] | None) -> tuple[list[ProductFacts], bool]:
    """Add a USD amount to every plan whose currency has a known daily rate.

    Rates map a currency code to units per one USD. When no rates are available
    nothing is guessed and the facts are returned unchanged effectively.
    """
    converted_any = False
    converted: list[ProductFacts] = []
    for entry in facts:
        plans: list[PlanRow] = []
        for plan in entry.plans:
            parsed = parse_price(plan.price)
            price_usd = plan.price_usd
            if usd_rates is not None and parsed is not None and parsed[1] in usd_rates:
                rate = usd_rates[parsed[1]]
                if rate:
                    price_usd = round(parsed[0] / rate, 2)
                    if parsed[1] != "USD":
                        converted_any = True
            plans.append(plan.model_copy(update={"price_usd": price_usd}))
        converted.append(entry.model_copy(update={"plans": plans}))
    return converted, converted_any


class FactChange(Contract):
    """One code-computed pricing difference between two snapshots."""

    product: str
    plan: str
    change: Literal["price", "added", "removed", "free_plan"]
    before: str = ""
    after: str = ""


class RoleSection(Contract):
    """Verified points for one business role."""

    role: Literal["product_manager", "sales", "marketing"]
    points: list[RolePoint] = Field(default_factory=list, max_length=4)


class BusinessReport(Contract):
    """The business view attached to an intelligence brief."""

    facts: list[ProductFacts] = Field(default_factory=list, max_length=MAX_PRICING_SOURCES)
    changes: list[FactChange] = Field(default_factory=list, max_length=40)
    sections: list[RoleSection] = Field(default_factory=list, max_length=3)
    notes: list[str] = Field(default_factory=list, max_length=16)
    reviewed: bool = False


def _numbers(value: str) -> list[str]:
    return NUMBER.findall(value)


def _numbers_present(value: str, text_tokens: set[str]) -> bool:
    return all(token in text_tokens for token in _numbers(value))


def verify_facts(raw: PricingFacts, page: str) -> PricingFacts:
    """Keep only pricing content that the page text actually supports."""
    page_text = page.casefold()
    page_numbers = set(_numbers(page_text))
    plans: list[PlanFact] = []
    for plan in raw.plans:
        if plan.name.casefold() not in page_text:
            continue
        price = plan.price
        if any(character.isdigit() for character in price):
            if not (_numbers_present(price, page_numbers) and CURRENCY.search(price)):
                price = ""
        else:
            folded = price.casefold()
            if not (folded and folded in page_text and folded in FREE_PRICES):
                price = ""
        billing = plan.billing if plan.billing.casefold() in page_text else ""
        features = [feature.strip(" .") for feature in plan.features
                    if feature.strip(" .").casefold() in page_text][:5]
        plans.append(PlanFact(name=plan.name, price=price, billing=billing, features=features))
    return PricingFacts(has_free_plan=raw.has_free_plan, plans=plans)


def _plan_key(plan: PlanFact) -> tuple[str, str]:
    """A plan is identified by its name and its billing text, not by name alone."""
    return plan.name.casefold().strip(), plan.billing.casefold().strip()


def _plans_by_key(plans: list[PlanFact]) -> dict[tuple[str, str], PlanFact]:
    """Index plans by identity; when a key repeats on one side, the first plan wins."""
    keyed: dict[tuple[str, str], PlanFact] = {}
    for plan in plans:
        keyed.setdefault(_plan_key(plan), plan)
    return keyed


def _plan_label(plan: PlanFact, plans: list[PlanFact]) -> str:
    """Qualify the name with billing only when several plans on this side share the name."""
    folded = plan.name.casefold().strip()
    shared = sum(1 for other in plans if other.name.casefold().strip() == folded)
    if shared > 1 and plan.billing.strip():
        return f"{plan.name} ({plan.billing})"
    return plan.name


def diff_facts(product: str, before: PricingFacts, after: PricingFacts) -> list[FactChange]:
    """Compare two verified fact sets plan by plan; empty prices are never a price change."""
    before_by = _plans_by_key(before.plans)
    after_by = _plans_by_key(after.plans)
    changes: list[FactChange] = []
    for key, plan in after_by.items():
        previous = before_by.get(key)
        if previous is None:
            changes.append(FactChange(product=product, plan=_plan_label(plan, after.plans),
                                      change="added", after=plan.price))
        elif previous.price and plan.price and previous.price != plan.price:
            changes.append(FactChange(product=product, plan=_plan_label(plan, after.plans),
                                      change="price", before=previous.price, after=plan.price))
    for key, plan in before_by.items():
        if key not in after_by:
            changes.append(FactChange(product=product, plan=_plan_label(plan, before.plans),
                                      change="removed", before=plan.price))
    if before.has_free_plan != after.has_free_plan:
        changes.append(FactChange(product=product, plan="", change="free_plan",
                                  before="yes" if before.has_free_plan else "no",
                                  after="yes" if after.has_free_plan else "no"))
    return changes


def _priced_plans(plans: list[PlanFact] | list[PlanRow]) -> list[dict]:
    """Only plans with a price on the captured page reach the role calls."""
    rows: list[dict] = []
    for plan in plans:
        if not plan.price:
            continue
        price = plan.price
        parsed = parse_price(plan.price)
        price_usd = getattr(plan, "price_usd", None)
        if price_usd is not None and parsed is not None and parsed[1] != "USD":
            price = f"{price} (about {price_usd:.2f} USD)"
        rows.append({"name": plan.name, "price": price, "billing": plan.billing})
    return rows


def facts_payload(own_name: str, own_description: str, facts: list[ProductFacts],
                  changes: list[FactChange]) -> dict:
    """Short JSON the role calls read; plan features stay out to keep the prompt small."""
    own = next((entry for entry in facts if entry.kind == "own"), None)
    if own is not None:
        own_product = {
            "name": own_name,
            "description": own_description,
            "has_free_plan": own.has_free_plan,
            "plans": _priced_plans(own.plans),
        }
    else:
        own_product = {"name": own_name, "description": own_description, "pricing": "unknown",
                       "has_free_plan": "unknown", "features": "unknown"}
    competitors = []
    for entry in facts:
        if entry.kind != "competitor":
            continue
        plans = _priced_plans(entry.plans)
        if not plans and entry.has_free_plan is not True:
            continue
        competitors.append({"name": entry.product, "has_free_plan": entry.has_free_plan,
                            "plans": plans})
    return {
        "own_product": own_product,
        "competitors": competitors,
        "changes": [{"product": change.product, "plan": change.plan, "change": change.change,
                     "before": change.before, "after": change.after} for change in changes],
    }


def verify_points(draft: RoleDraft, payload: dict) -> list[RolePoint]:
    """Keep at most four points whose competitor and numbers are anchored in the payload."""
    text = json.dumps(payload, ensure_ascii=False)
    text_numbers = set(_numbers(text))
    competitors = {str(entry.get("name", "")).strip().casefold() for entry in payload.get("competitors", [])}
    baseline = not payload.get("changes")
    own = payload.get("own_product", {})
    own_unknown = own.get("pricing") == "unknown"
    own_name = str(own.get("name", ""))
    points: list[RolePoint] = []
    for point in draft.points:
        if point.competitor.strip().casefold() not in competitors:
            continue
        if baseline and (_CHANGE_CLAIM.search(point.fact) or _CHANGE_CLAIM.search(point.meaning)):
            continue
        if own_unknown and _own_claim(point.meaning, own_name):
            continue
        if not _numbers_present(point.fact, text_numbers) or not _numbers_present(point.meaning, text_numbers):
            continue
        points.append(point)
        if len(points) == 4:
            break
    return points


def numbered_points(sections: list[RoleSection]) -> list[dict]:
    """Number every point across all sections in order, starting at one."""
    points: list[dict] = []
    for section in sections:
        for point in section.points:
            points.append({"point": len(points) + 1, "competitor": point.competitor,
                           "fact": point.fact, "meaning": point.meaning})
    return points


def apply_review(sections: list[RoleSection], review: ReviewDraft) -> tuple[list[RoleSection], int]:
    """Drop contradicted and unsupported points; unmentioned points are kept."""
    verdicts = {check.point: check.verdict for check in review.checks}
    kept: list[RoleSection] = []
    removed = 0
    position = 0
    for section in sections:
        points: list[RolePoint] = []
        for point in section.points:
            position += 1
            if verdicts.get(position) in ("contradicted", "not_in_facts"):
                removed += 1
            else:
                points.append(point)
        kept.append(section.model_copy(update={"points": points}))
    return kept, removed


def _cell(value: str) -> str:
    return value.replace("|", "\\|")


def _free_label(value: bool | None) -> str:
    if value is None:
        return "unknown"
    return "yes" if value else "no"


def change_line(change: FactChange) -> str:
    if change.change == "price":
        return f"- {change.product} {change.plan}: {change.before} -> {change.after}"
    if change.change == "added":
        return f"- {change.product} {change.plan}: added at {change.after or 'an unlisted price'}"
    if change.change == "removed":
        return f"- {change.product} {change.plan}: removed (was {change.before or 'an unlisted price'})"
    return f"- {change.product} free plan: {change.before} -> {change.after}"


def _price_cell(plan: PlanRow) -> str:
    """Show the original price with its code-computed USD amount when it is not USD."""
    parsed = parse_price(plan.price)
    if plan.price_usd is not None and parsed is not None and parsed[1] != "USD":
        return f"{_cell(plan.price)} (≈ ${plan.price_usd:.2f})"
    return _cell(plan.price or "not on page")


def render_business_markdown(report: BusinessReport) -> str:
    """Render the business part through fixed templates only."""
    lines = ["### Competitor pricing", "",
             "| Product | Plan | Price | Billing |", "| --- | --- | --- | --- |"]
    for entry in report.facts:
        for plan in entry.plans:
            lines.append(f"| {_cell(entry.product)} | {_cell(plan.name)} | "
                         f"{_price_cell(plan)} | {_cell(plan.billing)} |")
    lines.append("")
    lines.extend(f"Free plan: {_free_label(entry.has_free_plan)} ({_cell(entry.product)})"
                 for entry in report.facts)
    lines.extend(["", "### What changed", ""])
    if report.changes:
        lines.extend(change_line(change) for change in report.changes)
    else:
        lines.append("No pricing change this run.")
    titles = {"product_manager": "Product manager view", "sales": "Sales view",
              "marketing": "Marketing view"}
    for section in report.sections:
        lines.extend(["", f"### {titles[section.role]}", ""])
        lines.extend(f"- **{point.competitor}: {point.fact}** - {point.meaning}"
                     for point in section.points)
        if section.points:
            lines.append("")
        lines.append("_Interpretation by the model from the facts above; checked against the facts "
                     "by a second model call._" if report.reviewed
                     else "_Interpretation by the model from the facts above; not verified._")
    if report.notes:
        lines.extend(["", "### Notes", ""])
        lines.extend(f"- {note}" for note in report.notes)
    return "\n".join(lines).rstrip("\n")
