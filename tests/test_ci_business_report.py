"""CI business report verification and assembly; no network or model."""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend")))

from app.execution.model_router import InferencePurpose
from app.infrastructure.artifacts.brief_blobs import BriefFileStore
from app.infrastructure.ci_business_analyst import LlmBusinessAnalyst
from app.modules.competitive_intelligence.brief_contracts import IntelligenceBrief
from app.modules.competitive_intelligence.brief_render import render_markdown
from app.modules.competitive_intelligence.brief_service import BriefService
from app.modules.competitive_intelligence.business_report import (
    BusinessReport, FactChange, PlanFact, PlanRow, PointCheck, PricingFacts, ProductFacts, ReviewDraft,
    RoleDraft, RolePoint, RoleSection, apply_review, convert_facts, diff_facts, facts_payload, numbered_points,
    parse_price, render_business_markdown, verify_facts, verify_points,
)
from app.modules.competitive_intelligence.snapshot_contracts import RunSourceComparison

NOW = datetime(2026, 10, 8, tzinfo=timezone.utc)

OBSIDIAN = ("Free without limits.\nSync\n$4 USD\nPer user, per month, billed annually\n"
            "Sync notes across devices\nEnd-to-end encryption\nPublish\n$8 USD\n"
            "Per site, per month, billed annually\nPublish notes to the web\n")


def pricing(price: str = "$4 USD", *, free: bool = True, name: str = "Sync") -> PricingFacts:
    return PricingFacts(has_free_plan=free, plans=[
        PlanFact(name=name, price=price, billing="Per user, per month, billed annually", features=[])])


def comparison(outcome: str, source_id, baseline_id, current_id,
               reasons=()) -> RunSourceComparison:
    return RunSourceComparison(run_id=uuid4(), source_id=source_id, baseline_snapshot_id=baseline_id,
                               current_snapshot_id=current_id, outcome=outcome,
                               quality="complete" if outcome != "unavailable" else "insufficient",
                               reason_codes=list(reasons), decided_at=NOW)


class TestVerifyFacts(unittest.TestCase):
    def test_keeps_supported_plan_price_billing_and_features(self) -> None:
        raw = PricingFacts(has_free_plan=True, plans=[
            PlanFact(name="Sync", price="$4 USD", billing="Per user, per month, billed annually",
                     features=["Sync notes across devices", "End-to-end encryption"]),
            PlanFact(name="Publish", price="$8 USD", billing="Per site, per month, billed annually",
                     features=["Publish notes to the web"]),
            PlanFact(name="Pro", price="$9 USD", billing="", features=[]),
        ])
        result = verify_facts(raw, OBSIDIAN)
        self.assertEqual([plan.name for plan in result.plans], ["Sync", "Publish"])
        self.assertEqual(result.plans[0].price, "$4 USD")
        self.assertEqual(result.plans[0].billing, "Per user, per month, billed annually")
        self.assertEqual(result.plans[0].features, ["Sync notes across devices", "End-to-end encryption"])
        self.assertTrue(result.has_free_plan)

    def test_drops_price_billing_and_features_not_written_on_the_page(self) -> None:
        raw = PricingFacts(has_free_plan=False, plans=[
            PlanFact(name="Sync", price="Start now", billing="never billed",
                     features=["Sync notes across devices", "Made up feature"]),
            PlanFact(name="Publish", price="$9", billing="", features=[]),
        ])
        result = verify_facts(raw, OBSIDIAN)
        self.assertEqual(len(result.plans), 2)
        self.assertEqual(result.plans[0].price, "")
        self.assertEqual(result.plans[0].billing, "")
        self.assertEqual(result.plans[0].features, ["Sync notes across devices"])
        self.assertEqual(result.plans[1].price, "")

    def test_caps_features_at_five(self) -> None:
        page = "Sync\n$1\nfeature one. feature two. feature three. feature four. feature five. feature six."
        features = ["feature one", "feature two", "feature three", "feature four", "feature five", "feature six"]
        raw = PricingFacts(has_free_plan=False, plans=[
            PlanFact(name="Sync", price="$1", billing="", features=features)])
        self.assertEqual(len(verify_facts(raw, page).plans[0].features), 5)

    def test_non_number_price_must_be_free_word(self) -> None:
        page = "Sync\nCustom\nContact us\nfree"
        raw = PricingFacts(has_free_plan=True, plans=[
            PlanFact(name="Sync", price="Free", billing="", features=[]),
            PlanFact(name="Sync", price="Custom", billing="", features=[]),
            PlanFact(name="Sync", price="Contact us", billing="", features=[]),
            PlanFact(name="Sync", price="Talk to us", billing="", features=[]),
        ])
        prices = [plan.price for plan in verify_facts(raw, page).plans]
        self.assertEqual(prices, ["Free", "Custom", "Contact us", ""])

    def test_price_must_match_a_whole_number_token(self) -> None:
        page = "Craft Plus\n₫124,500\nper month"
        raw = PricingFacts(has_free_plan=False, plans=[
            PlanFact(name="Craft Plus", price="$500", billing="", features=[])])
        self.assertEqual(verify_facts(raw, page).plans[0].price, "")

    def test_number_price_requires_a_currency_marker(self) -> None:
        page = "Sync\n5GB\n$5/user/mo\n₫74,950\n29.99 USD\nFree"
        raw = PricingFacts(has_free_plan=True, plans=[
            PlanFact(name="Sync", price="5GB", billing="", features=[]),
            PlanFact(name="Sync", price="$5/user/mo", billing="", features=[]),
            PlanFact(name="Sync", price="₫74,950", billing="", features=[]),
            PlanFact(name="Sync", price="29.99 USD", billing="", features=[]),
            PlanFact(name="Sync", price="Free", billing="", features=[])])
        prices = [plan.price for plan in verify_facts(raw, page).plans]
        self.assertEqual(prices, ["", "$5/user/mo", "₫74,950", "29.99 USD", "Free"])


