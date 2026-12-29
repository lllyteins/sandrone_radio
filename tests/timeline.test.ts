import { describe, expect, it } from 'vitest';
import { SAMPLE_90S_DATASET, SAMPLE_90S_OFFSET_IN_HOUR_MS } from '../src/data/sample90s';
import { HOUR_20261229_DATASET } from '../src/data/hourProgramme';
import { LIBRARY_TRACKS, filterLibraryTracks } from '../src/data/libraryTracks';
import {
  computeClockMs,
  computeTimelineSnapshot,
  findNextSegmentMs,
  formatStationClock,
  reanchorClock,
} from '../src/engine/timeline';

describe('90s sample dataset & timeline boundaries', () => {
  it('has exactly 5 cards and 14 spoken captions with smp- namespace', () => {
    expect(SAMPLE_90S_DATASET.events).toHaveLength(5);
    expect(SAMPLE_90S_DATASET.captions).toHaveLength(14);
    expect(SAMPLE_90S_DATASET.durationMs).toBe(90_000);
    for (const ev of SAMPLE_90S_DATASET.events) {
      expect(ev.id.startsWith('smp-')).toBe(true);
    }
    for (const cue of SAMPLE_90S_DATASET.captions) {
      expect(cue.id.startsWith('smp-')).toBe(true);
    }
  });

  it('handles half-open card boundaries at 6000, 15000, 75000, 81000, 90000ms', () => {
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 0).currentEvent?.code).toBe('M03');
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 5_999).currentEvent?.code).toBe('M03');
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 6_000).currentEvent?.code).toBe('L03');
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 14_999).currentEvent?.code).toBe('L03');
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 15_000).currentEvent?.code).toBe('P01');
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 74_999).currentEvent?.code).toBe('P01');
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 75_000).currentEvent?.code).toBe('B01');
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 80_999).currentEvent?.code).toBe('B01');
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 81_000).currentEvent?.code).toBe('M04');
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 89_999).currentEvent?.code).toBe('M04');

    const ended = computeTimelineSnapshot(SAMPLE_90S_DATASET, 90_000);
    expect(ended.isEnded).toBe(true);
    expect(ended.currentEvent).toBeNull();
    expect(ended.activeCaption).toBeNull();
    expect(ended.activeSoundCues).toHaveLength(0);
  });

  it('formats station clock accurately: 23:12:45 at 0s, 23:13:00 at 15s', () => {
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 0).stationClockText).toBe('23:12:45');
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 15_000).stationClockText).toBe('23:13:00');
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 90_000).stationClockText).toBe('23:14:15');
  });

  it('keeps 29.6s beat completely silent with no spoiler cue', () => {
    // 26.0, 27.2, 28.4 each show 杯底落桌 for 0.7s
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 26_100).activeSoundCues.map((c) => c.label)).toEqual(['杯底落桌']);
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 27_300).activeSoundCues.map((c) => c.label)).toEqual(['杯底落桌']);
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 28_500).activeSoundCues.map((c) => c.label)).toEqual(['杯底落桌']);

    // 29.6s MUST be silent — no cue and no caption
    const at296 = computeTimelineSnapshot(SAMPLE_90S_DATASET, 29_600);
    expect(at296.activeSoundCues).toHaveLength(0);
    expect(at296.activeCaption).toBeNull();
  });

  it('shows late fourth sound at 64.8s–66.2s and stays silent until 69s without explanation', () => {
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 64_799).activeSoundCues).toHaveLength(0);
    const at648 = computeTimelineSnapshot(SAMPLE_90S_DATASET, 64_800);
    expect(at648.activeSoundCues.map((c) => c.label)).toEqual(['第四声，较轻']);
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 66_200).activeSoundCues).toHaveLength(0);
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 68_500).activeSoundCues).toHaveLength(0);
    expect(computeTimelineSnapshot(SAMPLE_90S_DATASET, 68_500).activeCaption).toBeNull();
  });

  it('at 72.9s speech has ended but caption lingers until 73.308s while strings float in from 71.088s', () => {
    const at729 = computeTimelineSnapshot(SAMPLE_90S_DATASET, 72_900);
    expect(at729.activeCaption?.text).toBe('……以后，就照这样摆。');
    expect(at729.isCaptionVoiceWindow).toBe(false);
    expect(at729.activeSoundCues.some((c) => c.label.includes('给空位的圆舞曲'))).toBe(true);

    const at73308 = computeTimelineSnapshot(SAMPLE_90S_DATASET, 73_308);
    expect(at73308.activeCaption).toBeNull();
  });

  it('seeking forward and backward never leaks future captions or cues', () => {
    const snapA = computeTimelineSnapshot(SAMPLE_90S_DATASET, 64_900);
    expect(snapA.activeSoundCues[0]?.label).toBe('第四声，较轻');

    // Seek back to 29.6s -> must immediately clear and show pure silence
    const snapB = computeTimelineSnapshot(SAMPLE_90S_DATASET, 29_600);
    expect(snapB.activeCaption).toBeNull();
    expect(snapB.activeSoundCues).toHaveLength(0);

    // Seek to 76.8s empty fourth beat of music box -> no sound cue
    const snapC = computeTimelineSnapshot(SAMPLE_90S_DATASET, 76_800);
    expect(snapC.activeSoundCues).toHaveLength(0);
    expect(snapC.currentEvent?.code).toBe('B01');
  });

  it('jumps to next segment boundary cleanly', () => {
    expect(findNextSegmentMs(SAMPLE_90S_DATASET, 0)).toBe(6_000);
    expect(findNextSegmentMs(SAMPLE_90S_DATASET, 6_000)).toBe(15_000);
    expect(findNextSegmentMs(SAMPLE_90S_DATASET, 81_000)).toBe(90_000);
  });
});

