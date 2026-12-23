import React, { useState, useEffect, useRef } from 'react';
import { PageError } from '../components/ui/PageError';
import { Link, useParams } from 'react-router-dom';
import { Calendar, FileText, Loader, Download } from 'lucide-react';
import { trackEvent } from '../utils/analytics';
import { ComplianceScore } from '../components/results/ComplianceScore';
import { IssueList } from '../components/results/IssueList';
import { IssuesByTypeChart } from '../components/charts/IssuesByTypeChart';
import { WCAGCriteriaChart } from '../components/charts/WCAGCriteriaChart';
import { RemediationStatusLink } from '../components/results/RemediationStatusLink';
import { MediaTranscriptionPanel } from '../components/results/MediaTranscriptionPanel';
import { scansApi } from '../api/scans';
import { Breadcrumbs } from '../components/layout/Breadcrumbs';
import { useToast } from '../context/toast-context';
import { isUnscoredAltReview, type AIReviewMarker } from '../utils/aiReviewFindings';

interface Issue extends AIReviewMarker {
  severity?: string;
  impact?: string;
  description?: string;
  wcag_criteria?: string;
  element?: string;
  fix_suggestion?: string;
}

interface Scan {
  id: string;
  filename: string;
  type: string;
  uploaded_at: string;
  status: string;
  compliance_score: number | null;
  issues: Issue[];
  structure?: Record<string, unknown> | null;
}

interface IssuesBySeverity {
  critical: number;
  high: number;
  medium: number;
  low: number;
}