class TestParsePrice(unittest.TestCase):
    def test_reads_currency_and_amount(self) -> None:
        cases = {
            "$4 USD": (4, "USD"),
            "$5/user/mo": (5, "USD"),
            "₫74,950/mo": (74950, "VND"),
            "₫124,500": (124500, "VND"),
            "29.99 USD": (29.99, "USD"),
            "€8,99": (8.99, "EUR"),
            "1.000.000 VND": (1000000, "VND"),
            "A$10": (10, "AUD"),
        }
        for price, expected in cases.items():
            with self.subTest(price=price):
                self.assertEqual(parse_price(price), expected)

    def test_unclear_prices_return_none(self) -> None:
        for price in ("Free", "Custom", "", "$12-22", "5GB"):
            with self.subTest(price=price):
                self.assertIsNone(parse_price(price))


class TestConvertFacts(unittest.TestCase):
    def facts(self) -> list[ProductFacts]:
        return [ProductFacts(product="Craft", kind="competitor", plans=[
            PlanRow(name="Craft Plus", price="₫74,950", billing="", features=[]),
            PlanRow(name="Pro", price="$4 USD", billing="", features=[])])]

    def test_converts_non_usd_and_marks_conversion(self) -> None:
        converted, any_converted = convert_facts(self.facts(), {"USD": 1, "VND": 25000})
        self.assertEqual(converted[0].plans[0].price_usd, 3.0)
        self.assertEqual(converted[0].plans[1].price_usd, 4.0)
        self.assertTrue(any_converted)
        self.assertIsNone(self.facts()[0].plans[0].price_usd)

    def test_without_rates_nothing_is_guessed(self) -> None:
        converted, any_converted = convert_facts(self.facts(), None)
        self.assertIsNone(converted[0].plans[0].price_usd)
        self.assertIsNone(converted[0].plans[1].price_usd)
        self.assertFalse(any_converted)

    def test_payload_shows_the_usd_estimate(self) -> None:
        converted, _ = convert_facts(self.facts(), {"USD": 1, "VND": 25000})
        payload = facts_payload("Mine", "Notes app", converted, [])
        prices = [plan["price"] for plan in payload["competitors"][0]["plans"]]
        self.assertEqual(prices, ["₫74,950 (about 3.00 USD)", "$4 USD"])


