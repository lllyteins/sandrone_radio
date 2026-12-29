import type { CaptionCue, PlaybackSpeed } from '../types/radio';

export interface SpeechVoiceInfo {
  name: string;
  lang: string;
  localService: boolean;
  voiceURI: string;
}

export interface SpeechAvailability {
  supported: boolean;
  ready: boolean;
  selectedVoice: SpeechVoiceInfo | null;
  reason: string | null;
}

export interface SpeakCallbacks {
  onStart?: () => void;
  onEnd?: () => void;
  onError?: (reason: string) => void;
}

export type SpeechSessionOwner = 'manual' | 'follow' | null;

/**
 * Independent SpeechAdapter interface (debug / demo only — never initialized in live radio).
 */
export interface SpeechAdapter {
  getAvailability(): SpeechAvailability;
  subscribeAvailability(listener: (avail: SpeechAvailability) => void): () => void;
  speak(text: string, callbacks?: SpeakCallbacks): boolean;
  cancel(): void;
  dispose(): void;
}

/**
 * Strict local Mandarin voice selection:
 * - Must have localService === true (never network voices)
 * - Lang must be zh-CN / zh_CN (Mandarin)
 * - Prioritizes macOS Tingting / 婷婷, then other local zh-CN voices
 */
export function selectLocalMandarinVoice(voices: SpeechVoiceInfo[]): SpeechVoiceInfo | null {
  const localZhCn = voices.filter((v) => {
    if (!v.localService) return false;
    const normLang = v.lang.replace('_', '-').toLowerCase();
    return normLang === 'zh-cn' || normLang.startsWith('zh-cn-') || normLang === 'zh-hans' || normLang === 'zh-hans-cn';
  });

  if (localZhCn.length === 0) {
    return null;
  }

  const tingting = localZhCn.find((v) => /tingting|婷婷/i.test(v.name));
  if (tingting) return tingting;

  const zhCnExact = localZhCn.find((v) => v.lang.replace('_', '-').toLowerCase() === 'zh-cn');
  return zhCnExact ?? localZhCn[0];
}

export class BrowserSpeechAdapter implements SpeechAdapter {
  private synth: SpeechSynthesis | null;
  private voices: SpeechSynthesisVoice[] = [];
  private listeners = new Set<(avail: SpeechAvailability) => void>();
  private boundVoicesChanged: (() => void) | null = null;
  private hasReceivedVoicesEvent = false;

  constructor() {
    this.synth =
      typeof window !== 'undefined' &&
      'speechSynthesis' in window &&
      typeof window.SpeechSynthesisUtterance !== 'undefined'
        ? window.speechSynthesis
        : null;

    if (this.synth) {
      this.refreshVoices();
      this.boundVoicesChanged = () => {
        this.hasReceivedVoicesEvent = true;
        this.refreshVoices();
      };
      this.synth.addEventListener?.('voiceschanged', this.boundVoicesChanged);
    }
  }

  private refreshVoices(): void {
    if (!this.synth) return;
    try {
      const list = this.synth.getVoices();
      if (Array.isArray(list)) {
        this.voices = list;
      }
    } catch {
      this.voices = [];
    }
    this.notify();
  }

  private notify(): void {
    const avail = this.getAvailability();
    for (const listener of this.listeners) {
      listener(avail);
    }
  }

  getAvailability(): SpeechAvailability {
    if (!this.synth) {
      return {
        supported: false,
        ready: false,
        selectedVoice: null,
        reason: '当前浏览器不支持 Web Speech 语音合成，仍可完整浏览字幕与时间轴。',
      };
    }

    const mapped: SpeechVoiceInfo[] = this.voices.map((v) => ({
      name: v.name,
      lang: v.lang,
      localService: Boolean(v.localService),
      voiceURI: v.voiceURI,
    }));

    if (mapped.length === 0) {
      return {
        supported: true,
        ready: false,
        selectedVoice: null,
        reason: this.hasReceivedVoicesEvent
          ? '未检测到可用的本地中文普通话（zh-CN）语音，已禁用试读；字幕不受影响。'
          : '正在等待系统加载本地语音列表（未检测到本地 zh-CN 音色前不可试读）。',
      };
    }

    const selected = selectLocalMandarinVoice(mapped);
    if (!selected) {
      return {
        supported: true,
        ready: false,
        selectedVoice: null,
        reason: '未找到本地普通话音色（需 zh-CN 且 localService 为真，不选用网络语音）。字幕仍完整可用。',
      };
    }

    return {
      supported: true,
      ready: true,
      selectedVoice: selected,
      reason: null,
    };
  }

  subscribeAvailability(listener: (avail: SpeechAvailability) => void): () => void {
    this.listeners.add(listener);
    listener(this.getAvailability());
    return () => {
      this.listeners.delete(listener);
    };
  }

  speak(text: string, callbacks?: SpeakCallbacks): boolean {
    const clean = text.trim();
    if (!clean || !this.synth) return false;

    const avail = this.getAvailability();
    if (!avail.ready || !avail.selectedVoice) {
      return false;
    }

    const nativeVoice =
      this.voices.find((v) => v.voiceURI === avail.selectedVoice?.voiceURI && v.localService) ??
      this.voices.find((v) => v.name === avail.selectedVoice?.name && v.localService);

    if (!nativeVoice) {
      return false;
    }

    try {
      this.synth.cancel();
      const utterance = new SpeechSynthesisUtterance(clean);
      utterance.voice = nativeVoice;
      utterance.lang = nativeVoice.lang || 'zh-CN';
      utterance.rate = 1.0;
      utterance.pitch = 1.0;

      utterance.onstart = () => {
        callbacks?.onStart?.();
      };
      utterance.onend = () => {
        callbacks?.onEnd?.();
      };
      utterance.onerror = (ev) => {
        callbacks?.onError?.(ev.error || 'speech_error');
      };

      this.synth.speak(utterance);
      return true;
    } catch {
      callbacks?.onError?.('speak_exception');
      return false;
    }
  }

