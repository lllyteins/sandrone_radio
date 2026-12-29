import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  computeLiveTargetSec,
  decideDriftAction,
  syncLiveClock,
  type LiveCueItem,
  type LiveNowResponse,
  type LivePublicEvent,
  type LiveScheduleResponse,
} from './engine/liveClock';
import { computeTimelineSnapshot } from './engine/timeline';
import { STAGE_MEDIA_CONFIG } from './config/stageMedia';
import type { ProgrammeDataset, ProgrammeEvent, ViewMode } from './types/radio';
import { Stage } from './components/Stage';
import { TopBar } from './components/TopBar';
import { Caption } from './components/Caption';
import {
  LiveReceiver,
  type RoomAudioSettings,
  type SleepTimerMinutes,
} from './components/LiveReceiver';
import { PanelShell, type MobileSheetState } from './components/PanelShell';

const LIVE_PREFS_KEY = 'sandrone_radio_live_prefs_v2';

interface LiveSavedPrefs {
  volume: number;
  viewMode: ViewMode;
  desktopScheduleOpen: boolean;
  desktopIndexOpen: boolean;
  roomAudio: RoomAudioSettings;
}

const DEFAULT_ROOM_AUDIO: RoomAudioSettings = {
  radioOnly: true,
  roomVolume: 0.45,
  foleyEnabled: false,
  fireAmbienceEnabled: false,
  keepFireWhenPaused: false,
};

function loadLivePrefs(): LiveSavedPrefs {
  const defaults: LiveSavedPrefs = {
    volume: 0.85,
    viewMode: 'standard',
    desktopScheduleOpen: true,
    desktopIndexOpen: true,
    roomAudio: DEFAULT_ROOM_AUDIO,
  };
  try {
    const raw = localStorage.getItem(LIVE_PREFS_KEY);
    if (!raw) return defaults;
    const p = JSON.parse(raw) as Partial<LiveSavedPrefs>;
    return {
      volume: typeof p.volume === 'number' ? Math.max(0, Math.min(1, p.volume)) : 0.85,
      viewMode: p.viewMode === 'focus' || p.viewMode === 'standard' ? p.viewMode : 'standard',
      desktopScheduleOpen: typeof p.desktopScheduleOpen === 'boolean' ? p.desktopScheduleOpen : true,
      desktopIndexOpen: typeof p.desktopIndexOpen === 'boolean' ? p.desktopIndexOpen : true,
      roomAudio: { ...DEFAULT_ROOM_AUDIO, ...(p.roomAudio ?? {}) },
    };
  } catch {
    return defaults;
  }
}

function getViewportClass() {
  if (typeof window === 'undefined') {
    return { isDesktopDual: true, isMobile: false, isPortrait: false, isShortScreen: false };
  }
  const w = window.innerWidth;
  const h = window.innerHeight;
  return {
    isDesktopDual: w >= 1200 && h >= 700,
    isMobile: w < 640,
    isPortrait: h > w,
    isShortScreen: h < 580,
  };
}

function isTextInputElement(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
  return target.isContentEditable;
}

function isNativeButtonElement(target: EventTarget | null): boolean {
  return target instanceof HTMLElement && (target.tagName === 'BUTTON' || target.tagName === 'A');
}

async function fetchJson<T>(url: string): Promise<T> {
  const res = await fetch(url, { cache: 'no-store' });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return (await res.json()) as T;
}

/**
 * Format exact Asia/Shanghai station clock from epoch milliseconds.
 * Never hardcodes 23:12:45 — evening 17:36 displays 17:36:xx!
 */
export function formatAsiaShanghaiClock(epochMs: number): { text: string; isNextDay: boolean } {
  try {
    const fmt = new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Asia/Shanghai',
      hour12: false,
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    });
    return { text: fmt.format(new Date(epochMs)), isNextDay: false };
  } catch {
    const d = new Date(epochMs + 8 * 3600 * 1000);
    const hh = String(d.getUTCHours()).padStart(2, '0');
    const mm = String(d.getUTCMinutes()).padStart(2, '0');
    const ss = String(d.getUTCSeconds()).padStart(2, '0');
    return { text: `${hh}:${mm}:${ss}`, isNextDay: false };
  }
}