class TestDiffFacts(unittest.TestCase):
    def test_price_change(self) -> None:
        changes = diff_facts("Obsidian", pricing("$4 USD"), pricing("$5 USD"))
        self.assertEqual(changes, [FactChange(product="Obsidian", plan="Sync", change="price",
                                              before="$4 USD", after="$5 USD")])

    def test_added_and_removed_plans(self) -> None:
        before = PricingFacts(has_free_plan=True, plans=[
            PlanFact(name="Sync", price="$4 USD", billing="", features=[]),
            PlanFact(name="Legacy", price="$2 USD", billing="", features=[])])
        after = PricingFacts(has_free_plan=True, plans=[
            PlanFact(name="Sync", price="$4 USD", billing="", features=[]),
            PlanFact(name="Team", price="$9 USD", billing="", features=[])])
        kinds = {(change.change, change.plan) for change in diff_facts("Obsidian", before, after)}
        self.assertEqual(kinds, {("added", "Team"), ("removed", "Legacy")})

    def test_free_plan_flip(self) -> None:
        changes = diff_facts("Obsidian", pricing(free=True), pricing(free=False))
        self.assertEqual(changes, [FactChange(product="Obsidian", plan="", change="free_plan",
                                              before="yes", after="no")])

    def test_empty_price_is_never_a_price_change(self) -> None:
        self.assertEqual(diff_facts("Obsidian", pricing("$4 USD"), pricing("")), [])

    def test_two_plans_with_the_same_name_are_compared_by_billing(self) -> None:
        annual = "Per user, per month, billed annually"
        monthly = "Per user, per month, billed monthly"
        before = PricingFacts(has_free_plan=True, plans=[
            PlanFact(name="Sync", price="$3 USD", billing=annual, features=[]),
            PlanFact(name="Sync", price="$5 USD", billing=monthly, features=[])])
        after = PricingFacts(has_free_plan=True, plans=[
            PlanFact(name="Sync", price="$4 USD", billing=annual, features=[]),
            PlanFact(name="Sync", price="$5 USD", billing=monthly, features=[])])
        changes = diff_facts("Obsidian", before, after)
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0].change, "price")
        self.assertIn("Sync", changes[0].plan)
        self.assertIn("annually", changes[0].plan)
        self.assertEqual(changes[0].before, "$3 USD")
        self.assertEqual(changes[0].after, "$4 USD")

    def test_changed_billing_gives_a_new_plan_identity(self) -> None:
        before = pricing("$4 USD")
        after = PricingFacts(has_free_plan=True, plans=[
            PlanFact(name="Sync", price="$4 USD", billing="Per user, per month, billed monthly",
                     features=[])])
        changes = diff_facts("Obsidian", before, after)
        self.assertEqual({(change.change, change.plan) for change in changes},
                         {("removed", "Sync"), ("added", "Sync")})


