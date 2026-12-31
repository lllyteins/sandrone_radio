export interface LiveMixWindow {
  mode: 'intro' | 'outro' | 'bed';
  startMs: number;
  endMs: number;
  hostId?: string | null;
  musicId?: string | null;
}

export interface LiveNowResponse {
  serverNowMs: number;
  serviceDate: string | null;
  zone: string;
  dayStartMs: number | null;
  dayEndMs: number | null;
  revision: string | null;
  cycleId?: string | null;
  mode: 'live' | 'evergreen' | 'offline';
  mediaUrl: string | null;
  durationMs: number;
  current: LivePublicEvent | null;
  next: LivePublicEvent | null;
  mixWindows?: LiveMixWindow[];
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
  audioStartMs?: number;
  audioEndMs?: number;
  foregroundStartMs?: number;
  overlapIntroMs?: number;
  overlapOutroMs?: number;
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
  mixWindows?: LiveMixWindow[];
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

export interface DualTrackDisplay {
  foregroundEvent: LivePublicEvent | null;
  nextEvent: LivePublicEvent | null;
  activeMixWindow: LiveMixWindow | null;
  musicBedLabel: string | null;
  accompanyingMusicTitle: string | null;
  trackElapsedMs: number | null;
  trackDurationMs: number | null;
}

/**
 * E3 Dual-Track Programme Display Resolver:
 * - Main card switches strictly on mutually exclusive foreground [startMs, endMs).
 * - During intro overlap ([audioStartMs, foregroundStartMs)), keeps host main card & subtitles
 *   active and surfaces "音乐已进入" + accompanying track title.
 * - At foregroundStartMs (e.g. 6000 ms for audioStartMs=4000), switches cleanly to music card
 *   with real trackElapsedMs = audioTimeMs - audioStartMs (e.g. 2000 ms, NOT 0).
 * - During bed windows, shows "配乐中" without promoting the bed to a music event.
 * - Legacy manifests without audioStartMs / mixWindows degrade cleanly to single-track display.
 */
export function resolveDualTrackDisplay(
  events: LivePublicEvent[],
  mixWindows: LiveMixWindow[],
  audioTimeMs: number,
  options?: { isShortLoop?: boolean }
): DualTrackDisplay {
  const idx = events.findIndex((e) => audioTimeMs >= e.startMs && audioTimeMs < e.endMs);
  const foregroundEvent = idx >= 0 ? events[idx] : null;
  let nextEvent: LivePublicEvent | null = null;
  if (idx >= 0) {
    if (idx + 1 < events.length) {
      nextEvent = events[idx + 1];
    } else if (options?.isShortLoop && events.length > 0) {
      nextEvent = events[0];
    }
  }

  let activeMixWindow: LiveMixWindow | null =
    mixWindows.find((w) => audioTimeMs >= w.startMs && audioTimeMs < w.endMs) ?? null;

  // Backward-compatible inference when events carry audioStartMs/audioEndMs without mixWindows
  if (!activeMixWindow && foregroundEvent && (foregroundEvent.kind === 'L' || foregroundEvent.kind === 'P')) {
    const introTarget = events.find((e) => {
      if (e.kind !== 'M') return false;
      const aStart = e.audioStartMs ?? e.startMs;
      const fgStart = e.foregroundStartMs ?? e.startMs;
      return aStart < fgStart && audioTimeMs >= aStart && audioTimeMs < fgStart;
    });
    if (introTarget) {
      activeMixWindow = {
        mode: 'intro',
        startMs: introTarget.audioStartMs ?? introTarget.startMs,
        endMs: introTarget.foregroundStartMs ?? introTarget.startMs,
        hostId: foregroundEvent.id,
        musicId: introTarget.id,
      };
    } else {
      const outroTarget = events.find((e) => {
        if (e.kind !== 'M') return false;
        const aEnd = e.audioEndMs ?? e.endMs;
        return aEnd > e.endMs && audioTimeMs >= e.endMs && audioTimeMs < aEnd;
      });
      if (outroTarget) {
        activeMixWindow = {
          mode: 'outro',
          startMs: outroTarget.endMs,
          endMs: outroTarget.audioEndMs ?? outroTarget.endMs,
          hostId: foregroundEvent.id,
          musicId: outroTarget.id,
        };
      }
    }
  }

  let musicBedLabel: string | null = null;
  let accompanyingMusicTitle: string | null = null;
  if (activeMixWindow) {
    const musicEv = activeMixWindow.musicId
      ? events.find((e) => e.id === activeMixWindow!.musicId) ?? null
      : null;
    if (activeMixWindow.mode === 'intro') {
      accompanyingMusicTitle = musicEv?.title ?? null;
      musicBedLabel = accompanyingMusicTitle ? `音乐已进入 · ${accompanyingMusicTitle}` : '音乐已进入';
    } else if (activeMixWindow.mode === 'outro') {
      accompanyingMusicTitle = musicEv?.title ?? null;
      musicBedLabel = accompanyingMusicTitle ? `尾奏过渡中 · ${accompanyingMusicTitle}` : '尾奏过渡中';
    } else if (activeMixWindow.mode === 'bed') {
      musicBedLabel = '配乐中';
    }
  }

  let trackElapsedMs: number | null = null;
  let trackDurationMs: number | null = null;
  if (foregroundEvent && foregroundEvent.kind === 'M') {
    const aStart = foregroundEvent.audioStartMs ?? foregroundEvent.startMs;
    const aEnd = foregroundEvent.audioEndMs ?? foregroundEvent.endMs;
    trackElapsedMs = Math.max(0, audioTimeMs - aStart);
    trackDurationMs = Math.max(0, aEnd - aStart);
  }

  return {
    foregroundEvent,
    nextEvent,
    activeMixWindow,
    musicBedLabel,
    accompanyingMusicTitle,
    trackElapsedMs,
    trackDurationMs,
  };
}

/**
 * Compute replay behind-live offset while cleanly handling short-cycle wrap-around
 * (e.g. paused near end of cycle N while live has wrapped to start of cycle N+1).
 */
export function computeCycleAwareBehindMs(
  liveClockMs: number,
  audioTimeMs: number,
  durationMs: number,
  liveCycleId?: string | null,
  replayCycleId?: string | null
): number {
  if (durationMs > 0 && durationMs < 86_000_000 && liveCycleId && replayCycleId && liveCycleId !== replayCycleId) {
    return Math.max(0, durationMs - audioTimeMs + liveClockMs);
  }
  return Math.max(0, liveClockMs - audioTimeMs);
}
