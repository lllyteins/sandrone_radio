export interface LiveNowResponse {
  serverNowMs: number;
  serviceDate: string | null;
  zone: string;
  dayStartMs: number | null;
  dayEndMs: number | null;
  revision: string | null;
  mode: 'live' | 'evergreen' | 'offline';
  mediaUrl: string | null;
  durationMs: number;
  current: LivePublicEvent | null;
  next: LivePublicEvent | null;
  windowCursor: number;
  quietWindowsMs?: Array<{ startMs: number; endMs: number }>;
}

export interface LivePublicEvent {
  id: string;
  kind: 'S' | 'M' | 'L' | 'P' | 'B';
  title: string;
  subtitle?: string | null;
  stationTime: string;
  startMs: number;
  endMs: number;
  isSpecial: boolean;
  status: 'past' | 'current' | 'future';
  credit?: string;
  teaser?: string | null;
  spokenLines?: string[];
}

export interface LiveScheduleResponse {
  serviceDate: string;
  revision: string;
  durationMs: number;
  total: number;
  cursor: number;
  nextCursor: number | null;
  items: LivePublicEvent[];
  specials: LivePublicEvent[];
}

export interface LiveCueItem {
  id: string;
  eventId: string;
  startMs: number;
  spokenEndMs: number;
  hideMs: number;
  text: string;
}

export interface LiveCuesResponse {
  serviceDate: string;
  revision: string;
  fromMs: number;
  toMs: number;
  cues: LiveCueItem[];
}

export interface ClockSyncSample {
  nowData: LiveNowResponse;
  rttMs: number;
  /** Offset such that estimatedServerNowMs = perfNowMs + clockOffsetMs */
  clockOffsetMs: number;
}

/**
 * Take up to 3 samples of /api/v1/now and pick the lowest-RTT midpoint sample
 * to estimate server clock offset accurately.
 */
export async function syncLiveClock(
  fetchNow: () => Promise<LiveNowResponse>,
  samplesCount = 3
): Promise<ClockSyncSample> {
  let best: ClockSyncSample | null = null;
  const count = Math.max(1, samplesCount);
  for (let i = 0; i < count; i += 1) {
    const t0 = performance.now();
    const nowData = await fetchNow();
    const t1 = performance.now();
    const rttMs = Math.max(0, t1 - t0);
    const midpointPerf = t0 + rttMs / 2;
    const clockOffsetMs = nowData.serverNowMs - midpointPerf;
    const candidate: ClockSyncSample = { nowData, rttMs, clockOffsetMs };
    if (!best || candidate.rttMs < best.rttMs) {
      best = candidate;
    }
  }
  return best!;
}

/**
 * Extrapolate live target offset in seconds inside [0, durationMs / 1000].
 */
export function computeLiveTargetSec(
  dayStartMs: number,
  durationMs: number,
  clockOffsetMs: number,
  perfNowMs: number
): number {
  const estServerNow = perfNowMs + clockOffsetMs;
  const rawMs = estServerNow - dayStartMs;
  if (durationMs <= 0) return 0;
  if (durationMs < 86_000_000) {
    const wrapped = ((rawMs % durationMs) + durationMs) % durationMs;
    return wrapped / 1000;
  }
  return Math.max(0, Math.min(durationMs, rawMs)) / 1000;
}

export type DriftDecision = 'ignore' | 'soft-resync' | 'hard-resync';

/**
 * Drift policy for live sync mode:
 * - |drift| < 0.25s: ignore
 * - 0.25s..1.0s: ignore (allow natural audio playback without jitter)
 * - 1.0s..2.0s: soft-resync (resync at suitable window)
 * - > 2.0s: hard-resync immediately
 */
export function decideDriftAction(actualSec: number, targetSec: number): DriftDecision {
  const diff = Math.abs(actualSec - targetSec);
  if (diff < 1.0) return 'ignore';
  if (diff <= 2.0) return 'soft-resync';
  return 'hard-resync';
}
