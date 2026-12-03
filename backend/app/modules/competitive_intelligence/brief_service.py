"""CI-P5 brief use cases: assemble typed briefs, render deterministically, serve downloads.

Builds run only for completed runs owned by the caller; the brief never labels a run
fully verified — findings carry quotation-level labels only.
"""

from __future__ import annotations

import hashlib
from collections import Counter
import json
import logging
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4

from app.modules.competitive_intelligence.brief_contracts import (
    BRIEF_SCHEMA_VERSION, BriefFinding, BriefSourceCoverage, IntelligenceBrief,
)
from app.modules.competitive_intelligence.brief_render import advisory_actions, render_markdown
from app.modules.competitive_intelligence.business_report import (
    MAX_PRICING_SOURCES, BusinessReport, FactChange, PlanRow, ProductFacts, RoleSection,
    apply_review, convert_facts, diff_facts, facts_payload, numbered_points, parse_price, verify_facts,
    verify_points,
)
from app.modules.competitive_intelligence.ports import (
    BriefRepository, BusinessAnalyst, ExchangeRates, SnapshotRepository,
)
from app.modules.runs.service import RunService
from app.shared.errors import ConflictError, ResourceNotFoundError

logger = logging.getLogger(__name__)


class BriefService:
    def __init__(self, briefs: BriefRepository, snapshots: SnapshotRepository, blobs,
                 runs: RunService, analyst: BusinessAnalyst | None = None,
                 rates: ExchangeRates | None = None) -> None:
        self.briefs, self.snapshots, self.blobs, self.runs = briefs, snapshots, blobs, runs
        self.analyst = analyst
        self.rates = rates


    @staticmethod
    def content_hash(brief: IntelligenceBrief) -> str:
        """Hash the canonical brief data, excluding the self-referential artifact fields.

        The rendered file displays this hash, so it cannot cover the file bytes
        themselves (that would be circular). Verification recomputes it from the
        stored record with the same exclusion.
        """
        # source_label is display-only; excluding it keeps earlier briefs verifiable.
        exclude: dict = {
            "artifact_uri": True, "artifact_hash": True, "source_coverage": {"__all__": {"source_label"}}}
        if brief.business is None:
            exclude["business"] = True
        payload = brief.model_dump(mode="json", exclude=exclude)
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    @staticmethod
    def _source_labels(run) -> dict[str, str]:
        """Name sources from the configuration frozen for this run."""
        scope = (run.input_data or {}).get("competitive_intelligence")
        config = scope.get("config") if isinstance(scope, dict) else None
        entries = [(str(source["id"]), f"{product.get('name')} ({str(source.get('kind')).replace('_', ' ')})",
                    str(source.get("url") or ""))
                   for product in (config or {}).get("products") or []
                   for source in product.get("sources") or [] if source.get("id")]
        counts = Counter(label for _, label, _ in entries)
        # Two pages of one kind share a label, so their URL tells them apart.
        return {identity: (f"{label} {url}" if counts[label] > 1 else label)[:300]
                for identity, label, url in entries}

    @staticmethod
    def _analyst_findings(run) -> list[BriefFinding]:
        """Carry analyst interpretations, labelled unresolved because no quotation backs them."""
        analysts = {task.id for task in run.plan or []
                    if task.node == "competitive_analyst" and task.status in ("done", "partial")}
        return [BriefFinding(id=uuid4(), text=f"Analysis: {result['result'].strip()}"[:1000],
                             verification="unresolved",
                             rationale="Model interpretation of the observed change, not verified against the page.")
                for result in run.result_storage or []
                if result.get("task_id") in analysts and isinstance(result.get("result"), str)
                and result["result"].strip()]

    @staticmethod
    def derive_outcome(outcomes: list[str]) -> tuple[str, str]:
        """Priority: changes_detected > partial > rebaseline_required > baseline_created > no_change."""
        if not outcomes:
            return "unavailable", "insufficient"
        if "changed" in outcomes:
            code = "changes_detected"
        elif "unavailable" in outcomes:
            code = "partial"
        elif "rebaseline_required" in outcomes:
            code = "rebaseline_required"
        elif "baseline_created" in outcomes:
            code = "baseline_created"
        else:
            code = "no_change"
        quality = ("complete" if code in ("changes_detected", "no_change", "baseline_created")
                   else "partial" if code in ("partial", "rebaseline_required") else "insufficient")
        return code, quality

    async def _business_report(self, run, comparisons, owner_id: str) -> BusinessReport | None:
        """Read pricing pages one at a time into verified facts, changes and role views."""
        if self.analyst is None:
            return None
        scope = (run.input_data or {}).get("competitive_intelligence")
        config = scope.get("config") if isinstance(scope, dict) else None
        products = (config or {}).get("products") or []
        by_source = {str(comparison.source_id): comparison for comparison in comparisons}
        labels = self._source_labels(run)
        eligible = []
        notes: list[str] = []
        unusable: set[str] = set()
        for product in products:
            name = str(product.get("name") or "")
            kind = "own" if product.get("kind") == "own" else "competitor"
            for source in product.get("sources") or []:
                if source.get("kind") != "pricing":
                    continue
                comparison = by_source.get(str(source.get("id")))
                if comparison is None or comparison.current_snapshot_id is None:
                    continue
                if comparison.outcome == "unavailable":
                    # The capture was gated (a challenge page, an empty body); its text is
                    # not the product's pricing and must not become report facts.
                    identity = str(comparison.source_id)
                    if identity not in unusable:
                        unusable.add(identity)
                        notes.append(f"Could not use the pricing page of {name} this run "
                                     f"({', '.join(comparison.reason_codes) or 'unavailable'}).")
                    continue
                eligible.append((name, kind, source, comparison))
        if len(eligible) > MAX_PRICING_SOURCES:
            notes.append(f"Read the first {MAX_PRICING_SOURCES} pricing pages; the rest are not in this report.")
            eligible = eligible[:MAX_PRICING_SOURCES]
        facts: list[ProductFacts] = []
        changes: list[FactChange] = []
        unpriced: set[str] = set()
        for name, kind, source, comparison in eligible:
            current_id = str(comparison.current_snapshot_id)
            try:
                _, text = await self.snapshots.snapshot_text(current_id, owner_id)
                raw = await self.analyst.extract_pricing(text)
                if raw is None:
                    notes.append(f"Could not read pricing for {name}.")
                    continue
                verified = verify_facts(raw, text)
                if verified.plans and not any(plan.price for plan in verified.plans) and name not in unpriced:
                    notes.append(f"Prices for {name} were not on the captured page.")
                    unpriced.add(name)
                facts.append(ProductFacts(
                    product=name, kind=kind, source_label=labels.get(str(source.get("id")), ""),
                    source_url=str(source.get("url") or ""), has_free_plan=verified.has_free_plan,
                    plans=[PlanRow(name=plan.name, price=plan.price, billing=plan.billing,
                                   features=plan.features) for plan in verified.plans]))
                if comparison.outcome == "changed" and comparison.baseline_snapshot_id:
                    _, before_text = await self.snapshots.snapshot_text(
                        str(comparison.baseline_snapshot_id), owner_id)
                    before_raw = await self.analyst.extract_pricing(before_text)
                    if before_raw is not None:
                        changes.extend(diff_facts(name, verify_facts(before_raw, before_text), verified))
            except Exception as exc:
                logger.warning("Could not read pricing for %s", name, exc_info=exc)
                notes.append(f"Could not read pricing for {name}.")
        needs_conversion = any(
            (parsed := parse_price(plan.price)) is not None and parsed[1] != "USD"
            for entry in facts for plan in entry.plans)
        if needs_conversion:
            rates = await self.rates.usd_rates() if self.rates else None
            facts, converted = convert_facts(facts, rates)
            if converted:
                updated = self.rates.updated if self.rates is not None else ""
                notes.append(f"Prices in other currencies are converted to USD at the {updated} rate. "
                             "A page shown in another country may list a local price, not the US price.")
            elif rates is None:
                notes.append("Prices in other currencies could not be converted to USD this time; "
                             "compare them with care.")
        own = next((product for product in products if product.get("kind") == "own"), None)
        own_name = str((own or {}).get("name") or "your product")
        own_description = str((own or {}).get("description") or "")
        competitor_facts = [entry for entry in facts if entry.kind == "competitor"]
        reviewed = False
        if competitor_facts:
            payload = facts_payload(own_name, own_description, facts, changes)
            sections: list[RoleSection] = []
            for role in ("product_manager", "sales", "marketing"):
                draft = await self.analyst.write_section(role, payload)
                sections.append(RoleSection(role=role, points=verify_points(draft, payload) if draft else []))
                if draft is None:
                    notes.append(f"The {role.replace('_', ' ')} view could not be written this time.")
            points = numbered_points(sections)
            if points:
                try:
                    review = await self.analyst.review_points(payload, points)
                    if review is None:
                        notes.append("The fact check could not run this time; the views below were not checked.")
                    else:
                        sections, removed = apply_review(sections, review)
                        reviewed = True
                        if removed:
                            notes.append(
                                f"A fact check removed {removed} point(s) that did not match the facts.")
                except Exception as exc:
                    logger.warning("Business fact check failed; the views are left unchecked", exc_info=exc)
                    notes.append("The fact check could not run this time; the views below were not checked.")
        else:
            sections = []
        if competitor_facts and not any(entry.kind == "own" for entry in facts):
            notes.append("Your own product's prices are unknown; add its pricing page to the watchlist to compare.")
        if not facts and not notes:
            return None
        return BusinessReport(facts=facts, changes=changes[:40], sections=sections, notes=notes[:16],
                              reviewed=reviewed)

    async def build_brief(self, watchlist_id: UUID, revision_id: UUID, run_id: UUID, owner_id: str,
                          created_at: datetime) -> IntelligenceBrief:
        """Assemble, render, store and record the brief for one completed owned run."""
        run = await self.runs.get_run(str(run_id), owner_id)
        if run is None:
            raise ResourceNotFoundError("Run was not found.", entity="run")
        if run.status != "completed":
            raise ConflictError("Briefs require a completed run.", code="brief_run_not_completed")
        if run.watchlist_id != str(watchlist_id) or run.watchlist_revision_id != str(revision_id):
            raise ConflictError("Run does not belong to this watchlist revision.", code="brief_scope_mismatch")
        comparisons = await self.snapshots.list_comparisons(str(run_id), owner_id)
        candidates = await self.snapshots.list_candidates(str(run_id), owner_id)
        try:
            business = await self._business_report(run, comparisons, owner_id)
        except Exception as exc:
            logger.warning("Business report generation failed; the technical brief is unchanged", exc_info=exc)
            business = None
        outcome, quality = self.derive_outcome([comparison.outcome for comparison in comparisons])
        labels = self._source_labels(run)
        coverage = [BriefSourceCoverage(source_id=comparison.source_id,
            source_label=labels.get(str(comparison.source_id), ""),
            baseline_snapshot_id=comparison.baseline_snapshot_id,
            current_snapshot_id=comparison.current_snapshot_id, outcome=comparison.outcome,
            quality="complete" if comparison.quality == "complete" else "insufficient",
            reason_codes=list(comparison.reason_codes), observed_at=comparison.decided_at)
            for comparison in comparisons]
        findings = [BriefFinding(id=uuid4(),
            text=f"{candidate.kind.title()} in section '{candidate.section or 'preamble'}': "
                 f"{candidate.before_excerpt} → {candidate.after_excerpt}".strip()[:1000],
            verification="observed",
            rationale=f"Candidate {candidate.id} from deterministic section diff "
                      f"{candidate.diff_algorithm_version}.".strip()[:2000],
            candidate_id=candidate.id, before_snapshot_id=candidate.before_snapshot_id,
            after_snapshot_id=candidate.after_snapshot_id,
            evidence_offsets=[offset for offset in (candidate.before_start, candidate.after_start)
                              if offset is not None])
            for candidate in candidates
            if next((c.outcome == "changed" for c in comparisons if c.source_id == candidate.source_id), False)]
        observed_count = len(findings)
        findings = (findings + self._analyst_findings(run))[:50]
        limitations = [f"Source {labels.get(str(comparison.source_id), comparison.source_id)} {comparison.outcome}: "
                       f"{', '.join(comparison.reason_codes) or 'no detail'}."
                       for comparison in comparisons if comparison.outcome in ("unavailable", "rebaseline_required")]
        limitations.extend(
            f"Investigation step by {str(task.node).replace('_', ' ')} did not finish: "
            f"{task.error or task.status}"[:500]
            for task in run.plan or []
            if (task.config or {}).get("investigation_round_id")
            and task.status in ("failed", "interrupted", "skipped"))
        limitations = limitations[:16]
        changed_sources = sorted(labels.get(identity, identity)
                                 for identity in {str(c.source_id) for c in comparisons if c.outcome == "changed"})
        summary = (f"Run compared {len(comparisons)} source(s): "
                   f"{len(changed_sources)} changed, {observed_count} finding(s). "
                   f"Changed sources: {', '.join(changed_sources) or 'none'}.")[:8000]
        decided = [comparison.decided_at for comparison in comparisons] or [created_at]
        brief_id = uuid4()
        brief = IntelligenceBrief(id=brief_id, watchlist_id=watchlist_id, revision_id=revision_id,
            run_id=run_id, schema_version=BRIEF_SCHEMA_VERSION, outcome=outcome, quality=quality,
            summary=summary, findings=findings, source_coverage=coverage, conflicts=[],
            limitations=limitations, advisory_actions=advisory_actions(outcome),
            artifact_id=str(brief_id), artifact_uri="", artifact_hash="0" * 64,
            observed_from=min(decided), observed_to=max(decided), created_at=created_at,
            business=business)
        content_hash = self.content_hash(brief)
        brief = brief.model_copy(update={"artifact_hash": content_hash})
        text = render_markdown(brief)
        uri = self.blobs.put(owner_id, str(run_id), str(brief_id), text)
        stored = brief.model_copy(update={"artifact_uri": uri})
        return await self.briefs.save_brief(stored, owner_id)

    async def get_brief(self, brief_id: str, owner_id: str) -> IntelligenceBrief:
        return await self.briefs.get_brief(brief_id, owner_id)

    async def list_briefs(self, watchlist_id: str, owner_id: str, limit: int,
                          offset: int) -> tuple[list[IntelligenceBrief], int]:
        return (await self.briefs.list_briefs(watchlist_id, owner_id, limit, offset),
                await self.briefs.count_briefs(watchlist_id, owner_id))

    async def download_brief(self, brief_id: str, owner_id: str) -> tuple[Path, str]:
        brief = await self.briefs.get_brief(brief_id, owner_id)
        return self.blobs.resolve(brief.artifact_uri), f"brief-{brief.id}.md"
