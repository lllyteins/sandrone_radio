import { describe, expect, it } from 'vitest';
import { SAMPLE_90S_DATASET } from '../src/data/sample90s';
import { computeClockMs, findNextSegmentMs, reanchorClock } from '../src/engine/timeline';
import { computeLiveTargetSec, decideDriftAction, syncLiveClock } from '../src/engine/liveClock';
import {
  SpeechFollowController,
  type SpeakCallbacks,
  type SpeechAdapter,
  type SpeechAvailability,
} from '../src/engine/speechAdapter';

class FakeManualAdapter implements SpeechAdapter {
  cancelCount = 0;
  lastCallbacks: SpeakCallbacks | null = null;
  getAvailability(): SpeechAvailability {
    return {
      supported: true,
      ready: true,
      selectedVoice: { name: 'Tingting', lang: 'zh-CN', localService: true, voiceURI: 'tingting' },
      reason: null,
    };
  }
  subscribeAvailability(l: (a: SpeechAvailability) => void) {
    l(this.getAvailability());
    return () => {};
  }
  speak(_text: string, cb?: SpeakCallbacks): boolean {
    this.lastCallbacks = cb ?? null;
    return true;
  }
  cancel(): void {
    this.cancelCount += 1;
  }
  dispose(): void {}
}

describe('Regression 1: manual testSpeakLine is NOT cancelled by follow-read syncFrame', () => {
  it('preserves manual owner across syncFrame(enabled:false, isPlaying:true, speed:1)', () => {
    const adapter = new FakeManualAdapter();
    let micLit = false;
    const ctrl = new SpeechFollowController(adapter, (v) => {
      micLit = v;
    });

    expect(ctrl.testSpeakLine('先别调。')).toBe(true);
    const cancelsAfterStart = adapter.cancelCount;
    adapter.lastCallbacks?.onStart?.();
    expect(micLit).toBe(true);
    expect(ctrl.getOwner()).toBe('manual');

    // Next RAF frame with follow-read disabled MUST NOT cancel manual preview!
    ctrl.syncFrame({
      enabled: false,
      isPlaying: true,
      speed: 1,
      isHidden: false,
      timeMs: 6_300,
      activeCaption: null,
      nextCaptionStartMs: 7_780,
    });
    expect(adapter.cancelCount).toBe(cancelsAfterStart);
    expect(micLit).toBe(true);
    expect(ctrl.getOwner()).toBe('manual');

    // Tab hidden MUST stop manual preview and turn mic off
    ctrl.syncFrame({
      enabled: false,
      isPlaying: true,
      speed: 1,
      isHidden: true,
      timeMs: 6_400,
      activeCaption: null,
      nextCaptionStartMs: 7_780,
    });
    expect(adapter.cancelCount).toBe(cancelsAfterStart + 1);
    expect(micLit).toBe(false);
    expect(ctrl.getOwner()).toBeNull();
  });
});

describe('Regression 2: stale RAF frame & strict 5999/6000/6001 segment boundaries', () => {
  it('never regresses when RAF timestamp is earlier than anchorPerfMs', () => {
    const anchor = reanchorClock(6_000, 1_005, 1, true, 90_000);
    expect(computeClockMs(anchor, 1_000, 90_000)).toBe(6_000);
    expect(computeClockMs(anchor, 1_005, 90_000)).toBe(6_000);
    expect(computeClockMs(anchor, 1_505, 90_000)).toBe(6_500);

    // 2x speed with stale frame
    const anchor2x = reanchorClock(6_000, 2_000, 2, true, 90_000);
    expect(computeClockMs(anchor2x, 1_990, 90_000)).toBe(6_000);
    expect(computeClockMs(anchor2x, 2_500, 90_000)).toBe(7_000);
  });

  it('finds strict next boundary for 5999, 6000, 6001 without skipping 6000', () => {
    expect(findNextSegmentMs(SAMPLE_90S_DATASET, 5_999)).toBe(6_000);
    expect(findNextSegmentMs(SAMPLE_90S_DATASET, 6_000)).toBe(15_000);
    expect(findNextSegmentMs(SAMPLE_90S_DATASET, 6_001)).toBe(15_000);
  });
});

describe('Live clock sync and drift policy', () => {
  it('picks lowest-RTT midpoint sample and classifies drift thresholds accurately', async () => {
    let calls = 0;
    const synced = await syncLiveClock(async () => {
      calls += 1;
      return {
        serverNowMs: 1_767_020_000_000 + calls * 10,
        serviceDate: '2026-12-29',
        zone: 'Asia/Shanghai',
        dayStartMs: 1_767_019_980_000,
        dayEndMs: 1_767_020_070_000,
        revision: 'r001',
        mode: 'live',
        mediaUrl: '/media/2026-12-29/r001/day.m4a',
        durationMs: 90_000,
        current: null,
        next: null,
        windowCursor: 0,
      };
    }, 3);
    expect(calls).toBe(3);
    expect(synced.nowData.mode).toBe('live');

    const target = computeLiveTargetSec(1_000_000, 90_000, 0, 1_015_000);
    expect(target).toBe(15);

    expect(decideDriftAction(15.0, 15.2)).toBe('ignore');
    expect(decideDriftAction(15.0, 15.9)).toBe('ignore');
    expect(decideDriftAction(15.0, 16.5)).toBe('soft-resync');
    expect(decideDriftAction(15.0, 18.2)).toBe('hard-resync');
  });
});
