import type { CaptionCue, SoundCue } from '../types/radio';

interface CaptionProps {
  activeCaption: CaptionCue | null;
  isCaptionVoiceWindow: boolean;
  activeSoundCues: SoundCue[];
  showSoundCues: boolean;
  isMicSpeaking: boolean;
  isEnded: boolean;
}

export function Caption({
  activeCaption,
  isCaptionVoiceWindow,
  activeSoundCues,
  showSoundCues,
  isMicSpeaking,
  isEnded,
}: CaptionProps) {
  const visibleSoundCues = showSoundCues ? activeSoundCues : [];
  const hasContent = Boolean(activeCaption) || visibleSoundCues.length > 0 || isEnded;

  return (
    <section
      className={`caption-dock ${hasContent ? 'has-content' : ''}`}
      aria-live="polite"
      aria-atomic="true"
      aria-label="台词字幕与声音提示"
    >
      {visibleSoundCues.length > 0 && (
        <div className="caption-sound-row" aria-label="声音与导播提示">
          {visibleSoundCues.map((cue) => (
            <span key={cue.id} className={`sound-pill sound-pill--${cue.kind}`}>
              <span className="sound-pill__dot" aria-hidden="true" />
              {cue.label}
            </span>
          ))}
        </div>
      )}

      {activeCaption && (
        <div className={`caption-box ${isCaptionVoiceWindow ? 'is-speaking-window' : 'is-lingering'}`}>
          <span
            className={`caption-box__voice-bar ${isMicSpeaking ? 'is-mic-live' : ''}`}
            aria-hidden="true"
          />
          <p className="caption-box__text">{activeCaption.text}</p>
        </div>
      )}

      {isEnded && !activeCaption && (
        <div className="caption-ended">
          预演结束 · 可在控制台点击「重看」或拖动进度条回看任意时刻
        </div>
      )}
    </section>
  );
}
