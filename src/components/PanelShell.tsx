import { useEffect, useRef } from 'react';
import type { ProgrammeDataset, ProgrammeEvent, ProgrammeMode, TimelineSnapshot } from '../types/radio';
import { Schedule } from './Schedule';
import { ProgrammeIndex } from './ProgrammeIndex';

export type MobileSheetState = 'closed' | 'half' | 'full';

interface PanelShellProps {
  isDesktopDual: boolean;
  isMobile: boolean;
  isShortScreen: boolean;
  viewMode: 'standard' | 'focus' | 'pure';
  // Desktop independent panel visibility
  desktopScheduleOpen: boolean;
  desktopIndexOpen: boolean;
  onToggleDesktopSchedule: () => void;
  onToggleDesktopIndex: () => void;
  // Compact / mobile drawer state
  compactOpen: boolean;
  mobileSheetState: MobileSheetState;
  compactTab: 'schedule' | 'index';
  onChangeCompactTab: (tab: 'schedule' | 'index') => void;
  onSetMobileSheetState: (state: MobileSheetState) => void;
  onCloseCompact: () => void;
  // Shared programme data & callbacks
  dataset: ProgrammeDataset;
  snapshot: TimelineSnapshot;
  currentMode: ProgrammeMode;
  isPlaying: boolean;
  isLiveRadio?: boolean;
  isBehindLive?: boolean;
  onTogglePlay: () => void;
  onJumpToEvent: (ev: ProgrammeEvent) => void;
  onJumpToHourEvent: (ev: ProgrammeEvent) => void;
  onReturnToLive?: () => void;
}

