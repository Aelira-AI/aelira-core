import React, { useMemo, useState } from 'react';
import { Download, FileText, Subtitles } from 'lucide-react';
import { useToast } from '../../context/toast-context';
import {
  extractMediaTranscription,
  MEDIA_OUTPUT_MIME,
  mediaOutputDownloadName,
  type MediaOutputFormat,
} from '../../utils/mediaTranscription';

interface MediaTranscriptionPanelProps {
  filename: string;
  structure?: Record<string, unknown> | null;
}

interface MediaTab {
  id: MediaOutputFormat;
  label: string;
  downloadLabel: string;
  toastLabel: string;
  content: string;
  monospace: boolean;
}

export function MediaTranscriptionPanel({
  filename,
  structure,
}: MediaTranscriptionPanelProps): React.ReactElement | null {
  const toast = useToast();
  const output = useMemo(() => extractMediaTranscription(structure), [structure]);

  const tabs = useMemo<MediaTab[]>(() => {
    if (!output) return [];
    const items: MediaTab[] = [];
    if (output.fullText) {
      items.push({
        id: 'txt',
        label: 'Transcript',
        downloadLabel: 'Download Transcript (.txt)',
        toastLabel: 'Transcript downloaded',
        content: output.fullText,
        monospace: false,
      });
    }
    if (output.webvtt) {
      items.push({
        id: 'vtt',
        label: 'WebVTT (.vtt)',
        downloadLabel: 'Download WebVTT (.vtt)',
        toastLabel: 'WebVTT captions downloaded',
        content: output.webvtt,
        monospace: true,
      });
    }
    if (output.srt) {
      items.push({
        id: 'srt',
        label: 'SRT (.srt)',
        downloadLabel: 'Download SRT (.srt)',
        toastLabel: 'SRT captions downloaded',
        content: output.srt,
        monospace: true,
      });
    }
    return items;
  }, [output]);

  const [selectedTabId, setSelectedTabId] = useState<MediaOutputFormat | null>(null);

  if (!output || tabs.length === 0) {
    return null;
  }

  const activeTab = tabs.find((tab) => tab.id === selectedTabId) ?? tabs[0];

  const handleDownload = (tab: MediaTab): void => {
    const blob = new Blob([tab.content], { type: MEDIA_OUTPUT_MIME[tab.id] });
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = mediaOutputDownloadName(filename, tab.id);
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    window.URL.revokeObjectURL(url);
    toast.success(tab.toastLabel, 'Download Complete');
  };

  return (
    <section
      className="card mb-6"
      aria-labelledby="media-transcription-heading"
    >
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between mb-4">
        <div className="min-w-0">
          <div className="flex items-center gap-2 mb-1">
            <Subtitles className="w-5 h-5 text-[var(--content-accent)] shrink-0" aria-hidden="true" />
            <h2
              id="media-transcription-heading"
              className="text-xl font-semibold text-primary"
            >
              Generated transcript and captions
            </h2>
          </div>
          <p className="text-sm text-secondary">
            Generated from the uploaded media during scanning. Review the text and timing for accuracy before publishing; this output is not a verified accessibility result.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2 sm:shrink-0">
          {tabs.map((tab) => (
            <button
              key={tab.id}
              type="button"
              onClick={() => handleDownload(tab)}
              className="btn-secondary flex items-center gap-2 text-sm"
            >
              <Download className="w-4 h-4 shrink-0" aria-hidden="true" />
              <span>{tab.downloadLabel}</span>
            </button>
          ))}
        </div>
      </div>

      <div
        role="tablist"
        aria-label="Generated media text outputs"
        className="flex flex-wrap gap-2 border-b border-[var(--border-primary)] pb-3 mb-4"
      >
        {tabs.map((tab) => {
          const isSelected = tab.id === activeTab.id;
          return (
            <button
              key={tab.id}
              id={`media-output-tab-${tab.id}`}
              type="button"
              role="tab"
              aria-selected={isSelected}
              aria-controls={`media-output-panel-${tab.id}`}
              onClick={() => setSelectedTabId(tab.id)}
              className={`px-3 py-1.5 rounded-md text-sm font-medium transition-colors flex items-center gap-1.5 ${
                isSelected
                  ? 'bg-[var(--interactive-primary-bg)] text-[var(--interactive-primary-fg)]'
                  : 'bg-[var(--surface-secondary)] text-secondary hover:text-primary border border-[var(--border-primary)]'
              }`}
            >
              <FileText className="w-4 h-4 shrink-0" aria-hidden="true" />
              <span>{tab.label}</span>
            </button>
          );
        })}
      </div>

      <div
        id={`media-output-panel-${activeTab.id}`}
        role="tabpanel"
        aria-labelledby={`media-output-tab-${activeTab.id}`}
      >
        {activeTab.id === 'txt' && output.segmentsCount > 0 && (
          <p className="text-xs text-secondary mb-2">
            {output.segmentsCount === 1
              ? '1 timed segment transcribed'
              : `${output.segmentsCount} timed segments transcribed`}
          </p>
        )}
        {activeTab.monospace ? (
          <pre className="whitespace-pre-wrap break-words font-mono text-xs text-primary bg-[var(--surface-secondary)] p-4 rounded-lg border border-[var(--border-primary)]">
            {activeTab.content}
          </pre>
        ) : (
          <div className="whitespace-pre-wrap break-words text-sm text-primary bg-[var(--surface-secondary)] p-4 rounded-lg border border-[var(--border-primary)] leading-relaxed">
            {activeTab.content}
          </div>
        )}
      </div>
    </section>
  );
}
