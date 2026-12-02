import { useState } from 'react';
import { Download } from 'lucide-react';
import { downloadBrief, saveBlob } from '../services/ciApi';
import { Button } from './ui/button';
import { Card } from './ui/card';
import { Spinner } from './ui/spinner';
import ErrorNotice from './ErrorNotice';
import StructuredText from './StructuredText';
import { OutcomeBadge, QualityBadge, VerificationBadge } from './OutcomeBadge';
import { countLabel, dateLabel, sourceLabel } from '../lib/labels';

const ROLE_TITLES = {
  product_manager: 'Product manager view',
  sales: 'Sales view',
  marketing: 'Marketing view',
};

function isUsdPrice(price) {
  const text = String(price || '');
  if (/A\$|AU\$|C\$|CA\$|S\$/.test(text)) return false;
  if (/\$/.test(text)) return true;
  return /\bUSD\b/i.test(text);
}

function priceLabel(plan) {
  if (typeof plan.price_usd === 'number' && !isUsdPrice(plan.price)) {
    return `${plan.price} (≈ $${plan.price_usd.toFixed(2)})`;
  }
  return plan.price || '—';
}

export default function BriefView({ brief }) {
  const [downloading, setDownloading] = useState(false);
  const [error, setError] = useState('');

  async function handleDownload() {
    setDownloading(true);
    setError('');
    try {
      const blob = await downloadBrief(brief.id);
      saveBlob(blob, `brief-${brief.id}.md`);
    } catch (err) {
      setError(err.message);
    } finally {
      setDownloading(false);
    }
  }

  return (
    <div className="flex flex-col gap-3" data-testid="brief-view">
      <div className="ci-section-head">
        <div className="ci-chip-row">
          <OutcomeBadge outcome={brief.outcome} />
          <QualityBadge quality={brief.quality} />
          <span className="tnum text-sm text-muted-foreground">{dateLabel(brief.created_at)}</span>
        </div>
        <Button type="button" variant="outline" onClick={handleDownload} disabled={downloading}>
          {downloading
            ? <Spinner data-icon="inline-start" aria-hidden="true" />
            : <Download data-icon="inline-start" />}
          {downloading ? 'Downloading…' : 'Download Markdown'}
        </Button>
      </div>
      {error && (
        <ErrorNotice
          message={error}
          onRetry={handleDownload}
          onDismiss={() => setError('')}
        />
      )}
      <Card className="ci-section brief-prose p-4">
        <p className="ci-section-title">Summary</p>
        <StructuredText text={brief.summary} />
      </Card>
      {brief.business && (
        <>
          <Card className="ci-section p-4">
            <p className="ci-section-title">Competitor pricing</p>
            {(brief.business.facts || []).length === 0 ? (
              <p className="ci-empty empty-state-fade">No pricing pages were read in this run.</p>
            ) : (
              <>
                <div className="overflow-x-auto">
                  <table className="message-table">
                    <thead>
                      <tr>
                        <th className="text-left">Product</th>
                        <th className="text-left">Plan</th>
                        <th className="text-left">Price</th>
                        <th className="text-left">Billing</th>
                      </tr>
                    </thead>
                    <tbody>
                      {brief.business.facts.flatMap((entry, entryIndex) => (
                        (entry.plans || []).map((plan, planIndex) => (
                          <tr key={`${entry.product}-${entryIndex}-${plan.name}-${planIndex}`}>
                            <td>{entry.product}</td>
                            <td>{plan.name}</td>
                            <td>{priceLabel(plan)}</td>
                            <td>{plan.billing || '—'}</td>
                          </tr>
                        ))
                      ))}
                    </tbody>
                  </table>
                </div>
                <ul className="ci-list">
                  {brief.business.facts.map((entry, index) => (
                    <li key={`${entry.product}-free-${index}`} className="ci-row-card">
                      <span className="structured-text">
                        {entry.product}: free plan{' '}
                        {entry.has_free_plan === true ? 'yes' : entry.has_free_plan === false ? 'no' : 'unknown'}
                      </span>
                    </li>
                  ))}
                </ul>
              </>
            )}
          </Card>
          <Card className="ci-section p-4">
            <p className="ci-section-title">What changed</p>
            {(brief.business.changes || []).length === 0 ? (
              <p className="ci-empty empty-state-fade">No pricing change this run.</p>
            ) : (
              <ul className="ci-list">
                {brief.business.changes.map((change, index) => (
                  <li key={`${change.product}-${change.plan}-${index}`} className="ci-row-card">
                    <span className="structured-text">
                      {change.change === 'free_plan'
                        ? `${change.product} free plan: ${change.before} → ${change.after}`
                        : change.change === 'added'
                          ? `${change.product} ${change.plan}: added${change.after ? ` at ${change.after}` : ''}`
                          : change.change === 'removed'
                            ? `${change.product} ${change.plan}: removed${change.before ? ` (was ${change.before})` : ''}`
                            : `${change.product} ${change.plan}: ${change.before} → ${change.after}`}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </Card>
          {(brief.business.sections || []).map((section) => (
            <Card className="ci-section p-4" key={section.role}>
              <p className="ci-section-title">{ROLE_TITLES[section.role] || section.role}</p>
              {(section.points || []).length === 0 ? (
                <p className="ci-empty empty-state-fade">No anchored points in this section.</p>
              ) : (
                <ul className="ci-list">
                  {section.points.map((point, index) => (
                    <li key={`${section.role}-${index}`} className="ci-row-card flex flex-col gap-1">
                      <span className="structured-text">
                        <strong>{point.competitor}: {point.fact}</strong>
                      </span>
                      <span className="structured-text text-muted-foreground">{point.meaning}</span>
                    </li>
                  ))}
                </ul>
              )}
              <p className="structured-text text-muted-foreground text-sm">
                {brief.business.reviewed
                  ? "Interpretation by the model from the facts above; checked against the facts by a second model call."
                  : "Interpretation by the model from the facts above; not verified."}
              </p>
            </Card>
          ))}
          {(brief.business.notes || []).length > 0 && (
            <Card className="ci-section p-4">
              <p className="ci-section-title">Notes</p>
              <ul className="ci-list">
                {brief.business.notes.map((note, index) => (
                  <li key={index} className="ci-row-card">
                    <span className="structured-text text-muted-foreground">{note}</span>
                  </li>
                ))}
              </ul>
            </Card>
          )}
        </>
      )}
      <Card className="ci-section p-4">
        <div className="ci-section-head">
          <p className="ci-section-title">Per-source coverage</p>
          <span className="ci-chip ci-chip--quiet">{countLabel((brief.source_coverage || []).length, 'source')}</span>
        </div>
        <ul className="coverage-list">
          {(brief.source_coverage || []).map((entry) => (
            <li key={entry.source_id} className="coverage-row">
              <span className="ci-chip ci-chip--id" title={String(entry.source_id)}>
                {sourceLabel(entry)}
              </span>
              <OutcomeBadge outcome={entry.outcome} />
              <QualityBadge quality={entry.quality} />
              {entry.reason_codes?.length > 0 && (
                <span className="coverage-reason">{entry.reason_codes.join(', ')}</span>
              )}
            </li>
          ))}
        </ul>
      </Card>
      <Card className="ci-section p-4">
        <p className="ci-section-title">Findings</p>
        {(brief.findings || []).length === 0 ? (
          <p className="ci-empty empty-state-fade">No verified findings in this run.</p>
        ) : (
          <ul className="ci-list">
            {brief.findings.map((finding) => (
              <li key={finding.id} className="ci-row-card flex flex-col gap-1.5">
                <span className="ci-chip-row">
                  <VerificationBadge verification={finding.verification} />
                </span>
                <div className="brief-prose"><StructuredText text={finding.text} /></div>
                {finding.rationale && (
                  <div className="ci-row-copy"><StructuredText text={finding.rationale} /></div>
                )}
              </li>
            ))}
          </ul>
        )}
      </Card>
      {brief.limitations?.length > 0 && (
        <Card className="ci-section p-4">
          <p className="ci-section-title">Limitations</p>
          <ul className="structured-text list-disc pl-5">
            {brief.limitations.map((limitation, index) => (
              <li key={index}>{limitation}</li>
            ))}
          </ul>
        </Card>
      )}
      {brief.advisory_actions?.length > 0 && (
        <Card className="ci-section p-4">
          <p className="ci-section-title">Advisory actions</p>
          <ul className="structured-text list-disc pl-5">
            {brief.advisory_actions.map((action, index) => (
              <li key={index}>{action}</li>
            ))}
          </ul>
        </Card>
      )}
    </div>
  );
}
