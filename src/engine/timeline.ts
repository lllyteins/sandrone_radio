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
 * Pure formula: clock = baseMs + max(0, nowPerfMs - anchorPerfMs) * speed
 * Guards against stale RAF frames where nowPerfMs < anchorPerfMs so time never regresses.
 */
export function computeClockMs(
  anchor: ClockAnchor,
  nowPerfMs: number,
  durationMs: number
): number {
  const elapsed = Math.max(0, nowPerfMs - anchor.anchorPerfMs);
  const raw = anchor.isPlaying
    ? anchor.baseMs + elapsed * anchor.speed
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
 * Format duration in ms to MM:SS or H:MM:SS.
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
 * Binary search active event using half-open interval [startMs, endMs).
 * Assumes events are sorted ascending by startMs and non-overlapping.
 * When timeMs >= durationMs (ended), returns events.length.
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
  let lo = 0;
  let hi = events.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >>> 1;
    const ev = events[mid];
    if (t < ev.startMs) {
      hi = mid - 1;
    } else if (t >= ev.endMs) {
      lo = mid + 1;
    } else {
      return mid;
    }
  }
  return -1;
}

/**
 * Binary search active caption cue using half-open interval [startMs, hideMs).
 * Assumes captions are sorted ascending by startMs and non-overlapping.
 */
export function findActiveCaption(
  captions: CaptionCue[],
  timeMs: number,
  durationMs: number
): CaptionCue | null {
  if (timeMs < 0 || timeMs >= durationMs || captions.length === 0) {
    return null;
  }
  let lo = 0;
  let hi = captions.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >>> 1;
    const c = captions[mid];
    if (timeMs < c.startMs) {
      hi = mid - 1;
    } else if (timeMs >= c.hideMs) {
      lo = mid + 1;
    } else {
      return c;
    }
  }
  return null;
}

/**
 * Binary search the startMs of the first caption strictly after timeMs.
 */
export function findNextCaptionStartMs(
  captions: CaptionCue[],
  timeMs: number
): number | null {
  let lo = 0;
  let hi = captions.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (captions[mid].startMs <= timeMs) {
      lo = mid + 1;
    } else {
      hi = mid;
    }
  }
  return lo < captions.length ? captions[lo].startMs : null;
}

/**
 * Find all active sound / director cues using half-open interval [startMs, endMs).
 */
export function findActiveSoundCues(
  soundCues: SoundCue[],
  timeMs: number,
  durationMs: number
): SoundCue[] {
  if (timeMs < 0 || timeMs >= durationMs || soundCues.length === 0) {
    return [];
  }
  const active: SoundCue[] = [];
  for (let i = 0; i < soundCues.length; i += 1) {
    const cue = soundCues[i];
    if (cue.startMs > timeMs) break;
    if (timeMs < cue.endMs) {
      active.push(cue);
    }
  }
  return active;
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
 * Find the first segment boundary strictly greater than timeMs (no +50ms skip).
 */
export function findNextSegmentMs(dataset: ProgrammeDataset, timeMs: number): number {
  const boundaries = dataset.segmentBoundariesMs;
  let lo = 0;
  let hi = boundaries.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (boundaries[mid] <= timeMs) {
      lo = mid + 1;
    } else {
      hi = mid;
    }
  }
  return lo < boundaries.length ? boundaries[lo] : dataset.durationMs;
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
