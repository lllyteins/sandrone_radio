import { describe, expect, it } from 'vitest';
import {
  selectLocalMandarinVoice,
  SpeechFollowController,
  type SpeakCallbacks,
  type SpeechAdapter,
  type SpeechAvailability,
  type SpeechVoiceInfo,
} from '../src/engine/speechAdapter';
import type { CaptionCue } from '../src/types/radio';

class FakeSpeechAdapter implements SpeechAdapter {
  spokenTexts: string[] = [];
  cancelCount = 0;
  lastCallbacks: SpeakCallbacks | null = null;
  ready = true;

  getAvailability(): SpeechAvailability {
    return {
      supported: true,
      ready: this.ready,
      selectedVoice: this.ready
        ? { name: 'Tingting', lang: 'zh-CN', localService: true, voiceURI: 'com.apple.voice.compact.zh-CN.Tingting' }
        : null,
      reason: this.ready ? null : '无本地中文音色',
    };
  }

  subscribeAvailability(listener: (avail: SpeechAvailability) => void): () => void {
    listener(this.getAvailability());
    return () => {};
  }

  speak(text: string, callbacks?: SpeakCallbacks): boolean {
    if (!this.ready) return false;
    this.spokenTexts.push(text);
    this.lastCallbacks = callbacks ?? null;
    return true;
  }

  cancel(): void {
    this.cancelCount += 1;
  }

  dispose(): void {
    this.cancel();
  }
}

describe('selectLocalMandarinVoice', () => {
  it('prioritizes local Tingting / 婷婷 and rejects network voices', () => {
    const voices: SpeechVoiceInfo[] = [
      { name: 'Google 普通话', lang: 'zh-CN', localService: false, voiceURI: 'google-zh' },
      { name: 'Meijia', lang: 'zh-TW', localService: true, voiceURI: 'meijia' },
      { name: 'Sinji', lang: 'zh-HK', localService: true, voiceURI: 'sinji' },
      { name: 'Tingting', lang: 'zh-CN', localService: true, voiceURI: 'tingting' },
      { name: 'Li-Mu', lang: 'zh-CN', localService: true, voiceURI: 'limu' },
    ];
    expect(selectLocalMandarinVoice(voices)?.name).toBe('Tingting');
  });

  it('returns null when only network zh-CN voices exist', () => {
    const voices: SpeechVoiceInfo[] = [
      { name: 'Cloud Mandarin', lang: 'zh-CN', localService: false, voiceURI: 'cloud' },
    ];
    expect(selectLocalMandarinVoice(voices)).toBeNull();
  });
});

describe('SpeechFollowController with FakeSpeechAdapter', () => {
  const cue1: CaptionCue = {
    id: 'smp-c01',
    eventId: 'smp-l03',
    startMs: 6_220,
    spokenEndMs: 7_098,
    hideMs: 7_638,
    text: '先别调。',
  };

  it('deduplicates by cueId, drives mic light strictly via onStart/onEnd, and ignores stale callbacks', () => {
    const adapter = new FakeSpeechAdapter();
    let micActive = false;
    const ctrl = new SpeechFollowController(adapter, (v) => {
      micActive = v;
    });

    ctrl.syncFrame({
      enabled: true,
      isPlaying: true,
      speed: 1,
      isHidden: false,
      timeMs: 6_250,
      activeCaption: cue1,
      nextCaptionStartMs: 7_780,
    });
    expect(adapter.spokenTexts).toEqual(['先别调。']);
    expect(micActive).toBe(false); // Not lit until real onStart fires

    const firstCb = adapter.lastCallbacks;
    firstCb?.onStart?.();
    expect(micActive).toBe(true);

    // Same cue on next frame must NOT re-trigger
    ctrl.syncFrame({
      enabled: true,
      isPlaying: true,
      speed: 1,
      isHidden: false,
      timeMs: 6_500,
      activeCaption: cue1,
      nextCaptionStartMs: 7_780,
    });
    expect(adapter.spokenTexts).toHaveLength(1);

    // Pause invalidates generation and turns mic off
    ctrl.stopAndInvalidate(false);
    expect(micActive).toBe(false);
    expect(adapter.cancelCount).toBeGreaterThan(0);

    // Stale onStart from old utterance MUST be ignored
    firstCb?.onStart?.();
    expect(micActive).toBe(false);
  });

  it('does not speak at 2x speed (subtitles only) and cancels late speech past hideMs', () => {
    const adapter = new FakeSpeechAdapter();
    let micActive = false;
    const ctrl = new SpeechFollowController(adapter, (v) => {
      micActive = v;
    });

    ctrl.syncFrame({
      enabled: true,
      isPlaying: true,
      speed: 2,
      isHidden: false,
      timeMs: 6_250,
      activeCaption: cue1,
      nextCaptionStartMs: 7_780,
    });
    expect(adapter.spokenTexts).toHaveLength(0);
    expect(micActive).toBe(false);

    // Start at 1x then move past hideMs -> cancels late speech
    ctrl.syncFrame({
      enabled: true,
      isPlaying: true,
      speed: 1,
      isHidden: false,
      timeMs: 6_250,
      activeCaption: cue1,
      nextCaptionStartMs: 7_780,
    });
    adapter.lastCallbacks?.onStart?.();
    expect(micActive).toBe(true);

    const beforeCancel = adapter.cancelCount;
    ctrl.syncFrame({
      enabled: true,
      isPlaying: true,
      speed: 1,
      isHidden: false,
      timeMs: 7_700,
      activeCaption: null,
      nextCaptionStartMs: 7_780,
    });
    expect(adapter.cancelCount).toBeGreaterThan(beforeCancel);
    expect(micActive).toBe(false);
  });

  it('never lights mic when adapter is unavailable', () => {
    const adapter = new FakeSpeechAdapter();
    adapter.ready = false;
    let micActive = false;
    const ctrl = new SpeechFollowController(adapter, (v) => {
      micActive = v;
    });
    expect(ctrl.testSpeakLine('先别调。')).toBe(false);
    expect(micActive).toBe(false);
  });
});
