import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { SAMPLE_90S_DATASET } from './data/sample90s';
import { HOUR_20261229_DATASET } from './data/hourProgramme';
import {
  computeClockMs,
  computeTimelineSnapshot,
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
import { Schedule } from './components/Schedule';
import { ProgrammeIndex } from './components/ProgrammeIndex';

const PREFS_KEY = 'sandrone_radio_prefs_v1';

interface SavedPrefs {
  speed: PlaybackSpeed;
  showSoundCues: boolean;
  viewMode: ViewMode;
}

function loadPrefs(): SavedPrefs {
  try {
    const raw = localStorage.getItem(PREFS_KEY);
    if (!raw) return { speed: 1, showSoundCues: true, viewMode: 'standard' };
    const parsed = JSON.parse(raw) as Partial<SavedPrefs>;
    return {
      speed: parsed.speed === 2 ? 2 : 1,
      showSoundCues: typeof parsed.showSoundCues === 'boolean' ? parsed.showSoundCues : true,
      viewMode:
        parsed.viewMode === 'focus' || parsed.viewMode === 'pure' || parsed.viewMode === 'standard'
          ? parsed.viewMode
          : 'standard',
    };
  } catch {
    return { speed: 1, showSoundCues: true, viewMode: 'standard' };
  }
}

function getViewportClass() {
  if (typeof window === 'undefined') {
    return { isDesktopDual: true, isMobile: false, isPortrait: false };
  }
  const w = window.innerWidth;
  const h = window.innerHeight;
  return {
    isDesktopDual: w >= 1200 && h >= 700,
    isMobile: w < 640,
    isPortrait: h > w,
  };
}

function isInteractiveElement(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || tag === 'BUTTON') {
    return true;
  }
  return target.isContentEditable;
}

