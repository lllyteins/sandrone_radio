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
import {
  computeTimelineSnapshot,
  formatStationClock,
} from './engine/timeline';
import type { ProgrammeDataset, ProgrammeEvent, ViewMode } from './types/radio';
import { Stage } from './components/Stage';
import { TopBar } from './components/TopBar';
import { Caption } from './components/Caption';
import { LiveReceiver, type SleepTimerMinutes } from './components/LiveReceiver';
import { PanelShell, type MobileSheetState } from './components/PanelShell';

const LIVE_PREFS_KEY = 'sandrone_radio_live_prefs_v1';

interface LiveSavedPrefs {
  volume: number;
  viewMode: ViewMode;
  desktopScheduleOpen: boolean;
  desktopIndexOpen: boolean;
}

function loadLivePrefs(): LiveSavedPrefs {
  const defaults: LiveSavedPrefs = {
    volume: 0.85,
    viewMode: 'standard',
    desktopScheduleOpen: true,
    desktopIndexOpen: true,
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

export function LiveRadioApp() {
  const initialPrefs = useMemo(() => loadLivePrefs(), []);
  const [viewport, setViewport] = useState(getViewportClass);

  // Single persistent <audio> element independent of Stage/panels
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const clockOffsetMsRef = useRef<number>(0);
  const dayStartMsRef = useRef<number>(0);
  const durationMsRef = useRef<number>(90_000);

  const [nowMeta, setNowMeta] = useState<LiveNowResponse | null>(null);
  const [scheduleEvents, setScheduleEvents] = useState<LivePublicEvent[]>([]);
  const [cues, setCues] = useState<LiveCueItem[]>([]);

  const [isPlaying, setIsPlaying] = useState(false);
  const [isReplay, setIsReplay] = useState(false);
  const [audioTimeMs, setAudioTimeMs] = useState(0);
  const [liveClockMs, setLiveClockMs] = useState(0);
  const [volume, setVolume] = useState(initialPrefs.volume);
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

  useEffect(() => {
    try {
      const payload: LiveSavedPrefs = {
        volume,
        viewMode: viewMode === 'pure' ? lastNonPureViewRef.current : viewMode,
        desktopScheduleOpen,
        desktopIndexOpen,
      };
      localStorage.setItem(LIVE_PREFS_KEY, JSON.stringify(payload));
    } catch {
      // ignore
    }
  }, [volume, viewMode, desktopScheduleOpen, desktopIndexOpen]);

  useEffect(() => {
    const onResize = () => setViewport(getViewportClass());
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  // Sync audio volume locally
  useEffect(() => {
    if (audioRef.current) {
      audioRef.current.volume = volume;
    }
  }, [volume]);

  const fetchCuesWindow = useCallback(async (rev: string, centerMs: number) => {
    try {
      const fromMs = Math.max(0, Math.floor(centerMs - 15_000));
      const toMs = Math.floor(centerMs + 90_000);
      const res = await fetchJson<{ cues: LiveCueItem[] }>(
        `/api/v1/cues?rev=${encodeURIComponent(rev)}&fromMs=${fromMs}&toMs=${toMs}`
      );
      setCues(res.cues);
    } catch {
      // ignore transient cue fetch failure
    }
  }, []);

  const isPlayingRef = useRef(isPlaying);
  const isReplayRef = useRef(isReplay);
  isPlayingRef.current = isPlaying;
  isReplayRef.current = isReplay;
  const lastCueFetchMsRef = useRef(0);

  const refreshFromServer = useCallback(
    async (samples = 3) => {
      try {
        const synced = await syncLiveClock(
          () => fetchJson<LiveNowResponse>('/api/v1/now'),
          samples
        );
        const data = synced.nowData;
        clockOffsetMsRef.current = synced.clockOffsetMs;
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
          setLiveClockMs(Math.round(targetSec * 1000));
          if (!isPlayingRef.current && !isReplayRef.current) {
            setAudioTimeMs(Math.round(targetSec * 1000));
          }

          const sched = await fetchJson<LiveScheduleResponse>(
            `/api/v1/schedule?day=${encodeURIComponent(data.serviceDate ?? '')}&rev=${encodeURIComponent(data.revision)}`
          );
          setScheduleEvents(sched.items);
          lastCueFetchMsRef.current = Date.now();
          await fetchCuesWindow(data.revision, targetSec * 1000);
        }
      } catch {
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
    [fetchCuesWindow]
  );

  // Initial sync on mount
  useEffect(() => {
    void refreshFromServer(3);
  }, [refreshFromServer]);

  // 1Hz station clock + periodic live drift check (ONLY in live sync mode, NEVER in replay)
  useEffect(() => {
    const id = window.setInterval(() => {
      if (!nowMeta || nowMeta.mode === 'offline' || !dayStartMsRef.current) return;
      const targetSec = computeLiveTargetSec(
        dayStartMsRef.current,
        durationMsRef.current,
        clockOffsetMsRef.current,
        performance.now()
      );
      setLiveClockMs(Math.round(targetSec * 1000));

      const audio = audioRef.current;
      if (!isReplay && isPlaying && audio && audio.readyState >= 2) {
        const decision = decideDriftAction(audio.currentTime, targetSec);
        if (decision === 'hard-resync' || decision === 'soft-resync') {
          audio.currentTime = targetSec;
          setAudioTimeMs(Math.round(targetSec * 1000));
        }
      }
      if (!isPlaying && !isReplay) {
        setAudioTimeMs(Math.round(targetSec * 1000));
      }
      if (nowMeta.revision && Date.now() - lastCueFetchMsRef.current >= 10_000) {
        lastCueFetchMsRef.current = Date.now();
        void fetchCuesWindow(nowMeta.revision, isPlaying ? audioTimeMs : targetSec * 1000);
      }
    }, 1000);
    return () => window.clearInterval(id);
  }, [nowMeta, isReplay, isPlaying, audioTimeMs, fetchCuesWindow]);

  // Visibility / pageshow resync (ONLY in live mode)
  useEffect(() => {
    const onWake = () => {
      if (document.hidden) return;
      if (!isReplay && nowMeta?.mode !== 'offline') {
        void refreshFromServer(1).then(() => {
          const audio = audioRef.current;
          if (audio && isPlaying && !isReplay && dayStartMsRef.current) {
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
  }, [isReplay, isPlaying, nowMeta?.mode, refreshFromServer]);

  // Sleep timer countdown
  useEffect(() => {
    if (sleepMinutes === 0 || sleepRemainingSec === null) return;
    const id = window.setInterval(() => {
      setSleepRemainingSec((prev) => {
        if (prev === null) return null;
        if (prev <= 1) {
          audioRef.current?.pause();
          setIsPlaying(false);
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
      setAudioTimeMs(Math.round(audio.currentTime * 1000));
    };
    const onPlay = () => {
      setIsPlaying(true);
      setErrorMessage(null);
    };
    const onPause = () => {
      setIsPlaying(false);
    };
    const onEnded = () => {
      // For short Stage-A test loops, seamlessly loop to live station clock
      if (!isReplay && dayStartMsRef.current) {
        const targetSec = computeLiveTargetSec(
          dayStartMsRef.current,
          durationMsRef.current,
          clockOffsetMsRef.current,
          performance.now()
        );
        audio.currentTime = targetSec;
        audio.play().catch(() => setIsPlaying(false));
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
  }, [isReplay]);

  const handleTogglePlay = useCallback(() => {
    const audio = audioRef.current;
    if (!audio || !nowMeta || nowMeta.mode === 'offline' || !nowMeta.mediaUrl) return;

    if (!audio.paused) {
      // Pausing live radio records listen position and enters paused replay mode
      audio.pause();
      setAudioTimeMs(Math.round(audio.currentTime * 1000));
      setIsReplay(true);
      setIsPlaying(false);
      return;
    }

    const seekTargetSec = isReplay
      ? audioTimeMs / 1000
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
  }, [nowMeta, isReplay, audioTimeMs]);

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
    try {
      audio.currentTime = targetSec;
    } catch {
      // ignore
    }
    setAudioTimeMs(Math.round(targetSec * 1000));
    audio.play().catch(() => {
      setErrorMessage('请点击「打开收音机」继续同步收听。');
    });
  }, []);

  const handleSeekReplay = useCallback((ms: number) => {
    const audio = audioRef.current;
    const clamped = Math.max(0, Math.min(durationMsRef.current, ms));
    setIsReplay(true);
    setAudioTimeMs(clamped);
    if (audio) {
      try {
        audio.currentTime = clamped / 1000;
      } catch {
        // ignore
      }
    }
  }, []);

  const handleJumpToEvent = useCallback(
    (ev: ProgrammeEvent) => {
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

  // Wire Media Session API for lock-screen controls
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

  // Keyboard shortcuts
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

  // Build ProgrammeDataset adapter from server schedule & cues for PanelShell / Caption
  const liveDataset: ProgrammeDataset = useMemo(
    () => ({
      mode: 'sample-90s',
      namespace: 'smp',
      title: '第七频段 · 家庭电台',
      subtitle: nowMeta?.serviceDate ? `${nowMeta.serviceDate} · 预编排` : '本地电台',
      badge: nowMeta?.mode === 'evergreen' ? '常备节目' : '正在播出',
      durationMs: nowMeta?.durationMs || 90_000,
      startClockSeconds: 23 * 3600 + 12 * 60 + 45,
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
  const stationClock = formatStationClock(liveDataset.startClockSeconds, audioTimeMs);
  const isBgInert = viewport.isMobile && mobileSheetState === 'full';
  const isCompactAnyOpen = viewport.isMobile ? mobileSheetState !== 'closed' : compactOpen;

  return (
    <div
      className={`radio-app radio-app--live radio-app--view-${viewMode} ${
        viewport.isDesktopDual ? 'is-desktop-dual' : viewport.isMobile ? 'is-mobile' : 'is-compact'
      }`}
    >
      {/* Single persistent audio element decoupled from Stage/panels */}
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
                durationMs={nowMeta?.durationMs ?? 0}
                isSpeaking={isPlaying && snapshot.isCaptionVoiceWindow}
                volume={volume}
                sleepMinutes={sleepMinutes}
                sleepRemainingSec={sleepRemainingSec}
                errorMessage={errorMessage}
                onTogglePlay={handleTogglePlay}
                onReturnToLive={handleReturnToLive}
                onSeekReplay={handleSeekReplay}
                onVolumeChange={setVolume}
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
        currentMode="sample-90s"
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