export function PanelShell({
  isDesktopDual,
  isMobile,
  isShortScreen,
  viewMode,
  desktopScheduleOpen,
  desktopIndexOpen,
  onToggleDesktopSchedule,
  onToggleDesktopIndex,
  compactOpen,
  mobileSheetState,
  compactTab,
  onChangeCompactTab,
  onSetMobileSheetState,
  onCloseCompact,
  dataset,
  snapshot,
  currentMode,
  isPlaying,
  isLiveRadio = false,
  isBehindLive = false,
  onTogglePlay,
  onJumpToEvent,
  onJumpToHourEvent,
  onReturnToLive,
}: PanelShellProps) {
  const sheetRef = useRef<HTMLElement | null>(null);
  const dragStartRef = useRef<{ x: number; y: number; pointerId: number } | null>(null);

  const effectiveMobileState: MobileSheetState =
    isMobile && mobileSheetState === 'half' && isShortScreen ? 'full' : mobileSheetState;

  // Move focus into full-screen mobile dialog whenever effectiveMobileState becomes 'full' (direct OR passive shrink!)
  useEffect(() => {
    if (isMobile && effectiveMobileState === 'full' && viewMode !== 'pure') {
      requestAnimationFrame(() => {
        sheetRef.current?.focus();
      });
    }
  }, [isMobile, effectiveMobileState, viewMode]);

  // Desktop >= 1200x700: NEVER unmount on pure/focus view switch — hide with CSS + inert so all state persists!
  if (isDesktopDual) {
    const panelsAllowed = viewMode === 'standard';
    const showSchedule = panelsAllowed && desktopScheduleOpen;
    const showIndex = panelsAllowed && desktopIndexOpen;
    const anyOpen = showSchedule || showIndex;

    return (
      <>
        {panelsAllowed && (!desktopScheduleOpen || !desktopIndexOpen) && (
          <div className="desktop-edge-tabs" aria-label="右侧面板快捷入口">
            {!desktopScheduleOpen && (
              <button
                type="button"
                className="desktop-edge-tab"
                onClick={onToggleDesktopSchedule}
                aria-label="展开节目单"
              >
                {isLiveRadio ? '节目单' : '正在预演'}
              </button>
            )}
            {!desktopIndexOpen && (
              <button
                type="button"
                className="desktop-edge-tab"
                onClick={onToggleDesktopIndex}
                aria-label="展开特别节目与曲库"
              >
                特别节目 · 曲库
              </button>
            )}
          </div>
        )}

        <aside
          className={`desktop-right-rail ${!anyOpen ? 'is-all-collapsed' : ''}`}
          aria-label="节目单与特别节目双窗"
          aria-hidden={!anyOpen}
          inert={!anyOpen || undefined}
        >
          <div
            className={`desktop-right-rail__upper ${
              !showSchedule ? 'is-panel-hidden' : !showIndex ? 'is-panel-solo' : ''
            }`}
            aria-hidden={!showSchedule}
            inert={!showSchedule || undefined}
          >
            <Schedule
              dataset={dataset}
              snapshot={snapshot}
              onJumpToEvent={onJumpToEvent}
              onClose={onToggleDesktopSchedule}
              showHeaderClose
              isLiveRadio={isLiveRadio}
              isBehindLive={isBehindLive}
              onReturnToLive={onReturnToLive}
              isVisible={showSchedule}
            />
          </div>

          <div
            className={`desktop-right-rail__lower ${
              !showIndex ? 'is-panel-hidden' : !showSchedule ? 'is-panel-solo' : ''
            }`}
            aria-hidden={!showIndex}
            inert={!showIndex || undefined}
          >
            <ProgrammeIndex
              currentMode={currentMode}
              onJumpToHourEvent={onJumpToHourEvent}
              onClose={onToggleDesktopIndex}
              showHeaderClose
              liveDataset={isLiveRadio ? dataset : null}
              isLiveRadio={isLiveRadio}
            />
          </div>
        </aside>
      </>
    );
  }

  // Tablet / Mobile compact drawer: kept mounted even in pure view so search/tab/scroll state persists
  const isSheetVisible = viewMode !== 'pure' && (isMobile ? effectiveMobileState !== 'closed' : compactOpen);
  const isMobileFullDialog = isSheetVisible && isMobile && effectiveMobileState === 'full';

  const handleDragPointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!isMobile) return;
    dragStartRef.current = { x: e.clientX, y: e.clientY, pointerId: e.pointerId };
    e.currentTarget.setPointerCapture?.(e.pointerId);
  };

  const handleDragPointerUp = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!isMobile || !dragStartRef.current || dragStartRef.current.pointerId !== e.pointerId) return;
    const dx = e.clientX - dragStartRef.current.x;
    const dy = e.clientY - dragStartRef.current.y;
    dragStartRef.current = null;

    // Require clear vertical gesture (>= 36px and vertically dominant)
    if (Math.abs(dy) < 36 || Math.abs(dy) < Math.abs(dx) * 1.2) return;
    if (dy < 0) {
      onSetMobileSheetState('full');
    } else if (effectiveMobileState === 'full' && !isShortScreen) {
      onSetMobileSheetState('half');
    } else {
      onCloseCompact();
    }
  };

  const handleDragPointerCancel = () => {
    dragStartRef.current = null;
  };

  return (
    <aside
      ref={sheetRef}
      role={isMobileFullDialog ? 'dialog' : 'complementary'}
      aria-modal={isMobileFullDialog ? true : undefined}
      tabIndex={isMobileFullDialog ? -1 : undefined}
      aria-label="节目单抽屉"
      aria-hidden={!isSheetVisible}
      inert={!isSheetVisible || undefined}
      className={`compact-sheet ${
        !isSheetVisible
          ? 'is-panel-hidden'
          : isMobile
            ? effectiveMobileState === 'full'
              ? 'compact-sheet--mobile-full'
              : 'compact-sheet--mobile-half'
            : 'compact-sheet--tablet'
      }`}
    >
      {/* Dedicated drag handle ONLY — scrolling inside list content never toggles drawer */}
      {isMobile && (
        <div
          className="compact-sheet__handle"
          role="slider"
          aria-label="拖动调整抽屉高度"
          aria-valuemin={0}
          aria-valuemax={2}
          aria-valuenow={effectiveMobileState === 'full' ? 2 : 1}
          tabIndex={0}
          onPointerDown={handleDragPointerDown}
          onPointerUp={handleDragPointerUp}
          onPointerCancel={handleDragPointerCancel}
        >
          <span className="compact-sheet__grabber" aria-hidden="true" />
        </div>
      )}

      {/* Mini playback bar ALWAYS visible in BOTH half and full mobile states */}
      {isMobile && isSheetVisible && (
        <div className="mobile-mini-bar">
          <span className="mobile-mini-bar__title">
            {snapshot.currentEvent ? snapshot.currentEvent.title : dataset.title}
          </span>
          <button
            type="button"
            className="mobile-mini-bar__play"
            onClick={onTogglePlay}
          >
            {isPlaying ? '暂停' : '播放'}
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
            onClick={() => onChangeCompactTab('schedule')}
          >
            {isLiveRadio ? '节目单' : '正在预演'}
          </button>
          <button
            type="button"
            role="tab"
            className={`compact-tab ${compactTab === 'index' ? 'is-active' : ''}`}
            aria-selected={compactTab === 'index'}
            onClick={() => onChangeCompactTab('index')}
          >
            特别节目 · 曲库
          </button>
        </div>

        <div className="compact-sheet__actions">
          {isMobile && !isShortScreen && (
            <button
              type="button"
              className="panel-close-btn"
              onClick={() =>
                onSetMobileSheetState(effectiveMobileState === 'full' ? 'half' : 'full')
              }
            >
              {effectiveMobileState === 'full' ? '半屏' : '全屏'}
            </button>
          )}
          <button
            type="button"
            className="panel-close-btn"
            onClick={onCloseCompact}
            aria-label="关闭节目单"
          >
            关闭
          </button>
        </div>
      </div>

      <div className="compact-sheet__content">
        <div
          className={`compact-tab-pane ${compactTab !== 'schedule' ? 'is-panel-hidden' : ''}`}
          aria-hidden={compactTab !== 'schedule'}
        >
          <Schedule
            dataset={dataset}
            snapshot={snapshot}
            onJumpToEvent={onJumpToEvent}
            isLiveRadio={isLiveRadio}
            isBehindLive={isBehindLive}
            onReturnToLive={onReturnToLive}
            isVisible={isSheetVisible && compactTab === 'schedule'}
          />
        </div>
        <div
          className={`compact-tab-pane ${compactTab !== 'index' ? 'is-panel-hidden' : ''}`}
          aria-hidden={compactTab !== 'index'}
        >
          <ProgrammeIndex
            currentMode={currentMode}
            onJumpToHourEvent={onJumpToHourEvent}
            liveDataset={isLiveRadio ? dataset : null}
            isLiveRadio={isLiveRadio}
          />
        </div>
      </div>
    </aside>
  );
}