class TestVerifyPointsAndPayload(unittest.TestCase):
    def setUp(self) -> None:
        self.facts = [ProductFacts(product="Obsidian", kind="competitor", has_free_plan=True,
                                   plans=[PlanRow(name="Sync", price="$5 USD", billing="", features=[])])]
        self.changes = [FactChange(product="Obsidian", plan="Sync", change="price",
                                   before="$4 USD", after="$5 USD")]
        self.payload = facts_payload("Mine", "Notes app", self.facts, self.changes)

    def test_own_product_without_facts_is_unknown(self) -> None:
        own = self.payload["own_product"]
        self.assertEqual(own, {"name": "Mine", "description": "Notes app", "pricing": "unknown",
                               "has_free_plan": "unknown", "features": "unknown"})

    def test_keeps_only_anchored_points_and_caps_at_four(self) -> None:
        good = RolePoint(competitor="Obsidian", fact="Sync $5 USD", meaning="Raise the price carefully.")
        draft = RoleDraft(points=[
            RolePoint(competitor="Notion", fact="Sync $5 USD", meaning="Unknown competitor."),
            RolePoint(competitor="Obsidian", fact="Sync $9 USD", meaning="Wrong number."),
            RolePoint(competitor="Obsidian", fact="Sync $5 USD", meaning="9 reasons."),
            good,
        ])
        self.assertEqual(verify_points(draft, self.payload), [good])
        self.assertEqual(len(verify_points(RoleDraft(points=[good] * 6), self.payload)), 4)

    def test_points_claiming_a_change_are_dropped_when_changes_are_empty(self) -> None:
        payload = facts_payload("Mine", "Notes app", self.facts, [])
        kept = RolePoint(competitor="Obsidian", fact="Sync $5 USD",
                         meaning="The $5 USD price is fair, especially for new users.")
        draft = RoleDraft(points=[
            RolePoint(competitor="Obsidian", fact="Sync $5 USD",
                      meaning="Obsidian introduced a new Catalyst plan."),
            RolePoint(competitor="Obsidian", fact="Sync $5 USD",
                      meaning="Obsidian now offers a Publish plan."),
            RolePoint(competitor="Obsidian", fact="Sync $5 USD",
                      meaning="The free plan remains unchanged."),
            kept,
        ])
        self.assertEqual(verify_points(draft, payload), [kept])

    def test_points_stating_own_product_facts_are_dropped_when_own_pricing_is_unknown(self) -> None:
        payload = facts_payload("TaskFlow", "Task app", self.facts, self.changes)
        kept = [
            RolePoint(competitor="Obsidian", fact="Sync $5 USD",
                      meaning="TaskFlow should confirm whether it offers a free plan before matching this."),
            RolePoint(competitor="Obsidian", fact="Sync $5 USD",
                      meaning="Obsidian offers a free plan, so buyers may compare it with TaskFlow."),
            RolePoint(competitor="Obsidian", fact="Sync $5 USD",
                      meaning="Our product's pricing is unknown; the team should check it."),
        ]
        draft = RoleDraft(points=[
            RolePoint(competitor="Obsidian", fact="Sync $5 USD",
                      meaning="TaskFlow lacks a clearly defined free tier. This makes Obsidian more attractive."),
            RolePoint(competitor="Obsidian", fact="Sync $5 USD",
                      meaning="Your product does not offer sync, so users choose Obsidian."),
            RolePoint(competitor="Obsidian", fact="Sync $5 USD", meaning="We are cheaper than $5 USD."),
            *kept,
        ])
        self.assertEqual(verify_points(draft, payload), kept)

    def test_own_product_statements_are_left_to_the_reviewer_when_own_pricing_is_known(self) -> None:
        facts = self.facts + [ProductFacts(product="TaskFlow", kind="own", has_free_plan=True, plans=[
            PlanRow(name="Free", price="Free", billing="", features=[])])]
        payload = facts_payload("TaskFlow", "Task app", facts, self.changes)
        point = RolePoint(competitor="Obsidian", fact="Sync $5 USD", meaning="TaskFlow offers a free plan.")
        self.assertEqual(verify_points(RoleDraft(points=[point]), payload), [point])

    def test_points_claiming_a_change_are_kept_when_changes_exist(self) -> None:
        point = RolePoint(competitor="Obsidian", fact="Sync $5 USD",
                          meaning="Obsidian raised its price to $5 USD.")
        self.assertEqual(verify_points(RoleDraft(points=[point]), self.payload), [point])

    def test_meaning_number_must_match_a_whole_number_token(self) -> None:
        facts = [ProductFacts(product="Craft Plus", kind="competitor", has_free_plan=False, plans=[
            PlanRow(name="Craft Plus", price="₫124,500", billing="", features=[])])]
        payload = facts_payload("Mine", "Notes app", facts, [])
        draft = RoleDraft(points=[
            RolePoint(competitor="Craft Plus", fact="Craft Plus ₫124,500/month",
                      meaning="Craft Plus costs roughly $500 USD per month.")])
        self.assertEqual(verify_points(draft, payload), [])

    def test_payload_drops_unpriced_plans(self) -> None:
        facts = [ProductFacts(product="Obsidian", kind="competitor", has_free_plan=True, plans=[
            PlanRow(name="Sync", price="$5 USD", billing="", features=[]),
            PlanRow(name="Publish", price="", billing="", features=[])])]
        payload = facts_payload("Mine", "Notes app", facts, [])
        self.assertEqual([plan["name"] for plan in payload["competitors"][0]["plans"]], ["Sync"])

    def test_payload_drops_unpriced_own_plans(self) -> None:
        facts = [ProductFacts(product="Mine", kind="own", has_free_plan=False, plans=[
            PlanRow(name="Pro", price="", billing="", features=[]),
            PlanRow(name="Team", price="$9", billing="", features=[])])]
        payload = facts_payload("Mine", "Notes app", facts, [])
        self.assertEqual([plan["name"] for plan in payload["own_product"]["plans"]], ["Team"])

    def test_payload_drops_competitor_with_only_unpriced_plans(self) -> None:
        facts = [ProductFacts(product="Evernote", kind="competitor", has_free_plan=False, plans=[
            PlanRow(name="Personal", price="", billing="", features=[])])]
        self.assertEqual(facts_payload("Mine", "Notes app", facts, [])["competitors"], [])

    def test_payload_keeps_free_competitor_with_only_unpriced_plans(self) -> None:
        facts = [ProductFacts(product="Evernote", kind="competitor", has_free_plan=True, plans=[
            PlanRow(name="Personal", price="", billing="", features=[])])]
        self.assertEqual(facts_payload("Mine", "Notes app", facts, [])["competitors"],
                         [{"name": "Evernote", "has_free_plan": True, "plans": []}])