  cancel(): void {
    try {
      this.synth?.cancel();
    } catch {
      // ignore
    }
  }

  dispose(): void {
    this.cancel();
    if (this.synth && this.boundVoicesChanged) {
      this.synth.removeEventListener?.('voiceschanged', this.boundVoicesChanged);
    }
    this.listeners.clear();
  }
}

/**
 * Controller coordinating manual one-line test speech and 1x follow-reading:
 * - Tracks session owner ('manual' | 'follow' | null) so follow-read ticks NEVER cancel
 *   an active manual testSpeakLine session.
 * - Explicit stop, document hidden, seek, or programme end always advance generation,
 *   cancel the adapter, clear owner, and turn off the mic indicator before any new onStart.
 */
export class SpeechFollowController {
  private adapter: SpeechAdapter;
  private generation = 0;
  private owner: SpeechSessionOwner = null;
  private spokenCueIds = new Set<string>();
  private activeCueId: string | null = null;
  private activeCueHideMs: number | null = null;
  private isSpeakingNow = false;
  private onSpeakingChange: (speaking: boolean) => void;

  constructor(adapter: SpeechAdapter, onSpeakingChange: (speaking: boolean) => void) {
    this.adapter = adapter;
    this.onSpeakingChange = onSpeakingChange;
  }

  private setSpeaking(val: boolean): void {
    if (this.isSpeakingNow !== val) {
      this.isSpeakingNow = val;
      this.onSpeakingChange(val);
    }
  }

  getSpeaking(): boolean {
    return this.isSpeakingNow;
  }

  getOwner(): SpeechSessionOwner {
    return this.owner;
  }

  stopAndInvalidate(resetHistory = false): void {
    this.generation += 1;
    this.owner = null;
    this.activeCueId = null;
    this.activeCueHideMs = null;
    this.adapter.cancel();
    this.setSpeaking(false);
    if (resetHistory) {
      this.spokenCueIds.clear();
    }
  }

  /**
   * Test a single dialogue line on demand ("试听一句").
   * Takes ownership ('manual') so follow-read syncFrame will not cancel it.
   */
  testSpeakLine(text: string): boolean {
    this.stopAndInvalidate(false);
    const gen = this.generation;
    this.owner = 'manual';
    const started = this.adapter.speak(text, {
      onStart: () => {
        if (gen !== this.generation) return;
        this.setSpeaking(true);
      },
      onEnd: () => {
        if (gen !== this.generation) return;
        this.owner = null;
        this.setSpeaking(false);
      },
      onError: () => {
        if (gen !== this.generation) return;
        this.owner = null;
        this.setSpeaking(false);
      },
    });
    if (!started) {
      this.owner = null;
      this.setSpeaking(false);
    }
    return started;
  }

  /**
   * Called from demo tick while playing. Never alters the programme clock
   * and never preempts an active 'manual' testSpeakLine session.
   */
  syncFrame(params: {
    enabled: boolean;
    isPlaying: boolean;
    speed: PlaybackSpeed;
    isHidden: boolean;
    timeMs: number;
    activeCaption: CaptionCue | null;
    nextCaptionStartMs: number | null;
  }): void {
    const { enabled, isPlaying, speed, isHidden, timeMs, activeCaption, nextCaptionStartMs } = params;

    // Tab hidden always stops any speech regardless of owner
    if (isHidden) {
      if (this.owner !== null || this.isSpeakingNow) {
        this.stopAndInvalidate(false);
      }
      return;
    }

    // Manual preview owns the speech session until it ends or is explicitly stopped
    if (this.owner === 'manual') {
      return;
    }

    if (!enabled || !isPlaying || speed !== 1) {
      if (this.owner === 'follow' || this.activeCueId !== null) {
        this.stopAndInvalidate(false);
      }
      return;
    }

    // Cancel late follow speech if we passed the cue hide window or reached next cue
    if (
      this.owner === 'follow' &&
      this.activeCueId !== null &&
      ((this.activeCueHideMs !== null && timeMs >= this.activeCueHideMs) ||
        (nextCaptionStartMs !== null && timeMs >= nextCaptionStartMs))
    ) {
      this.stopAndInvalidate(false);
    }

    if (!activeCaption) {
      return;
    }

    if (this.spokenCueIds.has(activeCaption.id)) {
      return;
    }

    if (timeMs >= activeCaption.spokenEndMs) {
      this.spokenCueIds.add(activeCaption.id);
      return;
    }

    this.spokenCueIds.add(activeCaption.id);
    this.generation += 1;
    const gen = this.generation;
    this.owner = 'follow';
    this.activeCueId = activeCaption.id;
    this.activeCueHideMs = activeCaption.hideMs;
    this.setSpeaking(false);

    const started = this.adapter.speak(activeCaption.text, {
      onStart: () => {
        if (gen !== this.generation) return;
        this.setSpeaking(true);
      },
      onEnd: () => {
        if (gen !== this.generation) return;
        this.owner = null;
        this.activeCueId = null;
        this.activeCueHideMs = null;
        this.setSpeaking(false);
      },
      onError: () => {
        if (gen !== this.generation) return;
        this.owner = null;
        this.activeCueId = null;
        this.activeCueHideMs = null;
        this.setSpeaking(false);
      },
    });

    if (!started) {
      this.owner = null;
      this.activeCueId = null;
      this.activeCueHideMs = null;
      this.setSpeaking(false);
    }
  }
}
