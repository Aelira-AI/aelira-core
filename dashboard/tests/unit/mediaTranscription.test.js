import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import {
  extractMediaTranscription,
  MEDIA_OUTPUT_MIME,
  mediaOutputDownloadName,
} from '../../src/utils/mediaTranscription.ts';

describe('media transcription output helper', () => {
  it('returns null when structure or transcription_output is missing or empty', () => {
    assert.equal(extractMediaTranscription(undefined), null);
    assert.equal(extractMediaTranscription(null), null);
    assert.equal(extractMediaTranscription({}), null);
    assert.equal(extractMediaTranscription({ transcription_output: null }), null);
    assert.equal(
      extractMediaTranscription({
        transcription_output: {
          transcription: { full_text: '   ', segments: [] },
          captions: { webvtt: '', srt: '   ' },
        },
      }),
      null,
    );
  });

  it('extracts transcript text, segment count, WebVTT, and SRT from scan structure', () => {
    const result = extractMediaTranscription({
      transcription_output: {
        transcription: {
          segments_count: 14,
          segments: [{ start_time: 0, end_time: 2, text: 'Hello world.' }],
          full_text: 'Hello world. Today we study accessibility.',
        },
        captions: {
          webvtt: 'WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nHello world.\n',
          srt: '1\n00:00:00,000 --> 00:00:02,000\nHello world.\n',
        },
      },
    });
    assert.deepEqual(result, {
      fullText: 'Hello world. Today we study accessibility.',
      segmentsCount: 14,
      webvtt: 'WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nHello world.\n',
      srt: '1\n00:00:00,000 --> 00:00:02,000\nHello world.\n',
    });
  });

  it('falls back to segments.length when segments_count is omitted and handles partial outputs', () => {
    const transcriptOnly = extractMediaTranscription({
      transcription_output: {
        transcription: {
          segments: [
            { start_time: 0, end_time: 1, text: 'First' },
            { start_time: 1, end_time: 2, text: 'Second' },
          ],
          full_text: 'First Second',
        },
        captions: null,
      },
    });
    assert.deepEqual(transcriptOnly, {
      fullText: 'First Second',
      segmentsCount: 2,
      webvtt: null,
      srt: null,
    });

    const captionsOnly = extractMediaTranscription({
      transcription_output: {
        transcription: null,
        captions: { webvtt: 'WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHi\n', srt: '' },
      },
    });
    assert.deepEqual(captionsOnly, {
      fullText: null,
      segmentsCount: 0,
      webvtt: 'WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHi\n',
      srt: null,
    });
  });

  it('names companion transcript and caption downloads without inheriting the media extension', () => {
    assert.equal(mediaOutputDownloadName('teaching-clip.mp4', 'txt'), 'teaching-clip-transcript.txt');
    assert.equal(mediaOutputDownloadName('teaching-clip.mp4', 'vtt'), 'teaching-clip-captions.vtt');
    assert.equal(mediaOutputDownloadName('teaching-clip.mp4', 'srt'), 'teaching-clip-captions.srt');
    assert.equal(mediaOutputDownloadName('lecture.final.mov', 'srt'), 'lecture.final-captions.srt');
    assert.equal(mediaOutputDownloadName(undefined, 'txt'), 'transcript.txt');
    assert.equal(mediaOutputDownloadName(undefined, 'vtt'), 'captions.vtt');
    assert.equal(mediaOutputDownloadName(undefined, 'srt'), 'captions.srt');
    assert.equal(MEDIA_OUTPUT_MIME.txt, 'text/plain;charset=utf-8');
    assert.equal(MEDIA_OUTPUT_MIME.vtt, 'text/vtt;charset=utf-8');
    assert.equal(MEDIA_OUTPUT_MIME.srt, 'application/x-subrip;charset=utf-8');
  });
});

describe('media transcription dashboard integration', () => {
  it('renders MediaTranscriptionPanel in ScanDetail with honest review framing and removes orphaned components', () => {
    const scanDetail = readFileSync(
      new URL('../../src/pages/ScanDetail.tsx', import.meta.url),
      'utf8',
    );
    assert.match(scanDetail, /structure:\s*data\.result\?\.structure \?\? null/);
    assert.match(scanDetail, /<MediaTranscriptionPanel filename=\{scan\.filename\} structure=\{scan\.structure\} \/>/);

    const panel = readFileSync(
      new URL('../../src/components/results/MediaTranscriptionPanel.tsx', import.meta.url),
      'utf8',
    );
    assert.match(panel, /Generated transcript and captions/);
    assert.match(panel, /not a verified accessibility result/);
    assert.match(panel, /Download Transcript \(\.txt\)/);
    assert.match(panel, /Download WebVTT \(\.vtt\)/);
    assert.match(panel, /Download SRT \(\.srt\)/);
    assert.match(panel, /role="tablist"/);
    assert.match(panel, /role="tabpanel"/);
    assert.match(panel, /text-\[var\(--interactive-primary-fg\)\]/);
    assert.doesNotMatch(panel, /--interactive-primary-content/);
    assert.doesNotMatch(panel, /scansApi\.downloadRemediated/);

    assert.equal(
      existsSync(new URL('../../src/components/results/DownloadFixes.tsx', import.meta.url)),
      false,
    );
    assert.equal(
      existsSync(new URL('../../src/components/results/FormatDownloadButton.tsx', import.meta.url)),
      false,
    );
  });
});
