export type MediaOutputFormat = 'txt' | 'vtt' | 'srt';

export interface MediaTranscriptionOutput {
  fullText: string | null;
  segmentsCount: number;
  webvtt: string | null;
  srt: string | null;
}

export const MEDIA_OUTPUT_MIME: Record<MediaOutputFormat, string> = {
  txt: 'text/plain;charset=utf-8',
  vtt: 'text/vtt;charset=utf-8',
  srt: 'application/x-subrip;charset=utf-8',
};

function nonEmptyString(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  return value.trim().length > 0 ? value : null;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

/**
 * Extract generated transcript and caption outputs from a scan's stored
 * structure (`structure.transcription_output`). Returns null when no usable
 * transcript or caption text is present.
 */
export function extractMediaTranscription(
  structure: Record<string, unknown> | null | undefined,
): MediaTranscriptionOutput | null {
  const output = asRecord(structure?.transcription_output);
  if (!output) return null;

  const transcription = asRecord(output.transcription);
  const captions = asRecord(output.captions);

  const fullText = nonEmptyString(transcription?.full_text);
  const webvtt = nonEmptyString(captions?.webvtt);
  const srt = nonEmptyString(captions?.srt);

  if (!fullText && !webvtt && !srt) {
    return null;
  }

  let segmentsCount = 0;
  if (typeof transcription?.segments_count === 'number' && Number.isFinite(transcription.segments_count)) {
    segmentsCount = Math.max(0, Math.floor(transcription.segments_count));
  } else if (Array.isArray(transcription?.segments)) {
    segmentsCount = transcription.segments.length;
  }

  return {
    fullText,
    segmentsCount,
    webvtt,
    srt,
  };
}

/**
 * Name a downloaded scan companion file after the uploaded media stem, never
 * reusing the source media's extension.
 */
export function mediaOutputDownloadName(
  fileName: string | undefined,
  format: MediaOutputFormat,
): string {
  const stem = fileName ? fileName.replace(/\.[^./\\]+$/, '') : '';
  if (format === 'txt') {
    return stem ? `${stem}-transcript.txt` : 'transcript.txt';
  }
  if (format === 'vtt') {
    return stem ? `${stem}-captions.vtt` : 'captions.vtt';
  }
  return stem ? `${stem}-captions.srt` : 'captions.srt';
}
