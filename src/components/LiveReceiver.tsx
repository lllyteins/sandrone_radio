import { formatDurationMs } from '../engine/timeline';
import type { LivePublicEvent } from '../engine/liveClock';

export type SleepTimerMinutes = 0 | 15 | 30 | 60;

interface LiveReceiverProps {
  mode: 'live' | 'evergreen' | 'offline';
  isReplay: boolean;
  behindMs: number;
  isPlaying: boolean;
  currentEvent: LivePublicEvent | null;
  nextEvent: LivePublicEvent | null;
  currentTimeMs: number;
  durationMs: number;
  isSpeaking: boolean;
  volume: number;
  sleepMinutes: SleepTimerMinutes;
  sleepRemainingSec: number | null;
  errorMessage: string | null;
  onTogglePlay: () => void;
  onReturnToLive: () => void;
  onSeekReplay: (ms: number) => void;
  onVolumeChange: (vol: number) => void;
  onCycleSleepTimer: () => void;
  onRetryConnection: () => void;
  onOpenSchedule: () => void;
}

export function LiveReceiver({
  mode,
  isReplay,
  behindMs,
  isPlaying,
  currentEvent,
  nextEvent,
  currentTimeMs,
  durationMs,
  isSpeaking,
  volume,
  sleepMinutes,
  sleepRemainingSec,
  errorMessage,
  onTogglePlay,
  onReturnToLive,
  onSeekReplay,
  onVolumeChange,
  onCycleSleepTimer,
  onRetryConnection,
  onOpenSchedule,
}: LiveReceiverProps) {
  const isOffline = mode === 'offline';

  const statusLabel = isOffline
    ? '电台暂未开播'
    : isReplay
      ? `落后 ${formatDurationMs(behindMs)} · 回听中`
      : mode === 'evergreen'
        ? '常备节目'
        : '正在播出 · 预编排';

  const primaryLabel = isOffline
    ? '重试连接'
    : isPlaying
      ? '暂停'
      : isReplay
        ? '继续回听'
        : '打开收音机';

  const progress = durationMs > 0 ? Math.max(0, Math.min(1, currentTimeMs / durationMs)) : 0;

  return (
    <section className="receiver-shell" aria-label="家庭电台主控制台">
      {errorMessage && (
        <div className="live-error-banner" role="alert">
          <span>{errorMessage}</span>
          <button type="button" className="ctrl-chip" onClick={isOffline ? onRetryConnection : onTogglePlay}>
            重试
          </button>
        </div>
      )}

      <div className="receiver-panel">
        <div className="receiver-top">
          <div className="live-status-group">
            <span
              className={`live-status-pill ${
                isOffline ? 'is-offline' : isReplay ? 'is-replay' : 'is-onair'
              }`}
            >
              <span className="live-status-pill__dot" aria-hidden="true" />
              {statusLabel}
            </span>
            {isReplay && !isOffline && (
              <button
                type="button"
                className="return-live-btn"
                onClick={onReturnToLive}
              >
                回到现在
              </button>
            )}
          </div>

          <div className={`mic-lamp ${isSpeaking ? 'is-lit' : ''}`} aria-label={isSpeaking ? '正在说话' : '音乐与环境'}>
            <span className="mic-lamp__dot" />
            <span className="mic-lamp__label">{isSpeaking ? '口播中' : '播出中'}</span>
          </div>
        </div>

        <div className="receiver-meta">
          <div className="receiver-meta__info">
            <div className="receiver-meta__title">
              {currentEvent ? currentEvent.title : isOffline ? '暂无可播节目' : '第七频段 · 炉边工坊'}
            </div>
            <div className="receiver-meta__sub">
              {currentEvent?.kind === 'M' && currentEvent.credit
                ? `${currentEvent.credit}${nextEvent ? ` · 下一项：${nextEvent.title}` : ''}`
                : nextEvent
                  ? `下一项：${nextEvent.title}`
                  : isOffline
                    ? '可重试连接或前往 /demo 静态预演'
                    : '至冬 · 炉边工坊'}
            </div>
          </div>
          <div className="receiver-meta__time">
            <span>{formatDurationMs(currentTimeMs)}</span>
            <span className="receiver-meta__slash">/</span>
            <span>{formatDurationMs(durationMs)}</span>
          </div>
        </div>

        <div className="receiver-scrubber-wrap">
          <input
            type="range"
            className="receiver-scrubber"
            min={0}
            max={Math.max(1000, durationMs)}
            step={250}
            value={Math.round(currentTimeMs)}
            disabled={isOffline}
            onChange={(e) => onSeekReplay(Number(e.target.value))}
            aria-label={isReplay ? '回听进度条' : '当前播出进度条'}
            style={{
              background: `linear-gradient(to right, #F2AE68 ${(progress * 100).toFixed(2)}%, rgba(195, 183, 172, 0.22) ${(progress * 100).toFixed(2)}%)`,
            }}
          />
        </div>

        <div className="receiver-controls">
          <button
            type="button"
            className={`primary-play-btn ${isPlaying ? 'is-playing' : ''}`}
            onClick={isOffline ? onRetryConnection : onTogglePlay}
          >
            <svg viewBox="0 0 16 16" className="primary-play-btn__icon" aria-hidden="true">
              {isPlaying ? (
                <g fill="currentColor">
                  <rect x="3.5" y="3" width="3" height="10" rx="0.8" />
                  <rect x="9.5" y="3" width="3" height="10" rx="0.8" />
                </g>
              ) : (
                <path d="M4.2 3.1 L13 8 L4.2 12.9 Z" fill="currentColor" />
              )}
            </svg>
            <span>{primaryLabel}</span>
          </button>

          <div className="receiver-secondary-group">
            <label className="volume-control" aria-label="音量">
              <span className="volume-control__label">音量</span>
              <input
                type="range"
                className="volume-control__slider"
                min={0}
                max={1}
                step={0.05}
                value={volume}
                onChange={(e) => onVolumeChange(Number(e.target.value))}
                aria-label="音量调节"
              />
            </label>

            <button
              type="button"
              className={`ctrl-chip ${sleepMinutes > 0 ? 'is-active' : ''}`}
              onClick={onCycleSleepTimer}
              title="睡眠定时（15 / 30 / 60 分钟，可取消）"
            >
              {sleepMinutes > 0 && sleepRemainingSec !== null
                ? `定时 ${Math.ceil(sleepRemainingSec / 60)}分`
                : '睡眠定时'}
            </button>

            <button
              type="button"
              className="ctrl-chip"
              onClick={onOpenSchedule}
            >
              节目单
            </button>

            <a href="/demo" className="ctrl-chip ctrl-chip--link">
              预演
            </a>
          </div>
        </div>
      </div>
    </section>
  );
}