export function App() {
  const initialPrefs = useMemo(() => loadPrefs(), []);
  const [viewport, setViewport] = useState(getViewportClass);

  // Programme mode & clock anchor (always starts paused at 0ms on page load)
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
  const [viewMode, setViewMode] = useState<ViewMode>(
    initialPrefs.viewMode === 'pure' ? 'standard' : initialPrefs.viewMode
  );
  const lastNonPureViewRef = useRef<ViewMode>(
    initialPrefs.viewMode === 'focus' ? 'focus' : 'standard'
  );

  // Panel visibility: Desktop >=1200x700 defaults expanded; smaller defaults collapsed
  const [isPanelOpen, setIsPanelOpen] = useState(() => getViewportClass().isDesktopDual);
  const [compactTab, setCompactTab] = useState<'schedule' | 'index'>('schedule');
  const [mobileSheetExpanded, setMobileSheetExpanded] = useState(false);
  const panelTriggerRef = useRef<HTMLButtonElement | null>(null);
  const touchStartYRef = useRef<number | null>(null);

  // Web Speech API System TTS (off by default)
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

  // Persist user preferences (never auto-starts playback)
  useEffect(() => {
    try {
      const payload: SavedPrefs = { speed, showSoundCues, viewMode };
      localStorage.setItem(PREFS_KEY, JSON.stringify(payload));
    } catch {
      // ignore storage quota errors
    }
  }, [speed, showSoundCues, viewMode]);

  // Responsive viewport listener — does NOT reset playback state
  useEffect(() => {
    const onResize = () => {
      const next = getViewportClass();
      setViewport((prev) => {
        if (prev.isDesktopDual !== next.isDesktopDual) {
          setIsPanelOpen(next.isDesktopDual);
          setMobileSheetExpanded(false);
        }
        return next;
      });
    };
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  // Initialize SpeechAdapter once
  useEffect(() => {
    const adapter = new BrowserSpeechAdapter();
    const ctrl = new SpeechFollowController(adapter, (speaking) => {
      setIsMicSpeaking(speaking);
    });
    speechAdapterRef.current = adapter;
    speechCtrlRef.current = ctrl;
    const unsub = adapter.subscribeAvailability((avail) => {
      setTtsAvailability(avail);
      if (!avail.ready) {
        setTtsEnabled(false);
      }
    });
    return () => {
      unsub();
      ctrl.stopAndInvalidate(true);
      adapter.dispose();
    };
  }, []);

  // Stop TTS immediately when page becomes hidden; resume programme clock cleanly on return
  useEffect(() => {
    const onVisChange = () => {
      if (document.hidden) {
        speechCtrlRef.current?.stopAndInvalidate(false);
      } else if (anchorRef.current.isPlaying) {
        const now = performance.now();
        const computed = computeClockMs(anchorRef.current, now, dataset.durationMs);
        setTimeMs(computed);
      }
    };
    document.addEventListener('visibilitychange', onVisChange);
    return () => document.removeEventListener('visibilitychange', onVisChange);
  }, [dataset.durationMs]);

  const snapshot = useMemo(() => computeTimelineSnapshot(dataset, timeMs), [dataset, timeMs]);

  // Animation loop: RAF only renders and syncs follow-read; clock is derived from anchor
  useEffect(() => {
    if (!isPlaying) return;
    let rafId = 0;

    const tick = (now: number) => {
      const nextMs = computeClockMs(anchorRef.current, now, dataset.durationMs);
      setTimeMs(nextMs);

      if (nextMs >= dataset.durationMs) {
        anchorRef.current = reanchorClock(dataset.durationMs, now, anchorRef.current.speed, false, dataset.durationMs);
        setIsPlaying(false);
        speechCtrlRef.current?.stopAndInvalidate(false);
        return;
      }

      const snap = computeTimelineSnapshot(dataset, nextMs);
      let nextCaptionStartMs: number | null = null;
      if (snap.activeCaption) {
        const idx = dataset.captions.findIndex((c) => c.id === snap.activeCaption?.id);
        if (idx >= 0 && idx + 1 < dataset.captions.length) {
          nextCaptionStartMs = dataset.captions[idx + 1].startMs;
        }
      }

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
      anchorRef.current = reanchorClock(clamped, now, anchorRef.current.speed, keepPlaying, dataset.durationMs);
      speechCtrlRef.current?.stopAndInvalidate(true);
      setTimeMs(clamped);
      setIsPlaying(keepPlaying);
    },
    [dataset.durationMs]
  );

  const handleJumpNext = useCallback(() => {
    const nextMs = findNextSegmentMs(dataset, timeMs);
    handleSeek(nextMs);
  }, [dataset, timeMs, handleSeek]);

  const handleToggleSpeed = useCallback(() => {
    const now = performance.now();
    const nextSpeed: PlaybackSpeed = speed === 1 ? 2 : 1;
    const current = computeClockMs(anchorRef.current, now, dataset.durationMs);
    anchorRef.current = reanchorClock(current, now, nextSpeed, anchorRef.current.isPlaying, dataset.durationMs);
    setSpeed(nextSpeed);
    setTimeMs(current);
    if (nextSpeed === 2) {
      speechCtrlRef.current?.stopAndInvalidate(false);
    }
  }, [dataset.durationMs, speed]);

  const handleSwitchMode = useCallback((nextMode: ProgrammeMode) => {
    if (nextMode === mode) return;
    const now = performance.now();
    const nextDuration =
      nextMode === 'sample-90s' ? SAMPLE_90S_DATASET.durationMs : HOUR_20261229_DATASET.durationMs;
    speechCtrlRef.current?.stopAndInvalidate(true);
    anchorRef.current = reanchorClock(0, now, speed, false, nextDuration);
    setMode(nextMode);
    setTimeMs(0);
    setIsPlaying(false);
  }, [mode, speed]);

  const handleJumpToEvent = useCallback(
    (ev: ProgrammeEvent) => {
      handleSeek(ev.startMs);
    },
    [handleSeek]
  );

  const handleJumpToHourEvent = useCallback(
    (ev: ProgrammeEvent) => {
      const now = performance.now();
      speechCtrlRef.current?.stopAndInvalidate(true);
      if (mode !== 'hour-20261229') {
        setMode('hour-20261229');
      }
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
    if (next !== 'pure') {
      lastNonPureViewRef.current = next;
    }
    setViewMode(next);
  }, []);

  const handleExitPureView = useCallback(() => {
    setViewMode(lastNonPureViewRef.current);
  }, []);

  const handleClosePanel = useCallback(() => {
    setIsPanelOpen(false);
    setMobileSheetExpanded(false);
    // Restore focus to panel trigger button on close
    window.requestAnimationFrame(() => {
      panelTriggerRef.current?.focus();
    });
  }, []);

  const handleToggleTtsFollow = useCallback(() => {
    setTtsEnabled((prev) => {
      const next = !prev;
      if (!next) {
        speechCtrlRef.current?.stopAndInvalidate(false);
      }
      return next;
    });
  }, []);

  const handleTestSpeakLine = useCallback(() => {
    const sampleText =
      snapshot.activeCaption?.text ??
      dataset.captions[0]?.text ??
      '先别调。那点儿杂音是我这里的。';
    speechCtrlRef.current?.testSpeakLine(sampleText);
  }, [snapshot.activeCaption?.text, dataset.captions]);

  const handleStopSpeak = useCallback(() => {
    setTtsEnabled(false);
    speechCtrlRef.current?.stopAndInvalidate(false);
  }, []);

  // Global keyboard shortcuts: Space = play/pause, Q = schedule, Esc = close top overlay / exit pure view
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (isInteractiveElement(e.target)) return;

      if (e.code === 'Space') {
        e.preventDefault();
        handleTogglePlay();
      } else if (e.key === 'q' || e.key === 'Q') {
        e.preventDefault();
        if (viewMode === 'pure') {
          handleExitPureView();
          setIsPanelOpen(true);
        } else if (isPanelOpen) {
          handleClosePanel();
        } else {
          setIsPanelOpen(true);
        }
      } else if (e.key === 'Escape') {
        if (viewMode === 'pure') {
          e.preventDefault();
          handleExitPureView();
        } else if (isPanelOpen && !viewport.isDesktopDual) {
          e.preventDefault();
          handleClosePanel();
        }
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [handleTogglePlay, handleExitPureView, handleClosePanel, isPanelOpen, viewMode, viewport.isDesktopDual]);

  const showDualDesktopPanels =
    viewport.isDesktopDual && viewMode === 'standard' && isPanelOpen;
  const showCompactDrawer =
    !viewport.isDesktopDual && viewMode !== 'pure' && isPanelOpen;
  const showDesktopReopenBtn =
    viewport.isDesktopDual && viewMode === 'standard' && !isPanelOpen;

  return (
    <div
      className={`radio-app radio-app--view-${viewMode} ${
        viewport.isDesktopDual ? 'is-desktop-dual' : viewport.isMobile ? 'is-mobile' : 'is-compact'
      }`}
    >
      {/* Fullscreen 100dvh visual stage (camera never shifts when panels toggle) */}
      <Stage
        isPortrait={viewport.isPortrait}
        isPureView={viewMode === 'pure'}
        onExitPureView={handleExitPureView}
      />

      {viewMode !== 'pure' && (
        <div className="hud-layer">
          {/* Top-left station plate & clock */}
          <TopBar
            stationClockText={snapshot.stationClockText}
            isNextDay={snapshot.isNextDay}
            viewMode={viewMode}
            onChangeViewMode={handleChangeViewMode}
            showPanelToggle={!viewport.isDesktopDual || showDesktopReopenBtn}
            isPanelOpen={isPanelOpen}
            onTogglePanel={() => {
              if (isPanelOpen) {
                handleClosePanel();
              } else {
                setIsPanelOpen(true);
              }
            }}
            panelTriggerRef={panelTriggerRef}
          />

          {/* Bottom-left dock: Caption (12px above console) + Dark Brass Receiver */}
          <div className="receiver-dock">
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

          {/* Desktop >=1200x700: Two independent narrow windows (62:38) on the right */}
          {showDualDesktopPanels && (
            <aside className="desktop-right-rail" aria-label="节目单与特别节目双窗">
              <div className="desktop-right-rail__upper">
                <Schedule
                  dataset={dataset}
                  snapshot={snapshot}
                  onJumpToEvent={handleJumpToEvent}
                  onClose={handleClosePanel}
                  showHeaderClose
                />
              </div>
              <div className="desktop-right-rail__lower">
                <ProgrammeIndex
                  currentMode={mode}
                  onJumpToHourEvent={handleJumpToHourEvent}
                />
              </div>
            </aside>
          )}

          {/* Tablet / Short Landscape (<1200 or <700) & Mobile (<640): Single drawer/sheet with 2 tabs */}
          {showCompactDrawer && (
            <aside
              className={`compact-sheet ${
                viewport.isMobile
                  ? mobileSheetExpanded
                    ? 'compact-sheet--mobile-full'
                    : 'compact-sheet--mobile-half'
                  : 'compact-sheet--tablet'
              }`}
              aria-label="节目单抽屉"
              onTouchStart={(e) => {
                touchStartYRef.current = e.touches[0]?.clientY ?? null;
              }}
              onTouchEnd={(e) => {
                if (!viewport.isMobile || touchStartYRef.current === null) return;
                const endY = e.changedTouches[0]?.clientY ?? touchStartYRef.current;
                const dy = endY - touchStartYRef.current;
                touchStartYRef.current = null;
                if (dy < -40) setMobileSheetExpanded(true);
                else if (dy > 40) {
                  if (mobileSheetExpanded) setMobileSheetExpanded(false);
                  else handleClosePanel();
                }
              }}
            >
              {viewport.isMobile && (
                <div className="compact-sheet__grabber-row">
                  <span className="compact-sheet__grabber" aria-hidden="true" />
                </div>
              )}

              {/* Mini bar retained when mobile sheet is full-screen */}
              {viewport.isMobile && mobileSheetExpanded && (
                <div className="mobile-mini-bar">
                  <span className="mobile-mini-bar__title">
                    {snapshot.currentEvent
                      ? `${snapshot.currentEvent.code} ${snapshot.currentEvent.title}`
                      : dataset.title}
                  </span>
                  <button
                    type="button"
                    className="mobile-mini-bar__play"
                    onClick={snapshot.isEnded ? handleReplay : handleTogglePlay}
                  >
                    {snapshot.isEnded ? '重看' : isPlaying ? '暂停' : '继续'}
                  </button>
                </div>
              )}

              <div className="compact-sheet__bar">
                <div className="compact-sheet__tabs" role="tablist">
                  <button
                    type="button"
                    role="tab"
                    className={`compact-tab ${compactTab === 'schedule' ? 'is-active' : ''}`}
                    aria-selected={compactTab === 'schedule'}
                    onClick={() => setCompactTab('schedule')}
                  >
                    正在预演
                  </button>
                  <button
                    type="button"
                    role="tab"
                    className={`compact-tab ${compactTab === 'index' ? 'is-active' : ''}`}
                    aria-selected={compactTab === 'index'}
                    onClick={() => setCompactTab('index')}
                  >
                    特别节目 · 曲库
                  </button>
                </div>

                <div className="compact-sheet__actions">
                  {viewport.isMobile && (
                    <button
                      type="button"
                      className="panel-close-btn"
                      onClick={() => setMobileSheetExpanded((v) => !v)}
                    >
                      {mobileSheetExpanded ? '半屏' : '全屏'}
                    </button>
                  )}
                  <button
                    type="button"
                    className="panel-close-btn"
                    onClick={handleClosePanel}
                    aria-label="关闭节目单"
                  >
                    关闭
                  </button>
                </div>
              </div>

              <div className="compact-sheet__content">
                {compactTab === 'schedule' ? (
                  <Schedule
                    dataset={dataset}
                    snapshot={snapshot}
                    onJumpToEvent={handleJumpToEvent}
                  />
                ) : (
                  <ProgrammeIndex
                    currentMode={mode}
                    onJumpToHourEvent={handleJumpToHourEvent}
                  />
                )}
              </div>
            </aside>
          )}
        </div>
      )}
    </div>
  );
}
export default App;
