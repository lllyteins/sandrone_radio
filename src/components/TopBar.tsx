import type { ViewMode } from '../types/radio';

interface TopBarProps {
  stationClockText: string;
  isNextDay: boolean;
  viewMode: ViewMode;
  onChangeViewMode: (mode: ViewMode) => void;
  showPanelToggle: boolean;
  isPanelOpen: boolean;
  onTogglePanel: () => void;
  panelTriggerRef: React.RefObject<HTMLButtonElement | null>;
}

const VIEW_LABELS: { mode: ViewMode; label: string }[] = [
  { mode: 'standard', label: '标准' },
  { mode: 'focus', label: '专注' },
  { mode: 'pure', label: '纯景' },
];

export function TopBar({
  stationClockText,
  isNextDay,
  viewMode,
  onChangeViewMode,
  showPanelToggle,
  isPanelOpen,
  onTogglePanel,
  panelTriggerRef,
}: TopBarProps) {
  return (
    <header className="top-bar" aria-label="电台台标与节目内时钟">
      <div className="top-bar__brand">
        <div className="top-bar__title-row">
          <h1 className="top-bar__name">第七频段</h1>
          <span className="top-bar__channel">CH 0713</span>
        </div>
        <div className="top-bar__sub-row">
          <span className="top-bar__en">SANDRONE RADIO</span>
          <span className="top-bar__dot" aria-hidden="true">·</span>
          <span className="top-bar__freq">SW 7.130 MHz</span>
        </div>
      </div>

      <div className="top-bar__divider" aria-hidden="true" />

      <div className="top-bar__clock-block" title="节目内时间（UTC+8，非实时站钟）">
        <span className="top-bar__clock-label">
          {isNextDay ? '节目内 · UTC+8' : 'UTC+8'}
        </span>
        <time className="top-bar__clock-digits" aria-label={`节目内时间 ${stationClockText}`}>
          {stationClockText}
        </time>
      </div>

      <div className="top-bar__actions">
        <div className="view-switch" role="group" aria-label="视图模式">
          {VIEW_LABELS.map((item) => (
            <button
              key={item.mode}
              type="button"
              className={`view-switch__btn ${viewMode === item.mode ? 'is-active' : ''}`}
              onClick={() => onChangeViewMode(item.mode)}
              aria-pressed={viewMode === item.mode}
            >
              {item.label}
            </button>
          ))}
        </div>

        {showPanelToggle && (
          <button
            ref={panelTriggerRef}
            type="button"
            className={`top-bar__panel-btn ${isPanelOpen ? 'is-open' : ''}`}
            onClick={onTogglePanel}
            aria-expanded={isPanelOpen}
            aria-label={isPanelOpen ? '收起节目单' : '展开节目单'}
          >
            节目单
          </button>
        )}
      </div>
    </header>
  );
}
