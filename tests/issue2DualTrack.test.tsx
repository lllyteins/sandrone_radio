import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import {
  computeCycleAwareBehindMs,
  resolveDualTrackDisplay,
  type LiveMixWindow,
  type LivePublicEvent,
} from '../src/engine/liveClock';
import { LiveReceiver } from '../src/components/LiveReceiver';

const SAMPLE_EVENTS: LivePublicEvent[] = [
  {
    id: 'L1',
    kind: 'L',
    title: '桑多涅 · 傍晚开麦',
    subtitle: '口播',
    stationTime: '18:00:00',
    startMs: 0,
    endMs: 6000,
    audioStartMs: 0,
    audioEndMs: 6000,
    foregroundStartMs: 0,
    overlapIntroMs: 0,
    overlapOutroMs: 0,
    isSpecial: false,
    status: 'current',
  },
  {
    id: 'M1',
    kind: 'M',
    title: 'Winter Hearth',
    subtitle: 'Chamber Ensemble',
    credit: 'Chamber Ensemble',
    stationTime: '18:00:06',
    startMs: 6000,
    endMs: 12000,
    audioStartMs: 4000,
    audioEndMs: 12000,
    foregroundStartMs: 6000,
    overlapIntroMs: 2000,
    overlapOutroMs: 0,
    isSpecial: false,
    status: 'future',
  },
];

const SAMPLE_WINDOWS: LiveMixWindow[] = [
  { mode: 'intro', startMs: 4000, endMs: 6000, hostId: 'L1', musicId: 'M1' },
];