class TestNumberedPointsAndReview(unittest.TestCase):
    def sections(self) -> list[RoleSection]:
        return [
            RoleSection(role="product_manager", points=[
                RolePoint(competitor="Obsidian", fact="Sync $5", meaning="A."),
                RolePoint(competitor="Bear", fact="Pro $3", meaning="B.")]),
            RoleSection(role="sales", points=[
                RolePoint(competitor="Craft", fact="Plus $4", meaning="C.")]),
        ]

    def test_numbers_points_across_sections(self) -> None:
        points = numbered_points(self.sections())
        self.assertEqual([point["point"] for point in points], [1, 2, 3])
        self.assertEqual(points[2], {"point": 3, "competitor": "Craft", "fact": "Plus $4", "meaning": "C."})

    def test_apply_review_drops_flagged_and_keeps_supported_and_unmentioned(self) -> None:
        sections = self.sections()
        review = ReviewDraft(checks=[
            PointCheck(point=1, verdict="contradicted"),
            PointCheck(point=2, verdict="not_in_facts"),
            PointCheck(point=9, verdict="contradicted"),
        ])
        kept, removed = apply_review(sections, review)
        self.assertEqual(removed, 2)
        self.assertEqual([section.role for section in kept], ["product_manager", "sales"])
        self.assertEqual(kept[0].points, [])
        self.assertEqual(kept[1].points, sections[1].points)
        self.assertEqual(len(sections[0].points), 2)


class TestRenderBusiness(unittest.TestCase):
    def test_empty_price_renders_not_on_page(self) -> None:
        report = BusinessReport(facts=[ProductFacts(
            product="Evernote", kind="competitor", has_free_plan=False,
            plans=[PlanRow(name="Personal", price="", billing="", features=[])])])
        self.assertIn("| Evernote | Personal | not on page |  |", render_business_markdown(report))

    def test_converted_price_shows_both_amounts(self) -> None:
        facts, _ = convert_facts([ProductFacts(product="Craft", kind="competitor", plans=[
            PlanRow(name="Craft Plus", price="₫74,950", billing="", features=[])])],
            {"USD": 1, "VND": 25000})
        report = BusinessReport(facts=facts)
        self.assertIn("| Craft | Craft Plus | ₫74,950 (≈ $3.00) |  |", render_business_markdown(report))

    def test_reviewed_report_uses_the_checked_line(self) -> None:
        report = BusinessReport(reviewed=True, sections=[RoleSection(role="sales", points=[
            RolePoint(competitor="Obsidian", fact="Sync $5 USD", meaning="The price rose.")])])
        self.assertIn("checked against the facts by a second model call", render_business_markdown(report))

    def test_unreviewed_report_uses_the_not_verified_line(self) -> None:
        report = BusinessReport(sections=[RoleSection(role="sales", points=[
            RolePoint(competitor="Obsidian", fact="Sync $5 USD", meaning="The price rose.")])])
        self.assertIn("not verified", render_business_markdown(report))


