/**
 * Stage media asset manifest for Sandrone Radio (CH 0713).
 *
 * Audio policy (Iter 06):
 * - audioMode: 'muted' | 'embedded_foley' | 'embedded_scene'
 * - Current 10s debug MP4 loops stay `audioMode: 'muted'` on `/` until human-ear audited
 *   via `/demo`'s isolated video-audio audition controls.
 * - `includesFireAudio`: if true, disables separate Bus-3 fireplace ambience to avoid double fire.
 */

export type StageAudioMode = 'muted' | 'embedded_foley' | 'embedded_scene';

export interface StageMediaVariant {
  version: string;
  aspect: '16:9' | '9:16';
  posterUrl: string | null;
  videoUrl: string | null;
  expectedPosterSize: { width: number; height: number };
  expectedVideoSize: { width: number; height: number };
  expectedVideoDurationSec: number;
  /** CSS object-position focal anchor to preserve face & hands */
  objectPosition: string;
  /** Embedded MP4 audio classification */
  audioMode: StageAudioMode;
  /** True if the video track already contains continuous fireplace sound */
  includesFireAudio: boolean;
  /** Default relative gain (0..1) when embedded audio is enabled by user gesture */
  gain: number;
}

export interface StageMediaConfig {
  desktop: StageMediaVariant;
  mobile: StageMediaVariant;
}

export const STAGE_MEDIA_CONFIG: StageMediaConfig = {
  desktop: {
    version: 'firelight-30-v1',
    aspect: '16:9',
    posterUrl: '/radio/sandrone-workshop-desktop.webp?v=firelight-30-v1',
    videoUrl: '/radio/sandrone-workshop-desktop-loop.mp4?v=firelight-30-v1',
    expectedPosterSize: { width: 1280, height: 720 },
    expectedVideoSize: { width: 1280, height: 720 },
    expectedVideoDurationSec: 30,
    objectPosition: '53% 44%',
    audioMode: 'muted',
    includesFireAudio: true,
    gain: 0.72,
  },
  mobile: {
    version: 'firelight-30-v1',
    aspect: '9:16',
    posterUrl: '/radio/sandrone-workshop-mobile.webp?v=firelight-30-v1',
    videoUrl: '/radio/sandrone-workshop-mobile-loop.mp4?v=firelight-30-v1',
    expectedPosterSize: { width: 720, height: 1280 },
    expectedVideoSize: { width: 720, height: 1280 },
    expectedVideoDurationSec: 30,
    objectPosition: '50% 46%',
    audioMode: 'muted',
    includesFireAudio: true,
    gain: 0.72,
  },
};
