import { useState } from 'react';
import type {
  PlaybackSpeed,
  ProgrammeDataset,
  ProgrammeMode,
  TimelineSnapshot,
} from '../types/radio';
import type { SpeechAvailability } from '../engine/speechAdapter';
import { formatDurationMs } from '../engine/timeline';

interface ReceiverProps {
  dataset: ProgrammeDataset;
  snapshot: TimelineSnapshot;
  isPlaying: boolean;
  speed: PlaybackSpeed;
  showSoundCues: boolean;
  ttsEnabled: boolean;
  ttsAvailability: SpeechAvailability;
  isMicSpeaking: boolean;
  onTogglePlay: () => void;
  onReplay: () => void;
  onSeek: (timeMs: number) => void;
  onJumpNext: () => void;
  onToggleSpeed: () => void;
  onToggleSoundCues: () => void;
  onSwitchMode: (mode: ProgrammeMode) => void;
  onToggleTtsFollow: () => void;
  onTestSpeakLine: () => void;
  onStopSpeak: () => void;
}

export function Receiver({
  dataset,
  snapshot,
  isPlaying,
  speed,
  showSoundCues,
  ttsEnabled,
  ttsAvailability,
  isMicSpeaking,
  onTogglePlay,
  onReplay,
  onSeek,
  onJumpNext,
  onToggleSpeed,
  onToggleSoundCues,
  onSwitchMode,
  onToggleTtsFollow,
  onTestSpeakLine,
  onStopSpeak,
}: ReceiverProps) {
  const [showTtsDrawer, setShowTtsDrawer] = useState(false);

  const primaryLabel = snapshot.isEnded
    ? '重看'
    : isPlaying
      ? '暂停'
      : snapshot.timeMs > 0
        ? '继续'
        : '开始预演';

  const handlePrimaryClick = () => {
    if (snapshot.isEnded) {
      onReplay();
    } else {
      onTogglePlay();
    }
  };

  const currentCardTitle = snapshot.currentEvent
    ? `${snapshot.currentEvent.code} · ${snapshot.currentEvent.title}`
    : snapshot.isEnded
      ? '本段预演已结束'
      : dataset.title;

  const currentCardSub =
    snapshot.currentEvent?.kind === 'M'
      ? `${snapshot.currentEvent.credit ?? '本台原创工作名'}${snapshot.nextEvent ? ` · 下一项：${snapshot.nextEvent.code} ${snapshot.nextEvent.title}` : ''}`
      : snapshot.nextEvent
        ? `下一项：${snapshot.nextEvent.code} ${snapshot.nextEvent.title}`
        : dataset.subtitle;

  return (
    <section className="receiver-shell" aria-label="深色黄铜收音机控制台">
      {/* Optional collapsible System TTS debug panel anchored above console */}
      {showTtsDrawer && (
        <div className="tts-popover" role="region" aria-label="系统试读调试面板">
          <div className="tts-popover__head">
            <div className="tts-popover__title-group">
              <span className="tts-popover__badge">调试音色 · 非正式配音</span>
              <span className="tts-popover__voice">
                {ttsAvailability.ready && ttsAvailability.selectedVoice
                  ? `本地语音：${ttsAvailability.selectedVoice.name} (${ttsAvailability.selectedVoice.lang})`
                  : '本地中文语音不可用'}
              </span>
            </div>
            <button
              type="button"
              className="tts-popover__close"
              onClick={() => setShowTtsDrawer(false)}
              aria-label="关闭系统试读面板"
            >
              收起
            </button>
          </div>

          {!ttsAvailability.ready && ttsAvailability.reason && (
            <p className="tts-popover__reason">{ttsAvailability.reason}</p>
          )}

          <div className="tts-popover__controls">
            <button
              type="button"
              className={`tts-btn ${ttsEnabled ? 'is-active' : ''}`}
              disabled={!ttsAvailability.ready}
              onClick={onToggleTtsFollow}
              aria-pressed={ttsEnabled}
            >
              {ttsEnabled ? '跟读已开启（仅 1×）' : '开启 1× 台词跟读'}
            </button>
            <button
              type="button"
              className="tts-btn"
              disabled={!ttsAvailability.ready}
              onClick={onTestSpeakLine}
            >
              试听一句
            </button>
            <button
              type="button"
              className="tts-btn"
              disabled={!isMicSpeaking && !ttsEnabled}
              onClick={onStopSpeak}
            >
              停止试读
            </button>
          </div>

          <p className="tts-popover__hint">
            仅朗读台词正文，不读预告、标题与声音提示；2× 倍速仅字幕。开发者本机 macOS 可选命令行测试：
            <code>say -v Tingting &quot;先别调。那点儿杂音是我这里的。&quot;</code>
          </p>
        </div>
      )}

      <div className="receiver-panel">
        {/* Top brass strip: mode switcher + fixed SW 7.130 MHz dial + real mic lamp */}
        <div className="receiver-top">
          <div className="mode-pills" role="group" aria-label="预演模式切换">
            <button
              type="button"
              className={`mode-pill ${dataset.mode === 'sample-90s' ? 'is-active' : ''}`}
              onClick={() => onSwitchMode('sample-90s')}
              aria-pressed={dataset.mode === 'sample-90s'}
            >
              90秒样片
            </button>
            <button
              type="button"
              className={`mode-pill ${dataset.mode === 'hour-20261229' ? 'is-active' : ''}`}
              onClick={() => onSwitchMode('hour-20261229')}
              aria-pressed={dataset.mode === 'hour-20261229'}
            >
              12·29 一小时
            </button>
          </div>

          {/* Fixed frequency dial SVG — warm gold ticks, amber needle pinned to 7.130 */}
          <div className="receiver-dial" aria-label="固定短波频率 SW 7.130 MHz">
            <svg viewBox="0 0 180 22" className="receiver-dial__svg" aria-hidden="true">
              <line x1="6" y1="15" x2="174" y2="15" stroke="#8f7248" strokeWidth="1" opacity="0.55" />
              {Array.from({ length: 17 }).map((_, i) => {
                const x = 10 + i * 10;
                const major = i % 4 === 0;
                return (
                  <line
                    key={i}
                    x1={x}
                    y1={major ? 7 : 11}
                    x2={x}
                    y2="15"
                    stroke="#b8935d"
                    strokeWidth={major ? 1.2 : 0.8}
                    opacity={major ? 0.85 : 0.5}
                  />
                );
              })}
              {/* Fixed amber pointer at 7.130 */}
              <line x1="104" y1="3" x2="104" y2="19" stroke="#F2AE68" strokeWidth="2" />
              <circle cx="104" cy="3" r="2" fill="#F2AE68" />
            </svg>
            <span className="receiver-dial__tag">无声预演</span>
          </div>

          <div
            className={`mic-lamp ${isMicSpeaking ? 'is-lit' : ''}`}
            title={isMicSpeaking ? '系统试读正在发声' : '话筒灯（仅系统试读真实发声时点亮）'}
            aria-label={isMicSpeaking ? '系统试读发声中' : '静音'}
          >
            <span className="mic-lamp__dot" />
            <span className="mic-lamp__label">{isMicSpeaking ? '试读中' : '静音'}</span>
          </div>
        </div>

        {/* Middle row: current broadcast event + separate thin progress scrubber */}
        <div className="receiver-meta">
          <div className="receiver-meta__info">
            <div className="receiver-meta__title" title={currentCardTitle}>
              {currentCardTitle}
            </div>
            <div className="receiver-meta__sub" title={currentCardSub}>
              {currentCardSub}
            </div>
          </div>
          <div className="receiver-meta__time">
            <span>{formatDurationMs(snapshot.timeMs)}</span>
            <span className="receiver-meta__slash">/</span>
            <span>{formatDurationMs(snapshot.durationMs)}</span>
          </div>
        </div>

        <div className="receiver-scrubber-wrap">
          <input
            type="range"
            className="receiver-scrubber"
            min={0}
            max={snapshot.durationMs}
            step={100}
            value={Math.round(snapshot.timeMs)}
            onChange={(e) => onSeek(Number(e.target.value))}
            aria-label="预演进度条"
            style={{
              background: `linear-gradient(to right, #F2AE68 ${(snapshot.progress * 100).toFixed(2)}%, rgba(195, 183, 172, 0.22) ${(snapshot.progress * 100).toFixed(2)}%)`,
            }}
          />
        </div>

        {/* Bottom controls row */}
        <div className="receiver-controls">
          <button
            type="button"
            className={`primary-play-btn ${isPlaying ? 'is-playing' : ''}`}
            onClick={handlePrimaryClick}
          >
            <svg viewBox="0 0 16 16" className="primary-play-btn__icon" aria-hidden="true">
              {snapshot.isEnded ? (
                <path
                  d="M3.5 8a4.5 4.5 0 1 1 1.3 3.2M3.5 4.5V8H7"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.7"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
              ) : isPlaying ? (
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
            <button
              type="button"
              className={`ctrl-chip ${speed === 2 ? 'is-active' : ''}`}
              onClick={onToggleSpeed}
              aria-label={`当前倍速 ${speed}x，点击切换`}
            >
              {speed}×
            </button>

            <button
              type="button"
              className="ctrl-chip"
              onClick={onJumpNext}
              disabled={snapshot.isEnded}
              title="跳至下一段"
            >
              下一段
            </button>

            <button
              type="button"
              className={`ctrl-chip ${showSoundCues ? 'is-active' : ''}`}
              onClick={onToggleSoundCues}
              aria-pressed={showSoundCues}
              title="切换器物声与音乐淡入文字提示"
            >
              声音提示
            </button>

            <button
              type="button"
              className={`ctrl-chip ${showTtsDrawer || ttsEnabled ? 'is-voice-active' : ''}`}
              onClick={() => setShowTtsDrawer((v) => !v)}
              aria-expanded={showTtsDrawer}
            >
              系统试读
            </button>
          </div>
        </div>
      </div>
    </section>
  );
}