export function LiveRadioApp() {
  const initialPrefs = useMemo(() => loadLivePrefs(), []);
  const [viewport, setViewport] = useState(getViewportClass);

  const audioRef = useRef<HTMLAudioElement | null>(null);
  const clockOffsetMsRef = useRef<number>(0);
  const dayStartMsRef = useRef<number>(0);
  const durationMsRef = useRef<number>(0);
  const audioTimeMsRef = useRef<number>(0);
  const liveClockMsRef = useRef<number>(0);
  const cuesCoveredUntilMsRef = useRef<number>(-1);
  const cueReqSeqRef = useRef<number>(0);
  const activeRevisionRef = useRef<string | null>(null);

  const [nowMeta, setNowMeta] = useState<LiveNowResponse | null>(null);
  const [scheduleEvents, setScheduleEvents] = useState<LivePublicEvent[]>([]);
  const [cues, setCues] = useState<LiveCueItem[]>([]);

  const [isPlaying, setIsPlaying] = useState(false);
  const [isReplay, setIsReplay] = useState(false);
  const [audioTimeMs, setAudioTimeMs] = useState(0);
  const [liveClockMs, setLiveClockMs] = useState(0);
  const [volume, setVolume] = useState(initialPrefs.volume);
  const [isMasterMuted, setIsMasterMuted] = useState(false);
  const [roomAudio, setRoomAudio] = useState<RoomAudioSettings>(initialPrefs.roomAudio);
  const [sleepMinutes, setSleepMinutes] = useState<SleepTimerMinutes>(0);
  const [sleepRemainingSec, setSleepRemainingSec] = useState<number | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const [viewMode, setViewMode] = useState<ViewMode>(initialPrefs.viewMode);
  const lastNonPureViewRef = useRef<ViewMode>(
    initialPrefs.viewMode === 'focus' ? 'focus' : 'standard'
  );
  const [desktopScheduleOpen, setDesktopScheduleOpen] = useState(initialPrefs.desktopScheduleOpen);
  const [desktopIndexOpen, setDesktopIndexOpen] = useState(initialPrefs.desktopIndexOpen);
  const [compactOpen, setCompactOpen] = useState(false);
  const [mobileSheetState, setMobileSheetState] = useState<MobileSheetState>('closed');
  const [compactTab, setCompactTab] = useState<'schedule' | 'index'>('schedule');
  const panelTriggerRef = useRef<HTMLButtonElement | null>(null);

  const isPlayingRef = useRef(isPlaying);
  const isReplayRef = useRef(isReplay);
  isPlayingRef.current = isPlaying;
  isReplayRef.current = isReplay;
  audioTimeMsRef.current = audioTimeMs;
  liveClockMsRef.current = liveClockMs;

  useEffect(() => {
    try {
      const payload: LiveSavedPrefs = {
        volume,
        viewMode: viewMode === 'pure' ? lastNonPureViewRef.current : viewMode,
        desktopScheduleOpen,
        desktopIndexOpen,
        roomAudio,
      };
      localStorage.setItem(LIVE_PREFS_KEY, JSON.stringify(payload));
    } catch {
      // ignore
    }
  }, [volume, viewMode, desktopScheduleOpen, desktopIndexOpen, roomAudio]);

  useEffect(() => {
    const onResize = () => setViewport(getViewportClass());
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  // Apply programme volume & master mute to persistent <audio>
  useEffect(() => {
    if (audioRef.current) {
      audioRef.current.volume = isMasterMuted ? 0 : volume;
      audioRef.current.muted = isMasterMuted;
    }
  }, [volume, isMasterMuted]);

  /**
   * Fetch cues proactively with monotonic sequence guard so out-of-order responses
   * NEVER overwrite a newer revision or window.
   */
  const fetchCuesWindow = useCallback(async (rev: string, centerMs: number) => {
    const seq = ++cueReqSeqRef.current;
    try {
      const fromMs = Math.max(0, Math.floor(centerMs - 15_000));
      const toMs = Math.floor(centerMs + 60_000);
      const res = await fetchJson<{ revision: string; toMs: number; cues: LiveCueItem[] }>(
        `/api/v1/cues?rev=${encodeURIComponent(rev)}&fromMs=${fromMs}&toMs=${toMs}`
      );
      if (seq !== cueReqSeqRef.current || activeRevisionRef.current !== rev) {
        return;
      }
      cuesCoveredUntilMsRef.current = res.toMs;
      setCues(res.cues);
    } catch {
      // ignore transient cue fetch error
    }
  }, []);

  /**
   * Load all paginated schedule pages (supports >50 events cleanly across 24h days).
   */
  const fetchAllSchedulePages = useCallback(async (serviceDate: string, rev: string) => {
    const allItems: LivePublicEvent[] = [];
    let cursor: number | null = 0;
    let guard = 0;
    while (cursor !== null && guard < 20) {
      guard += 1;
      const page: LiveScheduleResponse = await fetchJson<LiveScheduleResponse>(
        `/api/v1/schedule?day=${encodeURIComponent(serviceDate)}&rev=${encodeURIComponent(rev)}&cursor=${cursor}&limit=100`
      );
      allItems.push(...page.items);
      cursor = page.nextCursor;
    }
    if (activeRevisionRef.current === rev) {
      setScheduleEvents(allItems);
    }
  }, []);

  const refreshFromServer = useCallback(
    async (samples = 3) => {
      try {
        const synced = await syncLiveClock(
          () => fetchJson<LiveNowResponse>('/api/v1/now'),
          samples
        );
        const data = synced.nowData;
        clockOffsetMsRef.current = synced.clockOffsetMs;
        activeRevisionRef.current = data.revision;
        setNowMeta(data);
        setErrorMessage(null);

        if (data.mode !== 'offline' && data.dayStartMs !== null && data.revision) {
          dayStartMsRef.current = data.dayStartMs;
          durationMsRef.current = data.durationMs;
          const targetSec = computeLiveTargetSec(
            data.dayStartMs,
            data.durationMs,
            synced.clockOffsetMs,
            performance.now()
          );
          const targetMs = Math.round(targetSec * 1000);
          liveClockMsRef.current = targetMs;
          setLiveClockMs(targetMs);
          if (!isPlayingRef.current && !isReplayRef.current) {
            audioTimeMsRef.current = targetMs;
            setAudioTimeMs(targetMs);
          }

          await fetchAllSchedulePages(data.serviceDate ?? '', data.revision);
          await fetchCuesWindow(data.revision, targetMs);
        }
      } catch {
        activeRevisionRef.current = null;
        setNowMeta({
          serverNowMs: Date.now(),
          serviceDate: null,
          zone: 'Asia/Shanghai',
          dayStartMs: null,
          dayEndMs: null,
          revision: null,
          mode: 'offline',
          mediaUrl: null,
          durationMs: 0,
          current: null,
          next: null,
          windowCursor: 0,
        });
        setErrorMessage('未能连接到电台服务，请检查本地 NAS 服务是否已启动。');
      }
    },
    [fetchAllSchedulePages, fetchCuesWindow]
  );

  useEffect(() => {
    void refreshFromServer(3);
  }, [refreshFromServer]);

  /**
   * Stable 1Hz station clock & proactive cue renewal:
   * NEVER depends on `audioTimeMs` so high-frequency `timeupdate` events NEVER tear down the timer!
   */
  useEffect(() => {
    const id = window.setInterval(() => {
      const rev = activeRevisionRef.current;
      if (!rev || !dayStartMsRef.current || !durationMsRef.current) return;

      const targetSec = computeLiveTargetSec(
        dayStartMsRef.current,
        durationMsRef.current,
        clockOffsetMsRef.current,
        performance.now()
      );
      const targetMs = Math.round(targetSec * 1000);
      liveClockMsRef.current = targetMs;
      setLiveClockMs(targetMs);

      const audio = audioRef.current;
      if (!isReplayRef.current && isPlayingRef.current && audio && audio.readyState >= 2) {
        const decision = decideDriftAction(audio.currentTime, targetSec);
        if (decision === 'hard-resync' || decision === 'soft-resync') {
          audio.currentTime = targetSec;
          audioTimeMsRef.current = targetMs;
          setAudioTimeMs(targetMs);
        }
      }
      if (!isPlayingRef.current && !isReplayRef.current) {
        audioTimeMsRef.current = targetMs;
        setAudioTimeMs(targetMs);
      }

      // Renew cues strictly before server's anti-spoiler cutoff (`toMs`) so there is ZERO gap!
      const curMs = isPlayingRef.current ? audioTimeMsRef.current : targetMs;
      if (curMs >= cuesCoveredUntilMsRef.current - 3_000) {
        void fetchCuesWindow(rev, curMs);
      }
    }, 1000);
    return () => window.clearInterval(id);
  }, [fetchCuesWindow]);

  // Visibility / pageshow resync (ONLY in live sync mode)
  useEffect(() => {
    const onWake = () => {
      if (document.hidden) return;
      if (!isReplayRef.current && nowMeta?.mode !== 'offline') {
        void refreshFromServer(1).then(() => {
          const audio = audioRef.current;
          if (audio && isPlayingRef.current && !isReplayRef.current && dayStartMsRef.current) {
            const targetSec = computeLiveTargetSec(
              dayStartMsRef.current,
              durationMsRef.current,
              clockOffsetMsRef.current,
              performance.now()
            );
            if (decideDriftAction(audio.currentTime, targetSec) !== 'ignore') {
              audio.currentTime = targetSec;
            }
          }
        });
      }
    };
    document.addEventListener('visibilitychange', onWake);
    window.addEventListener('pageshow', onWake);
    return () => {
      document.removeEventListener('visibilitychange', onWake);
      window.removeEventListener('pageshow', onWake);
    };
  }, [nowMeta?.mode, refreshFromServer]);

  // Sleep timer silences ALL 3 buses upon expiration
  useEffect(() => {
    if (sleepMinutes === 0 || sleepRemainingSec === null) return;
    const id = window.setInterval(() => {
      setSleepRemainingSec((prev) => {
        if (prev === null) return null;
        if (prev <= 1) {
          audioRef.current?.pause();
          setIsPlaying(false);
          setIsMasterMuted(true);
          setSleepMinutes(0);
          return null;
        }
        return prev - 1;
      });
    }, 1000);
    return () => window.clearInterval(id);
  }, [sleepMinutes, sleepRemainingSec]);

  // Drive captions & UI strictly from actual audio.currentTime
  useEffect(() => {
    const audio = audioRef.current;
    if (!audio) return;
    const onTimeUpdate = () => {
      const ms = Math.round(audio.currentTime * 1000);
      audioTimeMsRef.current = ms;
      setAudioTimeMs(ms);
    };
    const onPlay = () => {
      setIsPlaying(true);
      setErrorMessage(null);
    };
    const onPause = () => setIsPlaying(false);
    const onEnded = () => {
      if (!isReplayRef.current) {
        // Refresh from server cleanly for midnight rollover or loop boundary
        void refreshFromServer(1).then(() => {
          if (dayStartMsRef.current && audioRef.current) {
            const targetSec = computeLiveTargetSec(
              dayStartMsRef.current,
              durationMsRef.current,
              clockOffsetMsRef.current,
              performance.now()
            );
            audioRef.current.currentTime = targetSec;
            audioRef.current.play().catch(() => setIsPlaying(false));
          }
        });
      } else {
        setIsPlaying(false);
      }
    };
    const onError = () => {
      setIsPlaying(false);
      setErrorMessage('音频流加载中断，请点击重试恢复收听。');
    };
    audio.addEventListener('timeupdate', onTimeUpdate);
    audio.addEventListener('play', onPlay);
    audio.addEventListener('pause', onPause);
    audio.addEventListener('ended', onEnded);
    audio.addEventListener('error', onError);
    return () => {
      audio.removeEventListener('timeupdate', onTimeUpdate);
      audio.removeEventListener('play', onPlay);
      audio.removeEventListener('pause', onPause);
      audio.removeEventListener('ended', onEnded);
      audio.removeEventListener('error', onError);
    };
  }, [refreshFromServer]);

  const handleTogglePlay = useCallback(() => {
    const audio = audioRef.current;
    if (!audio || !nowMeta || nowMeta.mode === 'offline' || !nowMeta.mediaUrl) return;

    if (!audio.paused) {
      audio.pause();
      const pausedMs = Math.round(audio.currentTime * 1000);
      audioTimeMsRef.current = pausedMs;
      setAudioTimeMs(pausedMs);
      setIsReplay(true);
      setIsPlaying(false);
      return;
    }

    if (isMasterMuted) setIsMasterMuted(false);

    const seekTargetSec = isReplayRef.current
      ? audioTimeMsRef.current / 1000
      : computeLiveTargetSec(
          dayStartMsRef.current,
          durationMsRef.current,
          clockOffsetMsRef.current,
          performance.now()
        );

    const startPlayback = () => {
      try {
        if (Math.abs(audio.currentTime - seekTargetSec) > 0.25) {
          audio.currentTime = seekTargetSec;
        }
      } catch {
        // will seek on loadedmetadata
      }
      audio
        .play()
        .then(() => {
          setIsPlaying(true);
          setErrorMessage(null);
        })
        .catch(() => {
          setIsPlaying(false);
          setErrorMessage('浏览器拦截了自动播放，请再次点击「打开收音机」开始收听。');
        });
    };

    if (audio.readyState >= 1) {
      startPlayback();
    } else {
      const onLoaded = () => {
        audio.removeEventListener('loadedmetadata', onLoaded);
        try {
          audio.currentTime = seekTargetSec;
        } catch {
          // ignore
        }
      };
      audio.addEventListener('loadedmetadata', onLoaded);
      startPlayback();
    }
  }, [nowMeta, isMasterMuted]);

  const handleReturnToLive = useCallback(() => {
    const audio = audioRef.current;
    if (!audio || !dayStartMsRef.current) return;
    setIsReplay(false);
    const targetSec = computeLiveTargetSec(
      dayStartMsRef.current,
      durationMsRef.current,
      clockOffsetMsRef.current,
      performance.now()
    );
    const targetMs = Math.round(targetSec * 1000);
    try {
      audio.currentTime = targetSec;
    } catch {
      // ignore
    }
    audioTimeMsRef.current = targetMs;
    setAudioTimeMs(targetMs);
    audio.play().catch(() => {
      setErrorMessage('请点击「打开收音机」继续同步收听。');
    });
  }, []);

  /**
   * Anti-spoiler replay seek: NEVER allows seeking past the current live station position!
   */
  const handleSeekReplay = useCallback(
    (ms: number) => {
      const maxAllowed = Math.max(0, liveClockMsRef.current);
      const clamped = Math.max(0, Math.min(maxAllowed, ms));
      setIsReplay(true);
      audioTimeMsRef.current = clamped;
      setAudioTimeMs(clamped);
      if (audioRef.current) {
        try {
          audioRef.current.currentTime = clamped / 1000;
        } catch {
          // ignore
        }
      }
      if (activeRevisionRef.current) {
        void fetchCuesWindow(activeRevisionRef.current, clamped);
      }
    },
    [fetchCuesWindow]
  );

  const handleJumpToEvent = useCallback(
    (ev: ProgrammeEvent) => {
      if (ev.startMs > liveClockMsRef.current) {
        return; // Strictly block jumping to unbroadcast future events
      }
      handleSeekReplay(ev.startMs);
      const audio = audioRef.current;
      if (audio && audio.paused) {
        audio.play().catch(() => {});
      }
    },
    [handleSeekReplay]
  );

  const handleCycleSleepTimer = useCallback(() => {
    const order: SleepTimerMinutes[] = [0, 15, 30, 60];
    const next = order[(order.indexOf(sleepMinutes) + 1) % order.length];
    setSleepMinutes(next);
    setSleepRemainingSec(next > 0 ? next * 60 : null);
  }, [sleepMinutes]);

  useEffect(() => {
    if (typeof navigator === 'undefined' || !('mediaSession' in navigator)) return;
    const ms = navigator.mediaSession;
    ms.setActionHandler('play', () => handleTogglePlay());
    ms.setActionHandler('pause', () => {
      if (audioRef.current && !audioRef.current.paused) handleTogglePlay();
    });
    ms.setActionHandler('seekforward', () => handleReturnToLive());
    return () => {
      ms.setActionHandler('play', null);
      ms.setActionHandler('pause', null);
      ms.setActionHandler('seekforward', null);
    };
  }, [handleTogglePlay, handleReturnToLive]);

  const handleChangeViewMode = useCallback((next: ViewMode) => {
    if (next !== 'pure') lastNonPureViewRef.current = next;
    setViewMode(next);
  }, []);

  const handleExitPureView = useCallback(() => {
    setViewMode(lastNonPureViewRef.current);
  }, []);

  const handleCloseCompact = useCallback(() => {
    setCompactOpen(false);
    setMobileSheetState('closed');
    requestAnimationFrame(() => panelTriggerRef.current?.focus());
  }, []);

  const handleToggleTopScheduleButton = useCallback(() => {
    if (viewport.isDesktopDual) {
      setDesktopScheduleOpen((v) => !v);
    } else if (viewport.isMobile) {
      setMobileSheetState((prev) =>
        prev === 'closed' ? (viewport.isShortScreen ? 'full' : 'half') : 'closed'
      );
    } else {
      setCompactOpen((v) => !v);
    }
  }, [viewport.isDesktopDual, viewport.isMobile, viewport.isShortScreen]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || e.metaKey || e.ctrlKey || e.altKey) return;

      if (e.key === 'Escape') {
        if (viewMode === 'pure') {
          e.preventDefault();
          handleExitPureView();
        } else if (viewport.isMobile && mobileSheetState !== 'closed') {
          e.preventDefault();
          handleCloseCompact();
        } else if (!viewport.isDesktopDual && compactOpen) {
          e.preventDefault();
          handleCloseCompact();
        }
        return;
      }

      if (isTextInputElement(e.target)) return;

      if (e.key === 'q' || e.key === 'Q') {
        e.preventDefault();
        if (viewMode === 'pure') {
          handleExitPureView();
          if (viewport.isDesktopDual) setDesktopScheduleOpen(true);
          else if (viewport.isMobile) setMobileSheetState(viewport.isShortScreen ? 'full' : 'half');
          else setCompactOpen(true);
        } else {
          handleToggleTopScheduleButton();
        }
        return;
      }

      if (e.code === 'Space') {
        if (isNativeButtonElement(e.target)) return;
        e.preventDefault();
        handleTogglePlay();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [
    viewMode,
    viewport.isDesktopDual,
    viewport.isMobile,
    viewport.isShortScreen,
    mobileSheetState,
    compactOpen,
    handleExitPureView,
    handleCloseCompact,
    handleToggleTopScheduleButton,
    handleTogglePlay,
  ]);

  const liveDataset: ProgrammeDataset = useMemo(
    () => ({
      mode: 'hour-20261229',
      namespace: 'hr',
      title: '第七频段 · 家庭电台',
      subtitle: nowMeta?.serviceDate ? `${nowMeta.serviceDate} · 预编排` : '本地电台',
      badge: nowMeta?.mode === 'evergreen' ? '常备节目' : '正在播出',
      durationMs: nowMeta?.durationMs || 0,
      startClockSeconds: 0,
      segmentBoundariesMs: scheduleEvents.map((e) => e.startMs),
      events: scheduleEvents.map((ev) => ({
        id: ev.id,
        code: '',
        kind: ev.kind,
        title: ev.title,
        subtitle: ev.subtitle ?? undefined,
        stationTime: ev.stationTime,
        startMs: ev.startMs,
        endMs: ev.endMs,
        teaser: ev.teaser ?? undefined,
        credit: ev.credit,
        isSpecial: ev.isSpecial,
        spokenLines: ev.spokenLines,
      })),
      captions: cues,
      soundCues: [],
    }),
    [nowMeta, scheduleEvents, cues]
  );

  const snapshot = useMemo(
    () => computeTimelineSnapshot(liveDataset, audioTimeMs),
    [liveDataset, audioTimeMs]
  );

  const currentPublicEvent =
    scheduleEvents.find((e) => audioTimeMs >= e.startMs && audioTimeMs < e.endMs) ??
    nowMeta?.current ??
    null;
  const currentIdx = currentPublicEvent
    ? scheduleEvents.findIndex((e) => e.id === currentPublicEvent.id)
    : -1;
  const nextPublicEvent =
    currentIdx >= 0 && currentIdx + 1 < scheduleEvents.length
      ? scheduleEvents[currentIdx + 1]
      : nowMeta?.next ?? null;

  const behindMs = Math.max(0, liveClockMs - audioTimeMs);

  // True Asia/Shanghai station clock from server dayStartMs + audioTimeMs (never hardcoded 23:12:45!)
  const stationEpochMs =
    nowMeta && nowMeta.dayStartMs !== null
      ? nowMeta.dayStartMs + audioTimeMs
      : Date.now();
  const stationClock = formatAsiaShanghaiClock(stationEpochMs);

  // Bus-2 embedded stage audio gating: muted by default, ducks during speech, suppressed in protected windows
  const stageVariant = viewport.isPortrait ? STAGE_MEDIA_CONFIG.mobile : STAGE_MEDIA_CONFIG.desktop;
  const inProtectedQuietWindow =
    (audioTimeMs >= 25_000 && audioTimeMs < 31_000) ||
    (audioTimeMs >= 64_000 && audioTimeMs < 69_000) ||
    (audioTimeMs >= 75_000 && audioTimeMs < 81_000);
  const stageAudioAllowed =
    !isMasterMuted &&
    !roomAudio.radioOnly &&
    roomAudio.foleyEnabled &&
    stageVariant.audioMode !== 'muted' &&
    (isPlaying || roomAudio.keepFireWhenPaused) &&
    !inProtectedQuietWindow;
  const effectiveStageVol = stageAudioAllowed
    ? roomAudio.roomVolume * (snapshot.isCaptionVoiceWindow ? 0.35 : 1.0)
    : 0;

  const isBgInert = viewport.isMobile && mobileSheetState === 'full';
  const isCompactAnyOpen = viewport.isMobile ? mobileSheetState !== 'closed' : compactOpen;

  return (
    <div
      className={`radio-app radio-app--live radio-app--view-${viewMode} ${
        viewport.isDesktopDual ? 'is-desktop-dual' : viewport.isMobile ? 'is-mobile' : 'is-compact'
      }`}
    >
      <audio
        ref={audioRef}
        src={nowMeta?.mediaUrl ?? undefined}
        preload="metadata"
        playsInline
      />

      <div className="radio-bg-layer" inert={isBgInert || undefined}>
        <Stage
          isPortrait={viewport.isPortrait}
          isPureView={viewMode === 'pure'}
          onExitPureView={handleExitPureView}
          stageAudioEnabled={stageAudioAllowed}
          stageAudioVolume={effectiveStageVol}
        />

        {viewMode !== 'pure' && (
          <div className="hud-layer">
            <TopBar
              stationClockText={stationClock.text}
              isNextDay={stationClock.isNextDay}
              viewMode={viewMode}
              onChangeViewMode={handleChangeViewMode}
              showPanelToggle={!viewport.isDesktopDual}
              isPanelOpen={isCompactAnyOpen}
              onTogglePanel={handleToggleTopScheduleButton}
              panelTriggerRef={panelTriggerRef}
            />

            <div className="receiver-dock">
              <Caption
                activeCaption={snapshot.activeCaption}
                isCaptionVoiceWindow={snapshot.isCaptionVoiceWindow}
                activeSoundCues={[]}
                showSoundCues={false}
                isMicSpeaking={isPlaying && snapshot.isCaptionVoiceWindow}
                isEnded={false}
              />
              <LiveReceiver
                mode={nowMeta?.mode ?? 'offline'}
                isReplay={isReplay}
                behindMs={behindMs}
                isPlaying={isPlaying}
                currentEvent={currentPublicEvent}
                nextEvent={nextPublicEvent}
                currentTimeMs={audioTimeMs}
                maxSeekMs={liveClockMs}
                durationMs={nowMeta?.durationMs ?? 0}
                isSpeaking={isPlaying && snapshot.isCaptionVoiceWindow}
                volume={volume}
                isMasterMuted={isMasterMuted}
                roomAudio={roomAudio}
                stageAudioMode={stageVariant.audioMode}
                stageIncludesFire={stageVariant.includesFireAudio}
                sleepMinutes={sleepMinutes}
                sleepRemainingSec={sleepRemainingSec}
                errorMessage={errorMessage}
                onTogglePlay={handleTogglePlay}
                onReturnToLive={handleReturnToLive}
                onSeekReplay={handleSeekReplay}
                onVolumeChange={(v) => {
                  setVolume(v);
                  if (v > 0 && isMasterMuted) setIsMasterMuted(false);
                }}
                onToggleMasterMute={() => setIsMasterMuted((m) => !m)}
                onUpdateRoomAudio={(patch) => setRoomAudio((prev) => ({ ...prev, ...patch }))}
                onCycleSleepTimer={handleCycleSleepTimer}
                onRetryConnection={() => void refreshFromServer(3)}
                onOpenSchedule={handleToggleTopScheduleButton}
              />
            </div>
          </div>
        )}
      </div>

      <PanelShell
        isDesktopDual={viewport.isDesktopDual}
        isMobile={viewport.isMobile}
        isShortScreen={viewport.isShortScreen}
        viewMode={viewMode}
        desktopScheduleOpen={desktopScheduleOpen}
        desktopIndexOpen={desktopIndexOpen}
        onToggleDesktopSchedule={() => setDesktopScheduleOpen((v) => !v)}
        onToggleDesktopIndex={() => setDesktopIndexOpen((v) => !v)}
        compactOpen={compactOpen}
        mobileSheetState={mobileSheetState}
        compactTab={compactTab}
        onChangeCompactTab={setCompactTab}
        onSetMobileSheetState={setMobileSheetState}
        onCloseCompact={handleCloseCompact}
        dataset={liveDataset}
        snapshot={snapshot}
        currentMode="hour-20261229"
        isPlaying={isPlaying}
        isLiveRadio
        isBehindLive={isReplay}
        onTogglePlay={handleTogglePlay}
        onJumpToEvent={handleJumpToEvent}
        onJumpToHourEvent={handleJumpToEvent}
        onReturnToLive={handleReturnToLive}
      />
    </div>
  );
}
