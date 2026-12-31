import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  computeCycleAwareBehindMs,
  computeLiveTargetSec,
  decideDriftAction,
  resolveDualTrackDisplay,
  syncLiveClock,
  type LiveCueItem,
  type LiveMixWindow,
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
    // Default collapsed to edge tabs on first visit so character, book, and fireplace flame stay unobstructed
    desktopScheduleOpen: false,
    desktopIndexOpen: false,
    roomAudio: DEFAULT_ROOM_AUDIO,
  };
  try {
    const raw = localStorage.getItem(LIVE_PREFS_KEY);
    if (!raw) return defaults;
    const p = JSON.parse(raw) as Partial<LiveSavedPrefs>;
    return {
      volume: typeof p.volume === 'number' ? Math.max(0, Math.min(1, p.volume)) : 0.85,
      viewMode: p.viewMode === 'focus' || p.viewMode === 'standard' ? p.viewMode : 'standard',
      desktopScheduleOpen: typeof p.desktopScheduleOpen === 'boolean' ? p.desktopScheduleOpen : false,
      desktopIndexOpen: typeof p.desktopIndexOpen === 'boolean' ? p.desktopIndexOpen : false,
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
  const cuesCoveredFromMsRef = useRef<number>(-1);
  const cuesCoveredUntilMsRef = useRef<number>(-1);
  const cueReqSeqRef = useRef<number>(0);
  const cueInFlightRef = useRef<boolean>(false);
  const cueBackoffUntilMsRef = useRef<number>(0);
  const nowReqSeqRef = useRef<number>(0);
  const actionGenRef = useRef<number>(0);
  const hasEverPlayedRef = useRef<boolean>(false);
  const activeRevisionRef = useRef<string | null>(null);
  const activeServiceDateRef = useRef<string | null>(null);
  const activeProgrammeKeyRef = useRef<string | null>(null);
  const playGenRef = useRef<number>(0);
  const nextDayPrefetchedForRef = useRef<string | null>(null);
  const nextDayMetaRef = useRef<LiveNowResponse | null>(null);
  const sleepDeadlineMsRef = useRef<number | null>(null);
  const sleepGenRef = useRef<number>(0);
  const lastEventIdRef = useRef<string | null>(null);

  const [nowMeta, setNowMeta] = useState<LiveNowResponse | null>(null);
  const [scheduleEvents, setScheduleEvents] = useState<LivePublicEvent[]>([]);
  const [mixWindows, setMixWindows] = useState<LiveMixWindow[]>([]);
  const [cues, setCues] = useState<LiveCueItem[]>([]);
  const replayCycleIdRef = useRef<string | null>(null);

  const [isPlaying, setIsPlaying] = useState(false);
  const [isReplay, setIsReplay] = useState(false);
  const [audioTimeMs, setAudioTimeMs] = useState(0);
  const [liveClockMs, setLiveClockMs] = useState(0);
  const [volume, setVolume] = useState(initialPrefs.volume);
  const [isUserMuted, setIsUserMuted] = useState(false);
  const [isSleepSilenced, setIsSleepSilenced] = useState(false);
  const isMasterMuted = isUserMuted || isSleepSilenced;
  const [roomAudio, setRoomAudio] = useState<RoomAudioSettings>(initialPrefs.roomAudio);
  // Session-only user gesture authorization: saved prefs NEVER unmute video on reload before an explicit click!
  const [hasUserAudioGesture, setHasUserAudioGesture] = useState(false);
  const [videoResumeTrigger, setVideoResumeTrigger] = useState(0);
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

  // Apply programme volume & effective master mute to persistent <audio>
  useEffect(() => {
    if (audioRef.current) {
      audioRef.current.volume = isMasterMuted ? 0 : volume;
      audioRef.current.muted = isMasterMuted;
    }
  }, [volume, isMasterMuted]);

  const checkSleepDeadline = useCallback(() => {
    const deadline = sleepDeadlineMsRef.current;
    if (deadline === null) return false;
    const remMs = deadline - Date.now();
    if (remMs <= 0) {
      sleepDeadlineMsRef.current = null;
      sleepGenRef.current += 1;
      audioRef.current?.pause();
      setIsPlaying(false);
      setIsSleepSilenced(true);
      setSleepMinutes(0);
      setSleepRemainingSec(null);
      return true;
    }
    setSleepRemainingSec(Math.ceil(remMs / 1000));
    return false;
  }, []);

  /**
   * Fetch cues proactively with composite identity (serviceDate|revision|playGen), single-flight guard,
   * and both fromMs/toMs coverage bounds so paused replay cues are NEVER clobbered by live position.
   */
  const fetchCuesWindow = useCallback(async (serviceDate: string, rev: string, centerMs: number, force = false) => {
    if (!force && (cueInFlightRef.current || Date.now() < cueBackoffUntilMsRef.current)) {
      return;
    }
    cueInFlightRef.current = true;
    const seq = ++cueReqSeqRef.current;
    const reqKey = `${serviceDate}|${rev}|${playGenRef.current}`;
    const reqReplayState = isReplayRef.current;
    try {
      const fromMs = Math.max(0, Math.floor(centerMs - 15_000));
      const toMs = Math.floor(centerMs + 60_000);
      const dayParam = serviceDate ? `day=${encodeURIComponent(serviceDate)}&` : '';
      const res = await fetchJson<{ revision: string; fromMs?: number; toMs: number; cues: LiveCueItem[] }>(
        `/api/v1/cues?${dayParam}rev=${encodeURIComponent(rev)}&fromMs=${fromMs}&toMs=${toMs}`
      );
      if (seq !== cueReqSeqRef.current || activeProgrammeKeyRef.current !== reqKey) {
        return;
      }
      // Late live cue response MUST NOT overwrite replay cues if user switched into replay!
      if (!reqReplayState && isReplayRef.current) {
        return;
      }
      cueBackoffUntilMsRef.current = 0;
      const effFrom = typeof res.fromMs === 'number' ? res.fromMs : fromMs;
      // Guard against toMs < fromMs or stale-cycle empty-polling loop (E3)
      const effTo = Math.max(res.toMs, effFrom, centerMs + 5_000);
      cuesCoveredFromMsRef.current = effFrom;
      cuesCoveredUntilMsRef.current = effTo;
      setCues(res.cues);
    } catch {
      // Bounded backoff (2.5s) on transient cue fetch errors so slow networks don't hammer /cues every second
      cueBackoffUntilMsRef.current = Date.now() + 2_500;
    } finally {
      if (seq === cueReqSeqRef.current) {
        cueInFlightRef.current = false;
      }
    }
  }, []);

  /**
   * Load all paginated schedule pages (supports >50 events cleanly across 24h days).
   */
  const fetchAllSchedulePages = useCallback(async (serviceDate: string, rev: string) => {
    const reqKey = `${serviceDate}|${rev}|${playGenRef.current}`;
    const allItems: LivePublicEvent[] = [];
    let cursor: number | null = 0;
    let guard = 0;
    let latestMixWindows: LiveMixWindow[] = [];
    while (cursor !== null && guard < 20) {
      guard += 1;
      const page: LiveScheduleResponse = await fetchJson<LiveScheduleResponse>(
        `/api/v1/schedule?day=${encodeURIComponent(serviceDate)}&rev=${encodeURIComponent(rev)}&cursor=${cursor}&limit=100`
      );
      allItems.push(...page.items);
      if (Array.isArray(page.mixWindows)) {
        latestMixWindows = page.mixWindows;
      }
      cursor = page.nextCursor;
    }
    if (activeProgrammeKeyRef.current === reqKey) {
      setScheduleEvents(allItems);
      setMixWindows(latestMixWindows);
    }
  }, []);

  const refreshFromServer = useCallback(
    async (samples = 3): Promise<LiveNowResponse | null> => {
      const reqSeq = ++nowReqSeqRef.current;
      try {
        const synced = await syncLiveClock(
          () => fetchJson<LiveNowResponse>('/api/v1/now'),
          samples
        );
        if (reqSeq !== nowReqSeqRef.current) return null;
        const data = synced.nowData;
        clockOffsetMsRef.current = synced.clockOffsetMs;

        const svcDate = data.serviceDate ?? '';
        const newKey = data.revision ? `${svcDate}|${data.revision}|${playGenRef.current}` : null;
        if (activeProgrammeKeyRef.current !== newKey) {
          playGenRef.current += 1;
          cuesCoveredUntilMsRef.current = -1;
          nextDayPrefetchedForRef.current = null;
          nextDayMetaRef.current = null;
        }
        const compositeKey = data.revision ? `${svcDate}|${data.revision}|${playGenRef.current}` : null;
        activeRevisionRef.current = data.revision;
        activeServiceDateRef.current = svcDate;
        activeProgrammeKeyRef.current = compositeKey;

        setNowMeta(data);
        if (Array.isArray(data.mixWindows) && data.mixWindows.length > 0) {
          setMixWindows((prev) => (prev.length > 0 ? prev : data.mixWindows ?? []));
        }
        if (!isReplayRef.current && data.cycleId) {
          replayCycleIdRef.current = data.cycleId;
        }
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

          await fetchAllSchedulePages(svcDate, data.revision);
          await fetchCuesWindow(svcDate, data.revision, targetMs, true);
        }
        return data;
      } catch {
        if (reqSeq !== nowReqSeqRef.current) return null;
        // Preserve last good media stream if already playing; only show offline on cold start
        if (!activeRevisionRef.current) {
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
        }
        setErrorMessage('未能连接到电台服务，请检查本地 NAS 服务是否已启动。');
        return null;
      }
    },
    [fetchAllSchedulePages, fetchCuesWindow]
  );

  useEffect(() => {
    void refreshFromServer(3);
  }, [refreshFromServer]);

  /**
   * Stable 1Hz station clock, absolute-deadline sleep timer, midnight pre-fetch & proactive cue renewal:
   * NEVER depends on `audioTimeMs` so high-frequency `timeupdate` events NEVER tear down the timer!
   */
  useEffect(() => {
    const id = window.setInterval(() => {
      if (checkSleepDeadline()) return;

      const rev = activeRevisionRef.current;
      const svcDate = activeServiceDateRef.current ?? '';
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

      // Midnight pre-fetch: within 45s of day end, prefetch /api/v1/next-day metadata (no spoiler script)
      const progKey = activeProgrammeKeyRef.current;
      if (
        !isReplayRef.current &&
        progKey &&
        durationMsRef.current > 0 &&
        durationMsRef.current - targetMs <= 45_000 &&
        nextDayPrefetchedForRef.current !== progKey
      ) {
        nextDayPrefetchedForRef.current = progKey;
        void fetchJson<LiveNowResponse>('/api/v1/next-day')
          .then((nd) => {
            if (activeProgrammeKeyRef.current === progKey) {
              nextDayMetaRef.current = nd;
            }
          })
          .catch(() => {
            // next-day optional; will refresh /now at rollover
          });
      }

      // Renew cues around replay position when in replay (even paused!), or live position otherwise.
      // Check BOTH fromMs and toMs bounds so seeking backwards or resuming after pause always has cues!
      const curMs = isReplayRef.current || isPlayingRef.current ? audioTimeMsRef.current : targetMs;
      if (curMs < cuesCoveredFromMsRef.current || curMs >= cuesCoveredUntilMsRef.current - 3_000) {
        void fetchCuesWindow(svcDate, rev, curMs);
      }
    }, 1000);
    return () => window.clearInterval(id);
  }, [fetchCuesWindow, checkSleepDeadline]);

  // Visibility / pageshow wake: check absolute sleep deadline first, then resync live clock
  useEffect(() => {
    const onWake = () => {
      if (document.hidden) return;
      if (checkSleepDeadline()) return;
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
  }, [nowMeta?.mode, refreshFromServer, checkSleepDeadline]);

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
      hasEverPlayedRef.current = true;
      setIsPlaying(true);
      setErrorMessage(null);
    };
    const onPause = () => setIsPlaying(false);
    const onEnded = () => {
      if (!isReplayRef.current) {
        const mySleepGen = sleepGenRef.current;
        // Midnight rollover: fetch new /now, wait for loadedmetadata on new source, then seek & play
        void refreshFromServer(1).then((nextData) => {
          if (mySleepGen !== sleepGenRef.current) return;
          const el = audioRef.current;
          if (!el || !nextData || nextData.mode === 'offline' || !dayStartMsRef.current) return;
          const seekAndPlay = () => {
            if (mySleepGen !== sleepGenRef.current) return;
            const targetSec = computeLiveTargetSec(
              dayStartMsRef.current,
              durationMsRef.current,
              clockOffsetMsRef.current,
              performance.now()
            );
            try {
              el.currentTime = targetSec;
            } catch {
              // ignore
            }
            el.play().catch(() => setIsPlaying(false));
          };
          if (el.readyState >= 1) {
            seekAndPlay();
          } else {
            const onReady = () => {
              el.removeEventListener('loadedmetadata', onReady);
              seekAndPlay();
            };
            el.addEventListener('loadedmetadata', onReady);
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

    const myActionGen = ++actionGenRef.current;
    setHasUserAudioGesture(true);
    setVideoResumeTrigger((n) => n + 1);

    if (!audio.paused) {
      audio.pause();
      const pausedMs = Math.round(audio.currentTime * 1000);
      audioTimeMsRef.current = pausedMs;
      setAudioTimeMs(pausedMs);
      setIsReplay(true);
      setIsPlaying(false);
      return;
    }

    // Only clear sleep silence on explicit play — NEVER override user-initiated mute (isUserMuted)!
    if (isSleepSilenced) setIsSleepSilenced(false);
    const mySleepGen = sleepGenRef.current;

    const executePlay = (seekTargetSec: number) => {
      if (mySleepGen !== sleepGenRef.current || myActionGen !== actionGenRef.current) return;
      const startPlayback = () => {
        if (mySleepGen !== sleepGenRef.current || myActionGen !== actionGenRef.current) return;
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
            if (mySleepGen !== sleepGenRef.current || myActionGen !== actionGenRef.current) {
              audio.pause();
              return;
            }
            hasEverPlayedRef.current = true;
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
          if (mySleepGen !== sleepGenRef.current || myActionGen !== actionGenRef.current) return;
          try {
            audio.currentTime = seekTargetSec;
          } catch {
            // ignore
          }
        };
        audio.addEventListener('loadedmetadata', onLoaded);
        startPlayback();
      }
    };

    // Idle midnight rollover guard: if opened before midnight (paused) and first played after dayEndMs,
    // refresh /api/v1/now FIRST so we switch to the new service day's currentSrc and align to ~5s!
    const estNowMs = performance.now() + clockOffsetMsRef.current;
    const pastDayEnd =
      !isReplayRef.current &&
      nowMeta.dayEndMs !== null &&
      (estNowMs >= nowMeta.dayEndMs || Date.now() >= nowMeta.dayEndMs);
    if (pastDayEnd) {
      void refreshFromServer(1).then((latest) => {
        if (mySleepGen !== sleepGenRef.current || myActionGen !== actionGenRef.current) return;
        if (!latest || latest.mode === 'offline' || !dayStartMsRef.current) return;
        const freshTargetSec = computeLiveTargetSec(
          dayStartMsRef.current,
          durationMsRef.current,
          clockOffsetMsRef.current,
          performance.now()
        );
        executePlay(freshTargetSec);
      });
      return;
    }

    const seekTargetSec = isReplayRef.current
      ? audioTimeMsRef.current / 1000
      : computeLiveTargetSec(
          dayStartMsRef.current,
          durationMsRef.current,
          clockOffsetMsRef.current,
          performance.now()
        );
    executePlay(seekTargetSec);
  }, [nowMeta, isSleepSilenced, refreshFromServer]);

  const handleReturnToLive = useCallback(() => {
    const audio = audioRef.current;
    if (!audio) return;
    const myActionGen = ++actionGenRef.current;
    setHasUserAudioGesture(true);
    setVideoResumeTrigger((n) => n + 1);
    setIsReplay(false);
    const mySleepGen = sleepGenRef.current;

    // Always refresh /api/v1/now first; guard with actionGenRef so a subsequent Pause or Seek wins!
    void refreshFromServer(1).then((latest) => {
      if (mySleepGen !== sleepGenRef.current || myActionGen !== actionGenRef.current) return;
      if (!latest || latest.mode === 'offline' || !dayStartMsRef.current) return;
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
    });
  }, [refreshFromServer]);

  /**
   * Anti-spoiler replay seek: NEVER allows seeking past the current live station position!
   */
  const handleSeekReplay = useCallback(
    (ms: number) => {
      actionGenRef.current += 1;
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
        void fetchCuesWindow(activeServiceDateRef.current ?? '', activeRevisionRef.current, clamped, true);
      }
    },
    [fetchCuesWindow]
  );

  const handleJumpToEvent = useCallback(
    (ev: ProgrammeEvent) => {
      if (ev.startMs > liveClockMsRef.current) {
        return; // Strictly block jumping to unbroadcast future events
      }
      setHasUserAudioGesture(true);
      setVideoResumeTrigger((n) => n + 1);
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
    if (next > 0) {
      sleepDeadlineMsRef.current = Date.now() + next * 60_000;
      setSleepRemainingSec(next * 60);
    } else {
      sleepDeadlineMsRef.current = null;
      setSleepRemainingSec(null);
    }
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

  const isShortLoop = (nowMeta?.durationMs ?? 0) > 0 && (nowMeta?.durationMs ?? 0) < 86_000_000;
  const dualTrack = useMemo(
    () =>
      resolveDualTrackDisplay(
        scheduleEvents,
        mixWindows.length > 0 ? mixWindows : (nowMeta?.mixWindows ?? []),
        audioTimeMs,
        { isShortLoop }
      ),
    [scheduleEvents, mixWindows, nowMeta?.mixWindows, audioTimeMs, isShortLoop]
  );

  const currentPublicEvent =
    dualTrack.foregroundEvent ?? (scheduleEvents.length === 0 ? (nowMeta?.current ?? null) : null);
  // Strictly use schedule-derived nextEvent (or null at end of 24h day) — NEVER fall back to stale initial /now.next!
  const nextPublicEvent =
    scheduleEvents.length > 0 ? dualTrack.nextEvent : (nowMeta?.next ?? null);

  // Refresh schedule when crossing event boundary so newly-past cards receive spokenLines
  useEffect(() => {
    const evId = currentPublicEvent?.id ?? null;
    if (!evId || evId === lastEventIdRef.current) return;
    const prevId = lastEventIdRef.current;
    lastEventIdRef.current = evId;
    if (prevId && activeRevisionRef.current && activeServiceDateRef.current) {
      void fetchAllSchedulePages(activeServiceDateRef.current, activeRevisionRef.current);
    }
  }, [currentPublicEvent?.id, fetchAllSchedulePages]);

  const behindMs = computeCycleAwareBehindMs(
    liveClockMs,
    audioTimeMs,
    nowMeta?.durationMs ?? 0,
    nowMeta?.cycleId,
    replayCycleIdRef.current
  );

  // True Asia/Shanghai station clock from server dayStartMs + audioTimeMs (never hardcoded 23:12:45!)
  const stationEpochMs =
    nowMeta && nowMeta.dayStartMs !== null
      ? nowMeta.dayStartMs + audioTimeMs
      : Date.now();
  const stationClock = formatAsiaShanghaiClock(stationEpochMs);

  // Bus-2 embedded stage audio gating:
  // - STRICTLY requires an explicit user gesture in THIS page session (`hasUserAudioGesture`)
  //   so saved preferences NEVER unmute video on reload before a click (07b #3).
  // - Quiet windows come strictly from programme metadata (`nowMeta.quietWindowsMs`), never hardcoded 90s sample bounds.
  const stageVariant = viewport.isPortrait ? STAGE_MEDIA_CONFIG.mobile : STAGE_MEDIA_CONFIG.desktop;
  const quietWindows = nowMeta?.quietWindowsMs ?? [];
  const inProtectedQuietWindow = quietWindows.some(
    (w) => audioTimeMs >= w.startMs && audioTimeMs < w.endMs
  );
  const stageAudioAllowed =
    hasUserAudioGesture &&
    !isMasterMuted &&
    !roomAudio.radioOnly &&
    roomAudio.foleyEnabled &&
    stageVariant.audioMode !== 'muted' &&
    (isPlaying || (roomAudio.keepFireWhenPaused && hasEverPlayedRef.current)) &&
    !inProtectedQuietWindow;
  const effectiveStageVol = stageAudioAllowed
    ? roomAudio.roomVolume * (snapshot.isCaptionVoiceWindow ? 0.35 : 1.0)
    : 0;

  const effectiveMobileState: MobileSheetState =
    viewport.isMobile && mobileSheetState === 'half' && viewport.isShortScreen
      ? 'full'
      : mobileSheetState;
  const isBgInert = viewport.isMobile && effectiveMobileState === 'full' && viewMode !== 'pure';
  const isCompactAnyOpen = viewport.isMobile ? effectiveMobileState !== 'closed' : compactOpen;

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
          resumeTrigger={videoResumeTrigger}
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
                musicBedLabel={dualTrack.musicBedLabel}
                trackElapsedMs={dualTrack.trackElapsedMs}
                trackDurationMs={dualTrack.trackDurationMs}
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
                  if (v > 0) {
                    setIsUserMuted(false);
                    setIsSleepSilenced(false);
                  }
                }}
                onToggleMasterMute={() => {
                  if (isMasterMuted) {
                    setIsUserMuted(false);
                    setIsSleepSilenced(false);
                  } else {
                    setIsUserMuted(true);
                  }
                }}
                onUpdateRoomAudio={(patch) => {
                  setHasUserAudioGesture(true);
                  setVideoResumeTrigger((n) => n + 1);
                  setRoomAudio((prev) => ({ ...prev, ...patch }));
                }}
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