describe('clock anchor pure arithmetic', () => {
  it('computes elapsed ms by anchor * speed and re-anchors cleanly on pause/seek', () => {
    const a1 = reanchorClock(10_000, 1_000, 1, true, 90_000);
    expect(computeClockMs(a1, 3_500, 90_000)).toBe(12_500);

    const a2 = reanchorClock(12_500, 3_500, 2, true, 90_000);
    expect(computeClockMs(a2, 6_000, 90_000)).toBe(17_500);

    const paused = reanchorClock(17_500, 6_000, 2, false, 90_000);
    expect(computeClockMs(paused, 99_000, 90_000)).toBe(17_500);
  });

  it('crosses midnight cleanly with 次日 prefix', () => {
    const midnight = formatStationClock(23 * 3600, 3_600_000);
    expect(midnight.isNextDay).toBe(true);
    expect(midnight.text).toBe('次日 00:00:00');
  });
});

describe('1-hour programme integrity & 32-track library', () => {
  it('has 29 seamless non-overlapping cards covering [0, 3600000) and 14 music slots totaling 52:01', () => {
    const events = HOUR_20261229_DATASET.events;
    expect(events).toHaveLength(29);
    expect(events[0].startMs).toBe(0);
    expect(events[events.length - 1].endMs).toBe(3_600_000);

    for (let i = 1; i < events.length; i += 1) {
      expect(events[i].startMs).toBe(events[i - 1].endMs);
      expect(events[i].endMs).toBeGreaterThan(events[i].startMs);
    }

    const musicEvents = events.filter((e) => e.kind === 'M');
    expect(musicEvents).toHaveLength(14);
    const totalMusicMs = musicEvents.reduce((acc, e) => acc + (e.slotMs ?? 0), 0);
    expect(totalMusicMs).toBe(3_121_000); // 52m 01s

    // M08 editorial slot budget (206s) vs reference recording (180333ms) kept distinct
    const m08 = musicEvents.find((e) => e.code === 'M08');
    expect(m08?.slotMs).toBe(206_000);
    expect(m08?.referenceDurationMs).toBe(180_333);
    expect(m08?.durationMs).toBeNull();
  });

  it('reuses exact 90s sample timecodes inside 765000–855000ms', () => {
    const at729InHour = computeTimelineSnapshot(
      HOUR_20261229_DATASET,
      SAMPLE_90S_OFFSET_IN_HOUR_MS + 72_900
    );
    expect(at729InHour.currentEvent?.code).toBe('P01');
    expect(at729InHour.activeCaption?.text).toBe('……以后，就照这样摆。');
    expect(at729InHour.isCaptionVoiceWindow).toBe(false);
  });

  it('has 32 candidate tracks with lib- namespace, unverified rights, null asset, and accurate regions', () => {
    expect(LIBRARY_TRACKS).toHaveLength(32);
    for (const track of LIBRARY_TRACKS) {
      expect(track.id.startsWith('lib-')).toBe(true);
      expect(track.rights).toBe('unverified');
      expect(track.asset).toBeNull();
      expect(track.durationMs).toBeGreaterThan(0);
    }

    const jpIds = LIBRARY_TRACKS.filter((t) => t.region === 'JP').map((t) => t.code);
    const caIds = LIBRARY_TRACKS.filter((t) => t.region === 'CA').map((t) => t.code);
    expect(jpIds).toEqual(['A01', 'A02', 'A04']);
    expect(caIds).toEqual(['G04', 'G05']);

    expect(filterLibraryTracks(LIBRARY_TRACKS, 'A', '芙莉莲')).toHaveLength(3);
    expect(filterLibraryTracks(LIBRARY_TRACKS, 'ALL', 'JP')).toHaveLength(3);
    expect(filterLibraryTracks(LIBRARY_TRACKS, 'G', '挪德卡莱')).toHaveLength(3);
  });
});
