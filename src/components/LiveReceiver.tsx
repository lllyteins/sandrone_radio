import { useState } from 'react';
import { formatDurationMs } from '../engine/timeline';
import type { LivePublicEvent } from '../engine/liveClock';
import type { StageAudioMode } from '../config/stageMedia';

export type SleepTimerMinutes = 0 | 15 | 30 | 60;

export interface RoomAudioSettings {
  radioOnly: boolean;
  roomVolume: number;
  foleyEnabled: boolean;
  fireAmbienceEnabled: boolean;
  keepFireWhenPaused: boolean;
}

interface LiveReceiverProps {
  mode: 'live' | 'evergreen' | 'offline';
  isReplay: boolean;
  behindMs: number;
  isPlaying: boolean;
  currentEvent: LivePublicEvent | null;
  nextEvent: LivePublicEvent | null;
  musicBedLabel?: string | null;
  trackElapsedMs?: number | null;
  trackDurationMs?: number | null;
  currentTimeMs: number;
  /** Maximum seekable position (<= current live station position; never seek into future) */
  maxSeekMs: number;
  durationMs: number;
  isSpeaking: boolean;
  volume: number;
  isMasterMuted: boolean;
  roomAudio: RoomAudioSettings;
  stageAudioMode: StageAudioMode;
  stageIncludesFire: boolean;
  sleepMinutes: SleepTimerMinutes;
  sleepRemainingSec: number | null;
  errorMessage: string | null;
  onTogglePlay: () => void;
  onReturnToLive: () => void;
  onSeekReplay: (ms: number) => void;
  onVolumeChange: (vol: number) => void;
  onToggleMasterMute: () => void;
  onUpdateRoomAudio: (patch: Partial<RoomAudioSettings>) => void;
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
  musicBedLabel = null,
  trackElapsedMs = null,
  trackDurationMs = null,
  currentTimeMs,
  maxSeekMs,
  durationMs,
  isSpeaking,
  volume,
  isMasterMuted,
  roomAudio,
  stageAudioMode,
  stageIncludesFire,
  sleepMinutes,
  sleepRemainingSec,
  errorMessage,
  onTogglePlay,
  onReturnToLive,
  onSeekReplay,
  onVolumeChange,
  onToggleMasterMute,
  onUpdateRoomAudio,
  onCycleSleepTimer,
  onRetryConnection,
  onOpenSchedule,
}: LiveReceiverProps) {
  const [showRoomPopover, setShowRoomPopover] = useState(false);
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

      {showRoomPopover && (
        <div className="tts-popover" role="region" aria-label="房间声音控制">
          <div className="tts-popover__head">
            <div className="tts-popover__title-group">
              <span className="tts-popover__badge">房间声景</span>
            <span className="tts-popover__voice">
              {stageAudioMode === 'muted'
                ? '当前画面静音（请先在 /demo 试听确认）'
                : stageIncludesFire
                  ? '随画房间声（含炉火与动作）'
                  : '随画动作声可用'}
            </span>
          </div>
          <button
            type="button"
            className="tts-popover__close"
            onClick={() => setShowRoomPopover(false)}
          >
            收起
          </button>
        </div>

        <div className="tts-popover__controls">
          <button
            type="button"
            className={`tts-btn ${roomAudio.radioOnly ? 'is-active' : ''}`}
            onClick={() => onUpdateRoomAudio({ radioOnly: !roomAudio.radioOnly })}
            aria-pressed={roomAudio.radioOnly}
          >
            {roomAudio.radioOnly ? '仅听电台（已开启）' : '仅听电台'}
          </button>

          <label className="volume-control" aria-label="房间音量">
            <span className="volume-control__label">房间</span>
            <input
              type="range"
              className="volume-control__slider"
              min={0}
              max={1}
              step={0.05}
              disabled={roomAudio.radioOnly || isMasterMuted || stageAudioMode === 'muted'}
              value={roomAudio.roomVolume}
              onChange={(e) => onUpdateRoomAudio({ roomVolume: Number(e.target.value) })}
              aria-label="房间音量调节"
            />
          </label>

          <button
            type="button"
            className={`tts-btn ${!roomAudio.radioOnly && roomAudio.foleyEnabled ? 'is-active' : ''}`}
            disabled={roomAudio.radioOnly || stageAudioMode === 'muted'}
            onClick={() => onUpdateRoomAudio({ foleyEnabled: !roomAudio.foleyEnabled })}
            aria-pressed={roomAudio.foleyEnabled}
          >
            {stageIncludesFire ? '随画房间声' : '随画动作'}
          </button>

          <button
            type="button"
            className={`tts-btn ${roomAudio.keepFireWhenPaused ? 'is-active' : ''}`}
            disabled={roomAudio.radioOnly || stageAudioMode === 'muted'}
            onClick={() =>
              onUpdateRoomAudio({ keepFireWhenPaused: !roomAudio.keepFireWhenPaused })
            }
            aria-pressed={roomAudio.keepFireWhenPaused}
            title="暂停节目时是否保留整段随画房间声"
          >
            暂停保留房间声
          </button>
        </div>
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
            {musicBedLabel && (
              <div className="receiver-meta__bed" data-testid="music-bed-indicator">
                <span className="receiver-meta__bed-dot" aria-hidden="true" />
                <span>{musicBedLabel}</span>
              </div>
            )}
            <div className="receiver-meta__sub">
              {currentEvent?.kind === 'M' && currentEvent.credit
                ? `${currentEvent.credit}${
                    trackElapsedMs !== null && trackDurationMs !== null && trackDurationMs > 0
                      ? ` · 曲目 ${formatDurationMs(trackElapsedMs)}/${formatDurationMs(trackDurationMs)}`
                      : ''
                  }${nextEvent ? ` · 下一项：${nextEvent.title}` : ''}`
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
            onChange={(e) => {
              const requested = Number(e.target.value);
              onSeekReplay(Math.min(requested, maxSeekMs));
            }}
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
            <label className="volume-control" aria-label="节目音量">
              <button
                type="button"
                className="volume-mute-btn"
                onClick={onToggleMasterMute}
                aria-pressed={isMasterMuted}
                title={isMasterMuted ? '取消总静音' : '总静音（静音所有音轨）'}
              >
                {isMasterMuted ? '已静音' : '节目'}
              </button>
              <input
                type="range"
                className="volume-control__slider"
                min={0}
                max={1}
                step={0.05}
                value={isMasterMuted ? 0 : volume}
                onChange={(e) => onVolumeChange(Number(e.target.value))}
                aria-label="节目音量调节"
              />
            </label>

            <button
              type="button"
              className={`ctrl-chip ${showRoomPopover ? 'is-active' : ''}`}
              onClick={() => setShowRoomPopover((v) => !v)}
              aria-expanded={showRoomPopover}
            >
              房间
            </button>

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