export function ScanDetail(): React.ReactElement {
  const { id } = useParams<{ id: string }>();
  const toast = useToast();
  const [scan, setScan] = useState<Scan | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [progress, setProgress] = useState<number>(0);
  const [progressMessage, setProgressMessage] = useState<string>('Loading scan...');
  const [isProcessing, setIsProcessing] = useState<boolean>(false);
  const [downloadingReport, setDownloadingReport] = useState<boolean>(false);
  const hasTrackedView = useRef<boolean>(false);

  useEffect(() => {
    let pollingInterval: ReturnType<typeof setInterval> | null = null;

    const fetchScan = async (): Promise<void> => {
      try {
        // getScan() unwraps the { scan: ... } envelope
        const data = await scansApi.getScan(id!);

        // Check if scan is still processing
        const scanStatus = data.status?.toUpperCase();
        const stillProcessing = scanStatus === 'PROCESSING' || scanStatus === 'PENDING';

        setIsProcessing(stillProcessing);

        // Transform API response to component format
        const transformedScan: Scan = {
          id: data.scan_id || data.id,
          filename: data.file_name || 'Unknown',
          type: data.scan_type?.toLowerCase() || 'unknown',
          uploaded_at: data.created_at,
          status: scanStatus?.toLowerCase(),
          compliance_score: data.result?.compliance_score ?? null,
          // Backend returns issues as flat array (with counts in summary)
          issues: Array.isArray(data.result?.issues)
            ? data.result.issues
            : [],
          structure: data.result?.structure ?? null,
        };


        setScan(transformedScan);
        setLoading(false);

        // Track scan viewed once when results first load
        if (!stillProcessing && !hasTrackedView.current) {
          hasTrackedView.current = true;
          trackEvent('dash-scan-viewed', {
            scan_type: data.scan_type || transformedScan.type,
            score: transformedScan.compliance_score == null
              ? null
              : Math.round(transformedScan.compliance_score),
            issue_count: transformedScan.issues?.length || 0,
          });
        }

        // If completed, stop polling
        if (!stillProcessing && pollingInterval) {
          clearInterval(pollingInterval);
          pollingInterval = null;
        }
      } catch (err: unknown) {
        console.error('Failed to fetch scan:', err);
        const fetchError = err as Error;
        setError(fetchError.message || 'Failed to load scan details');
        setLoading(false);
        if (pollingInterval) {
          clearInterval(pollingInterval);
          pollingInterval = null;
        }
      }
    };

    const fetchProgress = async (): Promise<void> => {
      try {
        const progressData = await scansApi.getScanProgress(id!);
        setProgress(progressData.progress || 0);
        setProgressMessage(progressData.progress_message || 'Processing...');

        // If completed, fetch full scan details
        if (progressData.status === 'COMPLETED' || progressData.status === 'FAILED') {
          await fetchScan();
        }
      } catch (err) {
        console.error('Failed to fetch progress:', err);
      }
    };

    // Initial fetch
    fetchScan();

    // Poll for updates every 2 seconds
    pollingInterval = setInterval(() => {
      fetchProgress();
    }, 2000);

    // Cleanup on unmount
    return () => {
      if (pollingInterval) {
        clearInterval(pollingInterval);
      }
    };
  }, [id]);

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64" role="status" aria-label="Loading scan details">
        <Loader className="w-8 h-8 animate-spin text-primary-600" aria-hidden="true" />
        <span className="sr-only">Loading scan details...</span>
      </div>
    );
  }

  if (error) {
    return (
      <PageError
        title="Scan details"
        message={`This scan could not be loaded. ${error}`}
        secondaryAction={<Link to="/history" className="btn-secondary">Back to scan history</Link>}
      />
    );
  }

  if (!scan) {
    return (
      <div className="p-8">
        <div className="max-w-6xl mx-auto">
          <div className="text-secondary">Scan not found</div>
        </div>
      </div>
    );
  }

  const handleDownloadReport = async (): Promise<void> => {
    trackEvent('dash-download-report', {});
    setDownloadingReport(true);
    try {
      const blob = await scansApi.downloadReport(id!);
      const url = window.URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = `accessibility-report-${scan?.filename.replace(/[^a-z0-9]/gi, '-').slice(0, 30) || 'document'}.pdf`;
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      window.URL.revokeObjectURL(url);
      toast.success('Report downloaded successfully', 'Download Complete');
    } catch (err) {
      console.error('Failed to download report:', err);
      toast.error('Failed to download report. Please try again.', 'Download Failed');
    } finally {
      setDownloadingReport(false);
    }
  };

  const formatDate = (dateString: string): string => {
    return new Date(dateString).toLocaleDateString('en-US', {
      year: 'numeric',
      month: 'long',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit'
    });
  };

  const ruleIssues = scan.issues.filter(issue => !isUnscoredAltReview(issue));
  const aiReviews = scan.issues.filter(isUnscoredAltReview);
  // Backend uses 'impact' field, map to severity for display
  const issuesBySeverity: IssuesBySeverity = {
    critical: ruleIssues.filter(i => (i.severity || i.impact) === 'critical').length,
    high: ruleIssues.filter(i => (i.severity || i.impact) === 'high' || (i.severity || i.impact) === 'serious').length,
    medium: ruleIssues.filter(i => (i.severity || i.impact) === 'medium' || (i.severity || i.impact) === 'moderate').length,
    low: ruleIssues.filter(i => (i.severity || i.impact) === 'low' || (i.severity || i.impact) === 'minor').length
  };

  return (
    <div className="p-4 sm:p-8">
      <div className="max-w-6xl mx-auto">
        {/* Breadcrumbs */}
        <Breadcrumbs items={[
          { label: 'History', href: '/history' },
          { label: scan.filename },
        ]} />

        <div className="mb-6">
          <div className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
            <div className="min-w-0">
              <h1 className="text-3xl font-bold text-primary mb-2 break-words">{scan.filename}</h1>
              <div className="flex items-center space-x-6 text-sm text-secondary">
                <div className="flex items-center space-x-2">
                  <Calendar className="w-4 h-4" />
                  <span>{formatDate(scan.uploaded_at)}</span>
                </div>
                <div className="flex items-center space-x-2">
                  <FileText className="w-4 h-4" />
                  <span className="uppercase">{scan.type}</span>
                </div>
              </div>
            </div>

            {/* Action Buttons */}
            {!isProcessing && scan.compliance_score != null && scan.issues.length > 0 && (
              <div className="flex flex-wrap items-center gap-3 sm:shrink-0">
                <button
                  onClick={handleDownloadReport}
                  disabled={downloadingReport}
                  className="btn-secondary flex items-center gap-2 disabled:opacity-50"
                >
                  {downloadingReport ? (
                    <Loader className="w-4 h-4 animate-spin" />
                  ) : (
                    <Download className="w-4 h-4" />
                  )}
                  Report
                </button>
              </div>
            )}
          </div>
        </div>

        {!isProcessing && (scan.issues.length > 0 || ['pdf', 'word', 'powerpoint', 'excel', 'latex'].includes(scan.type)) && (
          <div className="mb-6">
            <p className="mb-2 text-sm text-secondary">Original scan results are shown below. Remediation has its own status.</p>
            <RemediationStatusLink key={scan.id} scanId={scan.id} />
          </div>
        )}

        {/* Processing Indicator */}
        {isProcessing && (
          <div className="mb-6 p-6 bg-[var(--feature-info-surface)] border-2 border-[var(--feature-info-content)] rounded-lg">
            <div className="flex items-center justify-between mb-3">
              <div className="flex items-center space-x-3">
                <Loader className="w-6 h-6 animate-spin text-[var(--feature-info-content)]" />
                <span className="text-lg font-semibold text-primary" role="status">
                  Scanning in progress...
                </span>
              </div>
              <span className="text-lg font-bold text-[var(--feature-info-content)]">{progress}%</span>
            </div>
            <div
              className="w-full bg-[var(--surface-tertiary)] rounded-full h-3 mb-2"
              role="progressbar"
              aria-label="Scan progress"
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={progress}
            >
              <div
                className="bg-[var(--feature-info-content)] h-3 rounded-full transition-all duration-500"
                style={{ width: `${progress}%` }}
              ></div>
            </div>
            <p className="text-sm text-[var(--feature-info-content)] mt-2" role="status">{progressMessage}</p>
          </div>
        )}

        {/* Compliance Score */}
        {!isProcessing && scan.compliance_score != null && (
          <div className="mb-6">
            <ComplianceScore score={scan.compliance_score} />
          </div>
        )}

        {!isProcessing && scan.compliance_score == null && (
          <div className="card mb-6" role="status">
            <div className="text-sm font-medium text-secondary mb-1">Compliance score</div>
            <div className="text-2xl font-bold text-primary">Unverified</div>
            <p className="text-sm text-tertiary mt-1">
              {scan.type === 'video' || scan.type === 'multimedia'
                ? 'Overall compliance is unassessed. Available source findings are shown below; video flashing safety has not been established.'
                : 'This scan has no verified overall score. Available findings are shown below.'}
            </p>
          </div>
        )}

        {/* Generated Media Transcript and Captions */}
        {!isProcessing && (
          <MediaTranscriptionPanel filename={scan.filename} structure={scan.structure} />
        )}

        {/* Issue Summary */}
        {scan.compliance_score != null && <div className="grid grid-cols-2 sm:grid-cols-4 gap-4 mb-6">
          <div className="card border-2 border-[var(--feature-danger-content)] bg-[var(--feature-danger-surface)]">
            <div className="text-sm font-medium text-secondary mb-1">Critical</div>
            <div className="text-3xl font-bold text-[var(--feature-danger-content)]">{issuesBySeverity.critical}</div>
          </div>
          <div className="card border-2 border-[var(--feature-warning-content)] bg-[var(--feature-warning-surface)]">
            <div className="text-sm font-medium text-secondary mb-1">High</div>
            <div className="text-3xl font-bold text-[var(--feature-warning-content)]">{issuesBySeverity.high}</div>
          </div>
          <div className="card border-2 border-[var(--feature-info-content)] bg-[var(--feature-info-surface)]">
            <div className="text-sm font-medium text-secondary mb-1">Medium</div>
            <div className="text-3xl font-bold text-[var(--feature-info-content)]">{issuesBySeverity.medium}</div>
          </div>
          <div className="card border-2 border-[var(--border-primary)] bg-[var(--surface-tertiary)]">
            <div className="text-sm font-medium text-secondary mb-1">Low</div>
            <div className="text-3xl font-bold text-secondary">{issuesBySeverity.low}</div>
          </div>
        </div>}

        {/* Data Visualizations */}
        {!isProcessing && scan.issues.length > 0 && (
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 mb-6">
            <IssuesByTypeChart issues={ruleIssues} />
            <WCAGCriteriaChart issues={ruleIssues} />
          </div>
        )}

        {/* Issues List */}
        {!isProcessing && ruleIssues.length > 0 && <div className="mb-6">
          <h2 className="text-xl font-semibold text-primary mb-4">
            Rule-based findings ({ruleIssues.length})
          </h2>
          <IssueList issues={ruleIssues} scanType={scan.type} />
        </div>}
        {!isProcessing && scan.compliance_score == null && ruleIssues.length === 0 && (
          <p className="text-sm text-secondary mb-6">No source findings were recorded. Other checks remain unassessed.</p>
        )}
        {scan.compliance_score != null && aiReviews.length > 0 && (
          <section className="mb-6" aria-labelledby="ai-review-heading">
            <h2 id="ai-review-heading" className="text-xl font-semibold text-primary mb-2">AI alt-text review ({aiReviews.length})</h2>
            <p className="text-sm text-secondary mb-4">These assessments do not affect the numeric score. Compare each description with the actual image and its context before making changes.</p>
            <IssueList issues={aiReviews} scanType={scan.type} />
          </section>
        )}
      </div>
    </div>
  );
}
