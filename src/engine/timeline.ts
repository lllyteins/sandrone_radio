import type {
  CaptionCue,
  ClockAnchor,
  PlaybackSpeed,
  ProgrammeDataset,
  ProgrammeEvent,
  SoundCue,
  TimelineSnapshot,
} from '../types/radio';

/**
 * Compute current programme clock in milliseconds from an anchor.
 * Pure formula: clock = baseMs + (nowPerfMs - anchorPerfMs) * speed
 * Clamped to [0, durationMs].
 */
export function computeClockMs(
  anchor: ClockAnchor,
  nowPerfMs: number,
  durationMs: number
): number {
  const raw = anchor.isPlaying
    ? anchor.baseMs + (nowPerfMs - anchor.anchorPerfMs) * anchor.speed
    : anchor.baseMs;
  if (raw <= 0) return 0;
  if (raw >= durationMs) return durationMs;
  return raw;
}

/**
 * Create a new clock anchor when pausing, resuming, seeking, or changing speed.
 */
export function reanchorClock(
  currentMs: number,
  nowPerfMs: number,
  speed: PlaybackSpeed,
  isPlaying: boolean,
  durationMs: number
): ClockAnchor {
  const clamped = Math.max(0, Math.min(durationMs, currentMs));
  return {
    baseMs: clamped,
    anchorPerfMs: nowPerfMs,
    speed,
    isPlaying: clamped >= durationMs ? false : isPlaying,
  };
}

/**
 * Format programme-internal UTC+8 station wall clock from startClockSeconds + offsetMs.
 * Crosses midnight cleanly with "次日 HH:MM:SS".
 */
export function formatStationClock(
  startClockSeconds: number,
  offsetMs: number
): { text: string; isNextDay: boolean } {
  const totalSec = startClockSeconds + Math.floor(Math.max(0, offsetMs) / 1000);
  const daySec = 24 * 3600;
  const isNextDay = totalSec >= daySec;
  const secOfDay = ((totalSec % daySec) + daySec) % daySec;
  const hh = Math.floor(secOfDay / 3600);
  const mm = Math.floor((secOfDay % 3600) / 60);
  const ss = secOfDay % 60;
  const hhmmss = `${String(hh).padStart(2, '0')}:${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')}`;
  return {
    text: isNextDay ? `次日 ${hhmmss}` : hhmmss,
    isNextDay,
  };
}

/**
 * Format duration in ms to M:SS or HH:MM:SS.
 */
export function formatDurationMs(ms: number): string {
  const totalSec = Math.max(0, Math.floor(ms / 1000));
  const hours = Math.floor(totalSec / 3600);
  const minutes = Math.floor((totalSec % 3600) / 60);
  const seconds = totalSec % 60;
  if (hours > 0) {
    return `${hours}:${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
  }
  return `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
}

/**
 * Locate active event using half-open interval [startMs, endMs).
 * When timeMs >= durationMs (ended), returns null for currentEvent and index = events.length.
 */
export function findCurrentEventIndex(
  events: ProgrammeEvent[],
  timeMs: number,
  durationMs: number
): number {
  if (timeMs >= durationMs) {
    return events.length;
  }
  const t = Math.max(0, timeMs);
  for (let i = 0; i < events.length; i += 1) {
    const ev = events[i];
    if (t >= ev.startMs && t < ev.endMs) {
      return i;
    }
  }
  return -1;
}

/**
 * Find active caption cue using half-open interval [startMs, hideMs).
 * At end of programme (timeMs >= durationMs), captions are always cleared.
 */
export function findActiveCaption(
  captions: CaptionCue[],
  timeMs: number,
  durationMs: number
): CaptionCue | null {
  if (timeMs < 0 || timeMs >= durationMs) {
    return null;
  }
  for (let i = 0; i < captions.length; i += 1) {
    const c = captions[i];
    if (timeMs >= c.startMs && timeMs < c.hideMs) {
      return c;
    }
  }
  return null;
}

/**
 * Find all active sound / director cues using half-open interval [startMs, endMs).
 */
export function findActiveSoundCues(
  soundCues: SoundCue[],
  timeMs: number,
  durationMs: number
): SoundCue[] {
  if (timeMs < 0 || timeMs >= durationMs) {
    return [];
  }
  return soundCues.filter((cue) => timeMs >= cue.startMs && timeMs < cue.endMs);
}

/**
 * Pure snapshot computation from a single millisecond timestamp.
 */
export function computeTimelineSnapshot(
  dataset: ProgrammeDataset,
  rawTimeMs: number
): TimelineSnapshot {
  const timeMs = Math.max(0, Math.min(dataset.durationMs, rawTimeMs));
  const isEnded = timeMs >= dataset.durationMs;
  const progress = dataset.durationMs > 0 ? timeMs / dataset.durationMs : 0;
  const clock = formatStationClock(dataset.startClockSeconds, timeMs);

  const currentEventIndex = findCurrentEventIndex(dataset.events, timeMs, dataset.durationMs);
  const currentEvent =
    currentEventIndex >= 0 && currentEventIndex < dataset.events.length
      ? dataset.events[currentEventIndex]
      : null;

  const nextEvent =
    currentEventIndex >= 0 && currentEventIndex + 1 < dataset.events.length
      ? dataset.events[currentEventIndex + 1]
      : null;

  const currentEventProgress =
    currentEvent && currentEvent.endMs > currentEvent.startMs
      ? Math.max(0, Math.min(1, (timeMs - currentEvent.startMs) / (currentEvent.endMs - currentEvent.startMs)))
      : isEnded
        ? 1
        : 0;

  const activeCaption = findActiveCaption(dataset.captions, timeMs, dataset.durationMs);
  const isCaptionVoiceWindow = Boolean(
    activeCaption && timeMs >= activeCaption.startMs && timeMs < activeCaption.spokenEndMs
  );
  const activeSoundCues = findActiveSoundCues(dataset.soundCues, timeMs, dataset.durationMs);

  return {
    timeMs,
    durationMs: dataset.durationMs,
    progress,
    isEnded,
    stationClockText: clock.text,
    isNextDay: clock.isNextDay,
    currentEvent,
    currentEventIndex,
    currentEventProgress,
    nextEvent,
    activeCaption,
    isCaptionVoiceWindow,
    activeSoundCues,
  };
}

/**
 * Find next segment boundary strictly greater than timeMs (with tiny tolerance).
 */
export function findNextSegmentMs(dataset: ProgrammeDataset, timeMs: number): number {
  const threshold = timeMs + 50;
  for (const boundary of dataset.segmentBoundariesMs) {
    if (boundary > threshold) {
      return boundary;
    }
  }
  return dataset.durationMs;
}

/**
 * Classify an event relative to current time for the schedule list.
 */
export function getEventTemporalStatus(
  event: ProgrammeEvent,
  timeMs: number,
  durationMs: number
): 'past' | 'current' | 'future' {
  if (timeMs >= durationMs) return 'past';
  if (timeMs >= event.endMs) return 'past';
  if (timeMs >= event.startMs && timeMs < event.endMs) return 'current';
  return 'future';
}