class TestBriefServiceBusiness(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.briefs, self.snapshots = AsyncMock(), AsyncMock()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runs = MagicMock()
        self.analyst = AsyncMock()
        self.analyst.review_points = AsyncMock(return_value=ReviewDraft(checks=[]))
        self.service = BriefService(self.briefs, self.snapshots, BriefFileStore(root=self.tmp.name),
                                    self.runs, analyst=self.analyst)

    def run_doc(self, products, watchlist_id, revision_id):
        document = MagicMock()
        document.status = "completed"
        document.watchlist_id = str(watchlist_id)
        document.watchlist_revision_id = str(revision_id)
        document.input_data = {"competitive_intelligence": {"config": {"products": products}}}
        return document

    def wire(self, source_id, baseline_id, current_id, watchlist_id, revision_id):
        products = [
            {"name": "Obsidian", "kind": "competitor",
             "sources": [{"id": str(source_id), "kind": "pricing", "url": "https://obsidian.md/pricing"}]},
            {"name": "Our Notes", "kind": "own", "description": "A notes app.", "sources": []},
        ]
        self.runs.get_run = AsyncMock(return_value=self.run_doc(products, watchlist_id, revision_id))
        self.snapshots.list_comparisons = AsyncMock(return_value=[
            comparison("changed", source_id, baseline_id, current_id)])
        self.snapshots.list_candidates = AsyncMock(return_value=[])
        pages = {str(baseline_id): OBSIDIAN, str(current_id): OBSIDIAN.replace("$4 USD", "$5 USD")}

        async def snapshot_text(snapshot_id, owner_id):
            return ("captured", pages[snapshot_id])

        self.snapshots.snapshot_text = AsyncMock(side_effect=snapshot_text)
        self.briefs.save_brief = AsyncMock(side_effect=lambda brief, owner: brief)

    def analyst_fixture(self):
        async def extract(page):
            return pricing("$4 USD" if "$4 USD" in page else "$5 USD")

        self.analyst.extract_pricing = AsyncMock(side_effect=extract)
        self.analyst.write_section = AsyncMock(return_value=RoleDraft(points=[
            RolePoint(competitor="Obsidian", fact="Sync $5 USD", meaning="The price rose.")]))

    def reviewed_fixture(self, review):
        self.analyst_fixture()
        self.analyst.review_points = AsyncMock(return_value=review)

    def vnd_wire(self, source_id, current_id, watchlist_id, revision_id):
        products = [
            {"name": "Craft", "kind": "competitor",
             "sources": [{"id": str(source_id), "kind": "pricing", "url": "https://craft.do/pricing"}]},
            {"name": "Our Notes", "kind": "own", "description": "A notes app.", "sources": []},
        ]
        self.runs.get_run = AsyncMock(return_value=self.run_doc(products, watchlist_id, revision_id))
        self.snapshots.list_comparisons = AsyncMock(return_value=[
            comparison("no_change", source_id, None, current_id)])
        self.snapshots.list_candidates = AsyncMock(return_value=[])

        async def snapshot_text(snapshot_id, owner_id):
            return ("captured", "Craft Plus\n₫124,500\nper month")

        self.snapshots.snapshot_text = AsyncMock(side_effect=snapshot_text)
        self.briefs.save_brief = AsyncMock(side_effect=lambda brief, owner: brief)
        self.analyst.extract_pricing = AsyncMock(return_value=PricingFacts(has_free_plan=False, plans=[
            PlanFact(name="Craft Plus", price="₫124,500", billing="per month", features=[])]))
        self.analyst.write_section = AsyncMock(return_value=RoleDraft(points=[]))

    def rates_fixture(self, value):
        rates = AsyncMock()
        rates.usd_rates = AsyncMock(return_value=value)
        rates.updated = "test day"
        return rates

    async def test_build_business_report_and_render_it(self) -> None:
        source_id, baseline_id, current_id = uuid4(), uuid4(), uuid4()
        watchlist_id, revision_id = uuid4(), uuid4()
        self.wire(source_id, baseline_id, current_id, watchlist_id, revision_id)
        self.analyst_fixture()
        brief = await self.service.build_brief(watchlist_id, revision_id, uuid4(), "owner", NOW)
        business = brief.business
        self.assertIsNotNone(business)
        self.assertEqual(len(business.facts), 1)
        self.assertEqual(business.facts[0].product, "Obsidian")
        self.assertEqual(len(business.changes), 1)
        self.assertEqual(business.changes[0].change, "price")
        self.assertEqual(len(business.sections), 3)
        self.assertIn("Your own product's prices are unknown; add its pricing page to the watchlist to compare.",
                      business.notes)
        text = Path(self.tmp.name, brief.artifact_uri).read_text(encoding="utf-8")
        self.assertIn("## Business view", text)
        self.assertIn("Obsidian Sync", text)

    async def test_fact_check_removes_flagged_points(self) -> None:
        source_id, baseline_id, current_id = uuid4(), uuid4(), uuid4()
        watchlist_id, revision_id = uuid4(), uuid4()
        self.wire(source_id, baseline_id, current_id, watchlist_id, revision_id)
        self.reviewed_fixture(ReviewDraft(checks=[PointCheck(point=1, verdict="contradicted")]))
        brief = await self.service.build_brief(watchlist_id, revision_id, uuid4(), "owner", NOW)
        self.assertTrue(brief.business.reviewed)
        self.assertEqual([len(section.points) for section in brief.business.sections], [0, 1, 1])
        self.assertIn("A fact check removed 1 point(s) that did not match the facts.", brief.business.notes)
        text = Path(self.tmp.name, brief.artifact_uri).read_text(encoding="utf-8")
        self.assertIn("checked against the facts by a second model call", text)

    async def test_failed_fact_check_keeps_every_point(self) -> None:
        source_id, baseline_id, current_id = uuid4(), uuid4(), uuid4()
        watchlist_id, revision_id = uuid4(), uuid4()
        self.wire(source_id, baseline_id, current_id, watchlist_id, revision_id)
        self.reviewed_fixture(None)
        brief = await self.service.build_brief(watchlist_id, revision_id, uuid4(), "owner", NOW)
        self.assertFalse(brief.business.reviewed)
        self.assertEqual(len([point for section in brief.business.sections for point in section.points]), 3)
        self.assertIn("The fact check could not run this time; the views below were not checked.",
                      brief.business.notes)

    async def test_without_points_the_fact_check_is_not_called(self) -> None:
        source_id, current_id, watchlist_id, revision_id = uuid4(), uuid4(), uuid4(), uuid4()
        self.vnd_wire(source_id, current_id, watchlist_id, revision_id)
        brief = await self.service.build_brief(watchlist_id, revision_id, uuid4(), "owner", NOW)
        self.analyst.review_points.assert_not_awaited()
        self.assertFalse(brief.business.reviewed)

    async def test_unpriced_plans_add_a_note(self) -> None:
        source_id, baseline_id, current_id = uuid4(), uuid4(), uuid4()
        watchlist_id, revision_id = uuid4(), uuid4()
        self.wire(source_id, baseline_id, current_id, watchlist_id, revision_id)
        self.analyst.extract_pricing = AsyncMock(return_value=pricing(""))
        self.analyst.write_section = AsyncMock(return_value=RoleDraft(points=[]))
        brief = await self.service.build_brief(watchlist_id, revision_id, uuid4(), "owner", NOW)
        self.assertIsNotNone(brief.business)
        self.assertIn("Prices for Obsidian were not on the captured page.", brief.business.notes)

    async def test_unavailable_comparison_is_not_extracted(self) -> None:
        source_id, baseline_id, current_id = uuid4(), uuid4(), uuid4()
        watchlist_id, revision_id = uuid4(), uuid4()
        self.wire(source_id, baseline_id, current_id, watchlist_id, revision_id)
        self.snapshots.list_comparisons = AsyncMock(return_value=[
            comparison("unavailable", source_id, None, current_id,
                       reasons=["challenge_page", "current_ineligible"])])
        self.analyst_fixture()
        brief = await self.service.build_brief(watchlist_id, revision_id, uuid4(), "owner", NOW)
        self.analyst.extract_pricing.assert_not_awaited()
        self.assertEqual(brief.business.facts, [])
        self.assertIn("Could not use the pricing page of Obsidian this run "
                      "(challenge_page, current_ineligible).", brief.business.notes)

    async def test_extraction_failure_leaves_notes_only(self) -> None:
        source_id, baseline_id, current_id = uuid4(), uuid4(), uuid4()
        watchlist_id, revision_id = uuid4(), uuid4()
        self.wire(source_id, baseline_id, current_id, watchlist_id, revision_id)
        self.analyst.extract_pricing = AsyncMock(return_value=None)
        brief = await self.service.build_brief(watchlist_id, revision_id, uuid4(), "owner", NOW)
        self.assertIsNotNone(brief.business)
        self.assertEqual(brief.business.facts, [])
        self.assertIn("Could not read pricing for Obsidian.", brief.business.notes)
        self.assertIn("## Business view", render_markdown(brief))

    async def test_foreign_prices_get_a_conversion_note(self) -> None:
        source_id, current_id, watchlist_id, revision_id = uuid4(), uuid4(), uuid4(), uuid4()
        self.vnd_wire(source_id, current_id, watchlist_id, revision_id)
        service = BriefService(self.briefs, self.snapshots, BriefFileStore(root=self.tmp.name),
                               self.runs, analyst=self.analyst,
                               rates=self.rates_fixture({"USD": 1.0, "VND": 25000.0}))
        brief = await service.build_brief(watchlist_id, revision_id, uuid4(), "owner", NOW)
        note = ("Prices in other currencies are converted to USD at the test day rate. "
                "A page shown in another country may list a local price, not the US price.")
        self.assertIn(note, brief.business.notes)
        self.assertEqual(brief.business.facts[0].plans[0].price_usd, 4.98)

    async def test_missing_rates_add_a_caution_note(self) -> None:
        source_id, current_id, watchlist_id, revision_id = uuid4(), uuid4(), uuid4(), uuid4()
        self.vnd_wire(source_id, current_id, watchlist_id, revision_id)
        service = BriefService(self.briefs, self.snapshots, BriefFileStore(root=self.tmp.name),
                               self.runs, analyst=self.analyst, rates=self.rates_fixture(None))
        brief = await service.build_brief(watchlist_id, revision_id, uuid4(), "owner", NOW)
        self.assertIn("Prices in other currencies could not be converted to USD this time; "
                      "compare them with care.", brief.business.notes)
        self.assertIsNone(brief.business.facts[0].plans[0].price_usd)

    async def test_all_usd_report_never_asks_for_rates(self) -> None:
        source_id, baseline_id, current_id = uuid4(), uuid4(), uuid4()
        watchlist_id, revision_id = uuid4(), uuid4()
        self.wire(source_id, baseline_id, current_id, watchlist_id, revision_id)
        self.analyst_fixture()
        rates = self.rates_fixture({"USD": 1.0})
        service = BriefService(self.briefs, self.snapshots, BriefFileStore(root=self.tmp.name),
                               self.runs, analyst=self.analyst, rates=rates)
        await service.build_brief(watchlist_id, revision_id, uuid4(), "owner", NOW)
        rates.usd_rates.assert_not_awaited()

    async def test_without_analyst_the_technical_brief_is_unchanged(self) -> None:
        source_id, baseline_id, current_id = uuid4(), uuid4(), uuid4()
        watchlist_id, revision_id = uuid4(), uuid4()
        self.wire(source_id, baseline_id, current_id, watchlist_id, revision_id)
        service = BriefService(self.briefs, self.snapshots, BriefFileStore(root=self.tmp.name), self.runs)
        brief = await service.build_brief(watchlist_id, revision_id, uuid4(), "owner", NOW)
        self.assertIsNone(brief.business)
        self.assertNotIn("Business view", render_markdown(brief))


class TestStoredFactsCompatibility(unittest.TestCase):
    def test_old_product_facts_json_without_price_usd_loads(self) -> None:
        facts = ProductFacts(**{
            "product": "Obsidian", "kind": "competitor", "has_free_plan": True,
            "plans": [{"name": "Sync", "price": "$4 USD", "billing": "per month", "features": []}],
        })
        self.assertEqual(facts.plans[0].price, "$4 USD")
        self.assertIsNone(facts.plans[0].price_usd)

    def test_old_business_report_json_without_reviewed_loads(self) -> None:
        report = BusinessReport(**{
            "facts": [], "changes": [], "notes": ["Read the first 8 pricing pages."],
            "sections": [{"role": "sales", "points": [
                {"competitor": "Obsidian", "fact": "Sync $5 USD", "meaning": "Undercut on price."}]}],
        })
        self.assertFalse(report.reviewed)
        self.assertEqual(len(report.sections[0].points), 1)


class TestBriefRoundTrip(unittest.TestCase):
    def test_business_survives_json_round_trip(self) -> None:
        business = BusinessReport(
            facts=[ProductFacts(product="Obsidian", kind="competitor", has_free_plan=True, plans=[
                PlanRow(name="Sync", price="$5 USD", billing="per month", features=["sync"])])],
            changes=[FactChange(product="Obsidian", plan="Sync", change="price",
                                before="$4 USD", after="$5 USD")],
            sections=[RoleSection(role="sales", points=[
                RolePoint(competitor="Obsidian", fact="Sync $5 USD", meaning="Undercut on price.")])],
            notes=["Read the first 8 pricing pages."])
        brief = IntelligenceBrief(id=uuid4(), watchlist_id=uuid4(), revision_id=uuid4(), run_id=uuid4(),
                                  outcome="changes_detected", quality="complete", summary="Run compared 1.",
                                  artifact_id="brief-x", artifact_uri="runs/o/r/briefs/b.md",
                                  artifact_hash="h" * 64, observed_from=NOW, observed_to=NOW,
                                  created_at=NOW, business=business)
        dumped = brief.model_dump(mode="json")
        self.assertEqual(IntelligenceBrief(**dumped), brief)


class TestPricingExtractionTokens(unittest.IsolatedAsyncioTestCase):
    async def test_extract_pricing_passes_larger_output_limit(self) -> None:
        facts = pricing("$4 USD")
        model = MagicMock()
        model.with_structured_output.return_value.ainvoke = AsyncMock(return_value=facts)
        with patch("app.infrastructure.ci_business_analyst.get_llm", return_value=model) as get_llm:
            result = await LlmBusinessAnalyst().extract_pricing("Sync $4 USD")
        self.assertEqual(result, facts)
        get_llm.assert_called_once_with(purpose=InferencePurpose.PLANNER, temperature=0, max_output_tokens=2048)


if __name__ == "__main__":
    unittest.main()