describe('Issue #2 E3/E4 Dual-Track Display & Short-Cycle Wrap', () => {
  it('switches cleanly across 3999 / 4000 / 5999 / 6000 / 11999 ms with exact music progress', () => {
    // 3999 ms: pure host, no music-entering badge yet
    const t3999 = resolveDualTrackDisplay(SAMPLE_EVENTS, SAMPLE_WINDOWS, 3999);
    expect(t3999.foregroundEvent?.id).toBe('L1');
    expect(t3999.nextEvent?.id).toBe('M1');
    expect(t3999.musicBedLabel).toBeNull();

    // 4000 ms: music has entered under host; host stays main card, badge appears
    const t4000 = resolveDualTrackDisplay(SAMPLE_EVENTS, SAMPLE_WINDOWS, 4000);
    expect(t4000.foregroundEvent?.id).toBe('L1');
    expect(t4000.musicBedLabel).toBe('音乐已进入 · Winter Hearth');

    // 5999 ms: still host main card with music-entering badge
    const t5999 = resolveDualTrackDisplay(SAMPLE_EVENTS, SAMPLE_WINDOWS, 5999);
    expect(t5999.foregroundEvent?.id).toBe('L1');
    expect(t5999.musicBedLabel).toBe('音乐已进入 · Winter Hearth');

    // 6000 ms: main card switches cleanly to M1, real track elapsed is 2000 ms (NOT 0!)
    const t6000 = resolveDualTrackDisplay(SAMPLE_EVENTS, SAMPLE_WINDOWS, 6000);
    expect(t6000.foregroundEvent?.id).toBe('M1');
    expect(t6000.musicBedLabel).toBeNull();
    expect(t6000.trackElapsedMs).toBe(2000);
    expect(t6000.trackDurationMs).toBe(8000);
    expect(t6000.nextEvent).toBeNull();

    // 11999 ms: end of M1, elapsed is 7999 ms
    const t11999 = resolveDualTrackDisplay(SAMPLE_EVENTS, SAMPLE_WINDOWS, 11999);
    expect(t11999.foregroundEvent?.id).toBe('M1');
    expect(t11999.trackElapsedMs).toBe(7999);
    expect(t11999.nextEvent).toBeNull();
  });

  it('handles bed mode without promoting bed to a song, and degrades gracefully on legacy manifests', () => {
    const bedWindows: LiveMixWindow[] = [
      { mode: 'bed', startMs: 0, endMs: 6000, hostId: 'L1', musicId: null },
    ];
    const atBed = resolveDualTrackDisplay(SAMPLE_EVENTS, bedWindows, 2500);
    expect(atBed.foregroundEvent?.id).toBe('L1');
    expect(atBed.musicBedLabel).toBe('配乐中');

    // Legacy manifest without audioStartMs / mixWindows -> single-track fallback
    const legacyEvents: LivePublicEvent[] = [
      { id: 'L1', kind: 'L', title: 'Host', stationTime: '18:00:00', startMs: 0, endMs: 6000, isSpecial: false, status: 'current' },
      { id: 'M1', kind: 'M', title: 'Song', credit: 'Artist', stationTime: '18:00:06', startMs: 6000, endMs: 12000, isSpecial: false, status: 'future' },
    ];
    const legAt5000 = resolveDualTrackDisplay(legacyEvents, [], 5000);
    expect(legAt5000.foregroundEvent?.id).toBe('L1');
    expect(legAt5000.musicBedLabel).toBeNull();
    const legAt6000 = resolveDualTrackDisplay(legacyEvents, [], 6000);
    expect(legAt6000.foregroundEvent?.id).toBe('M1');
    expect(legAt6000.trackElapsedMs).toBe(0);
    expect(legAt6000.trackDurationMs).toBe(6000);
  });

  it('computes positive behindMs across short-cycle rollover and wraps nextEvent on short loop', () => {
    const wrappedBehind = computeCycleAwareBehindMs(30_000, 1_800_000, 1_900_000, '2026-12-31:r001:c2', '2026-12-31:r001:c1');
    expect(wrappedBehind).toBe(130_000);

    const shortEnd = resolveDualTrackDisplay(SAMPLE_EVENTS, SAMPLE_WINDOWS, 11999, { isShortLoop: true });
    expect(shortEnd.nextEvent?.id).toBe('L1');
  });

  it('renders LiveReceiver with music-entering badge at 4500 ms and music progress at 6000 ms', () => {
    const baseProps = {
      mode: 'live' as const,
      isReplay: false,
      behindMs: 0,
      isPlaying: true,
      maxSeekMs: 12000,
      durationMs: 12000,
      volume: 0.8,
      isMasterMuted: false,
      roomAudio: { radioOnly: true, roomVolume: 0.4, foleyEnabled: false, fireAmbienceEnabled: false, keepFireWhenPaused: false },
      stageAudioMode: 'muted' as const,
      stageIncludesFire: false,
      sleepMinutes: 0 as const,
      sleepRemainingSec: null,
      errorMessage: null,
      onTogglePlay: () => {},
      onReturnToLive: () => {},
      onSeekReplay: () => {},
      onVolumeChange: () => {},
      onToggleMasterMute: () => {},
      onUpdateRoomAudio: () => {},
      onCycleSleepTimer: () => {},
      onRetryConnection: () => {},
      onOpenSchedule: () => {},
    };

    const at4500 = resolveDualTrackDisplay(SAMPLE_EVENTS, SAMPLE_WINDOWS, 4500);
    const { rerender } = render(
      <LiveReceiver
        {...baseProps}
        currentEvent={at4500.foregroundEvent}
        nextEvent={at4500.nextEvent}
        musicBedLabel={at4500.musicBedLabel}
        trackElapsedMs={at4500.trackElapsedMs}
        trackDurationMs={at4500.trackDurationMs}
        currentTimeMs={4500}
        isSpeaking={true}
      />
    );
    expect(screen.getByText('桑多涅 · 傍晚开麦')).toBeTruthy();
    expect(screen.getByTestId('music-bed-indicator').textContent).toContain('音乐已进入 · Winter Hearth');
    expect(screen.getByText('口播中')).toBeTruthy();

    const at6000 = resolveDualTrackDisplay(SAMPLE_EVENTS, SAMPLE_WINDOWS, 6000);
    rerender(
      <LiveReceiver
        {...baseProps}
        currentEvent={at6000.foregroundEvent}
        nextEvent={at6000.nextEvent}
        musicBedLabel={at6000.musicBedLabel}
        trackElapsedMs={at6000.trackElapsedMs}
        trackDurationMs={at6000.trackDurationMs}
        currentTimeMs={6000}
        isSpeaking={false}
      />
    );
    expect(screen.getByText('Winter Hearth')).toBeTruthy();
    expect(screen.queryByTestId('music-bed-indicator')).toBeNull();
    expect(screen.getByText(/00:02\/00:08/)).toBeTruthy();
  });
});
