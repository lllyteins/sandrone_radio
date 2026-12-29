import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { SAMPLE_90S_DATASET } from './data/sample90s';
import { HOUR_20261229_DATASET } from './data/hourProgramme';
import {
  computeClockMs,
  computeTimelineSnapshot,
  findNextCaptionStartMs,
  findNextSegmentMs,
  reanchorClock,
} from './engine/timeline';
import {
  BrowserSpeechAdapter,
  SpeechFollowController,
  type SpeechAvailability,
} from './engine/speechAdapter';
import type {
  ClockAnchor,
  PlaybackSpeed,
  ProgrammeEvent,
  ProgrammeMode,
  ViewMode,
} from './types/radio';
import { Stage } from './components/Stage';
import { TopBar } from './components/TopBar';
import { Caption } from './components/Caption';
import { Receiver } from './components/Receiver';
import { PanelShell, type MobileSheetState } from './components/PanelShell';

const DEMO_PREFS_KEY = 'sandrone_radio_demo_prefs_v2';

interface DemoSavedPrefs {
  speed: PlaybackSpeed;
  showSoundCues: boolean;
  viewMode: ViewMode;
  desktopScheduleOpen: boolean;
  desktopIndexOpen: boolean;
}

function loadDemoPrefs(): DemoSavedPrefs {
  const defaults: DemoSavedPrefs = {
    speed: 1,
    showSoundCues: true,
    viewMode: 'standard',
    desktopScheduleOpen: true,
    desktopIndexOpen: true,
  };
  try {
    const raw = localStorage.getItem(DEMO_PREFS_KEY);
    if (!raw) return defaults;
    const p = JSON.parse(raw) as Partial<DemoSavedPrefs>;
    return {
      speed: p.speed === 2 ? 2 : 1,
      showSoundCues: typeof p.showSoundCues === 'boolean' ? p.showSoundCues : true,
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

export function DemoRadioApp() {
  const initialPrefs = useMemo(() => loadDemoPrefs(), []);
  const [viewport, setViewport] = useState(getViewportClass);

  const [mode, setMode] = useState<ProgrammeMode>('sample-90s');
  const dataset = mode === 'sample-90s' ? SAMPLE_90S_DATASET : HOUR_20261229_DATASET;

  const anchorRef = useRef<ClockAnchor>({
    baseMs: 0,
    anchorPerfMs: typeof performance !== 'undefined' ? performance.now() : 0,
    speed: initialPrefs.speed,
    isPlaying: false,
  });

  const [isPlaying, setIsPlaying] = useState(false);
  const [speed, setSpeed] = useState<PlaybackSpeed>(initialPrefs.speed);
  const [timeMs, setTimeMs] = useState(0);
  const [showSoundCues, setShowSoundCues] = useState(initialPrefs.showSoundCues);
  const [viewMode, setViewMode] = useState<ViewMode>(initialPrefs.viewMode);
  const lastNonPureViewRef = useRef<ViewMode>(
    initialPrefs.viewMode === 'focus' ? 'focus' : 'standard'
  );

  // Independent desktop panel visibility & separate mobile/tablet state (rotation never wipes desktop prefs)
  const [desktopScheduleOpen, setDesktopScheduleOpen] = useState(initialPrefs.desktopScheduleOpen);
  const [desktopIndexOpen, setDesktopIndexOpen] = useState(initialPrefs.desktopIndexOpen);
  const [compactOpen, setCompactOpen] = useState(false);
  const [mobileSheetState, setMobileSheetState] = useState<MobileSheetState>('closed');
  const [compactTab, setCompactTab] = useState<'schedule' | 'index'>('schedule');
  const panelTriggerRef = useRef<HTMLButtonElement | null>(null);

  // Debug-only MP4 embedded audio audition (ONLY in /demo; never auto-unmutes on /)
  const [videoAuditionMode, setVideoAuditionMode] = useState<'programme' | 'video_only' | 'both'>('programme');
  const [videoAuditionVolume, setVideoAuditionVolume] = useState(0.72);

  // Debug Web Speech API (ONLY initialized in /demo, NEVER in live radio)
  const speechAdapterRef = useRef<BrowserSpeechAdapter | null>(null);
  const speechCtrlRef = useRef<SpeechFollowController | null>(null);
  const [ttsEnabled, setTtsEnabled] = useState(false);
  const [isMicSpeaking, setIsMicSpeaking] = useState(false);
  const [ttsAvailability, setTtsAvailability] = useState<SpeechAvailability>({
    supported: false,
    ready: false,
    selectedVoice: null,
    reason: '正在检测本地中文语音...',
  });

  useEffect(() => {
    try {
      const payload: DemoSavedPrefs = {
        speed,
        showSoundCues,
        viewMode: viewMode === 'pure' ? lastNonPureViewRef.current : viewMode,
        desktopScheduleOpen,
        desktopIndexOpen,
      };
      localStorage.setItem(DEMO_PREFS_KEY, JSON.stringify(payload));
    } catch {
      // ignore
    }
  }, [speed, showSoundCues, viewMode, desktopScheduleOpen, desktopIndexOpen]);

  useEffect(() => {
    const onResize = () => setViewport(getViewportClass());
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  useEffect(() => {
    const adapter = new BrowserSpeechAdapter();
    const ctrl = new SpeechFollowController(adapter, (speaking) => {
      setIsMicSpeaking(speaking);
    });
    speechAdapterRef.current = adapter;
    speechCtrlRef.current = ctrl;
    const unsub = adapter.subscribeAvailability((avail) => {
      setTtsAvailability(avail);
      if (!avail.ready) setTtsEnabled(false);
    });
    return () => {
      unsub();
      ctrl.stopAndInvalidate(true);
      adapter.dispose();
    };
  }, []);

  useEffect(() => {
    const onVisChange = () => {
      if (document.hidden) {
        speechCtrlRef.current?.stopAndInvalidate(false);
      } else if (anchorRef.current.isPlaying) {
        const now = performance.now();
        setTimeMs(computeClockMs(anchorRef.current, now, dataset.durationMs));
      }
    };
    document.addEventListener('visibilitychange', onVisChange);
    return () => document.removeEventListener('visibilitychange', onVisChange);
  }, [dataset.durationMs]);

  const snapshot = useMemo(() => computeTimelineSnapshot(dataset, timeMs), [dataset, timeMs]);

  useEffect(() => {
    if (!isPlaying) return;
    let rafId = 0;

    const tick = (now: number) => {
      const nextMs = computeClockMs(anchorRef.current, now, dataset.durationMs);
      setTimeMs(nextMs);

      if (nextMs >= dataset.durationMs) {
        anchorRef.current = reanchorClock(
          dataset.durationMs,
          now,
          anchorRef.current.speed,
          false,
          dataset.durationMs
        );
        setIsPlaying(false);
        speechCtrlRef.current?.stopAndInvalidate(false);
        return;
      }

      const snap = computeTimelineSnapshot(dataset, nextMs);
      const nextCaptionStartMs = findNextCaptionStartMs(dataset.captions, nextMs);

      speechCtrlRef.current?.syncFrame({
        enabled: ttsEnabled,
        isPlaying: true,
        speed: anchorRef.current.speed,
        isHidden: document.hidden,
        timeMs: nextMs,
        activeCaption: snap.activeCaption,
        nextCaptionStartMs,
      });

      rafId = requestAnimationFrame(tick);
    };

    rafId = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(rafId);
  }, [isPlaying, dataset, ttsEnabled]);

  const handleTogglePlay = useCallback(() => {
    const now = performance.now();
    if (anchorRef.current.isPlaying) {
      const current = computeClockMs(anchorRef.current, now, dataset.durationMs);
      anchorRef.current = reanchorClock(current, now, anchorRef.current.speed, false, dataset.durationMs);
      setTimeMs(current);
      setIsPlaying(false);
      speechCtrlRef.current?.stopAndInvalidate(false);
    } else {
      const startFrom = timeMs >= dataset.durationMs ? 0 : timeMs;
      anchorRef.current = reanchorClock(startFrom, now, speed, true, dataset.durationMs);
      if (startFrom === 0) {
        speechCtrlRef.current?.stopAndInvalidate(true);
      }
      setTimeMs(startFrom);
      setIsPlaying(true);
    }
  }, [dataset.durationMs, speed, timeMs]);

  const handleReplay = useCallback(() => {
    const now = performance.now();
    speechCtrlRef.current?.stopAndInvalidate(true);
    anchorRef.current = reanchorClock(0, now, speed, true, dataset.durationMs);
    setTimeMs(0);
    setIsPlaying(true);
  }, [dataset.durationMs, speed]);

  const handleSeek = useCallback(
    (targetMs: number) => {
      const now = performance.now();
      const clamped = Math.max(0, Math.min(dataset.durationMs, targetMs));
      const keepPlaying = anchorRef.current.isPlaying && clamped < dataset.durationMs;
      anchorRef.current = reanchorClock(
        clamped,
        now,
        anchorRef.current.speed,
        keepPlaying,
        dataset.durationMs
      );
      speechCtrlRef.current?.stopAndInvalidate(true);
      setTimeMs(clamped);
      setIsPlaying(keepPlaying);
    },
    [dataset.durationMs]
  );

  // Use live clock at the exact instant of clicking "下一段" (fixes stale-state jump bug)
  const handleJumpNext = useCallback(() => {
    const liveMs = computeClockMs(anchorRef.current, performance.now(), dataset.durationMs);
    const nextMs = findNextSegmentMs(dataset, liveMs);
    handleSeek(nextMs);
  }, [dataset, handleSeek]);

  const handleToggleSpeed = useCallback(() => {
    const now = performance.now();
    const nextSpeed: PlaybackSpeed = speed === 1 ? 2 : 1;
    const current = computeClockMs(anchorRef.current, now, dataset.durationMs);
    anchorRef.current = reanchorClock(
      current,
      now,
      nextSpeed,
      anchorRef.current.isPlaying,
      dataset.durationMs
    );
    setSpeed(nextSpeed);
    setTimeMs(current);
    if (nextSpeed === 2 && speechCtrlRef.current?.getOwner() === 'follow') {
      speechCtrlRef.current?.stopAndInvalidate(false);
    }
  }, [dataset.durationMs, speed]);

  const handleSwitchMode = useCallback(
    (nextMode: ProgrammeMode) => {
      if (nextMode === mode) return;
      const now = performance.now();
      const nextDuration =
        nextMode === 'sample-90s' ? SAMPLE_90S_DATASET.durationMs : HOUR_20261229_DATASET.durationMs;
      speechCtrlRef.current?.stopAndInvalidate(true);
      anchorRef.current = reanchorClock(0, now, speed, false, nextDuration);
      setMode(nextMode);
      setTimeMs(0);
      setIsPlaying(false);
    },
    [mode, speed]
  );

  const handleJumpToEvent = useCallback((ev: ProgrammeEvent) => handleSeek(ev.startMs), [handleSeek]);

  const handleJumpToHourEvent = useCallback(
    (ev: ProgrammeEvent) => {
      const now = performance.now();
      speechCtrlRef.current?.stopAndInvalidate(true);
      if (mode !== 'hour-20261229') setMode('hour-20261229');
      anchorRef.current = reanchorClock(
        ev.startMs,
        now,
        speed,
        anchorRef.current.isPlaying,
        HOUR_20261229_DATASET.durationMs
      );
      setTimeMs(ev.startMs);
    },
    [mode, speed]
  );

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
    requestAnimationFrame(() => {
      panelTriggerRef.current?.focus();
    });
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

  const handleToggleTtsFollow = useCallback(() => {
    setTtsEnabled((prev) => {
      const next = !prev;
      if (!next && speechCtrlRef.current?.getOwner() === 'follow') {
        speechCtrlRef.current?.stopAndInvalidate(false);
      }
      return next;
    });
  }, []);

  const handleTestSpeakLine = useCallback(() => {
    const sampleText =
      snapshot.activeCaption?.text ?? dataset.captions[0]?.text ?? '先别调。那点儿杂音是我这里的。';
    speechCtrlRef.current?.testSpeakLine(sampleText);
  }, [snapshot.activeCaption?.text, dataset.captions]);

  const handleStopSpeak = useCallback(() => {
    setTtsEnabled(false);
    speechCtrlRef.current?.stopAndInvalidate(false);
  }, []);

  // Keyboard priority: respect defaultPrevented & IME; Esc & Q work even when a button is focused!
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

  const effectiveMobileState: MobileSheetState =
    viewport.isMobile && mobileSheetState === 'half' && viewport.isShortScreen
      ? 'full'
      : mobileSheetState;
  const isBgInert = viewport.isMobile && effectiveMobileState === 'full' && viewMode !== 'pure';
  const isCompactAnyOpen = viewport.isMobile ? effectiveMobileState !== 'closed' : compactOpen;

  return (
    <div
      className={`radio-app radio-app--view-${viewMode} ${
        viewport.isDesktopDual ? 'is-desktop-dual' : viewport.isMobile ? 'is-mobile' : 'is-compact'
      }`}
    >
      <div className="radio-bg-layer" inert={isBgInert || undefined}>
        <Stage
          isPortrait={viewport.isPortrait}
          isPureView={viewMode === 'pure'}
          onExitPureView={handleExitPureView}
          stageAudioEnabled={videoAuditionMode !== 'programme'}
          stageAudioVolume={videoAuditionMode !== 'programme' ? videoAuditionVolume : 0}
          allowMutedAudition
        />

        {viewMode !== 'pure' && (
          <div className="hud-layer">
            <TopBar
              stationClockText={snapshot.stationClockText}
              isNextDay={snapshot.isNextDay}
              viewMode={viewMode}
              onChangeViewMode={handleChangeViewMode}
              showPanelToggle={!viewport.isDesktopDual}
              isPanelOpen={isCompactAnyOpen}
              onTogglePanel={handleToggleTopScheduleButton}
              panelTriggerRef={panelTriggerRef}
            />

            <div className="receiver-dock">
              <div className="debug-audition-bar" role="region" aria-label="调试原片音轨试听">
                <span className="debug-audition-bar__label">原片音轨调试</span>
                <button
                  type="button"
                  className={`cat-chip ${videoAuditionMode === 'programme' ? 'is-active' : ''}`}
                  onClick={() => setVideoAuditionMode('programme')}
                >
                  仅节目
                </button>
                <button
                  type="button"
                  className={`cat-chip ${videoAuditionMode === 'video_only' ? 'is-active' : ''}`}
                  onClick={() => setVideoAuditionMode('video_only')}
                >
                  仅原片声
                </button>
                <button
                  type="button"
                  className={`cat-chip ${videoAuditionMode === 'both' ? 'is-active' : ''}`}
                  onClick={() => setVideoAuditionMode('both')}
                >
                  同时试听
                </button>
                <input
                  type="range"
                  className="volume-control__slider"
                  min={0}
                  max={1}
                  step={0.05}
                  disabled={videoAuditionMode === 'programme'}
                  value={videoAuditionVolume}
                  onChange={(e) => setVideoAuditionVolume(Number(e.target.value))}
                  aria-label="原片音轨试听音量"
                />
              </div>
              <Caption
                activeCaption={snapshot.activeCaption}
                isCaptionVoiceWindow={snapshot.isCaptionVoiceWindow}
                activeSoundCues={snapshot.activeSoundCues}
                showSoundCues={showSoundCues}
                isMicSpeaking={isMicSpeaking}
                isEnded={snapshot.isEnded}
              />
              <Receiver
                dataset={dataset}
                snapshot={snapshot}
                isPlaying={isPlaying}
                speed={speed}
                showSoundCues={showSoundCues}
                ttsEnabled={ttsEnabled}
                ttsAvailability={ttsAvailability}
                isMicSpeaking={isMicSpeaking}
                onTogglePlay={handleTogglePlay}
                onReplay={handleReplay}
                onSeek={handleSeek}
                onJumpNext={handleJumpNext}
                onToggleSpeed={handleToggleSpeed}
                onToggleSoundCues={() => setShowSoundCues((v) => !v)}
                onSwitchMode={handleSwitchMode}
                onToggleTtsFollow={handleToggleTtsFollow}
                onTestSpeakLine={handleTestSpeakLine}
                onStopSpeak={handleStopSpeak}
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
        dataset={dataset}
        snapshot={snapshot}
        currentMode={mode}
        isPlaying={isPlaying}
        onTogglePlay={handleTogglePlay}
        onJumpToEvent={handleJumpToEvent}
        onJumpToHourEvent={handleJumpToHourEvent}
      />
    </div>
  );
}
