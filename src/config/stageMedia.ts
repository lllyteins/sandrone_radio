/**
 * Stage media asset configuration for Sandrone Radio (CH 0713).
 *
 * All URLs are intentionally empty (`null`) in Phase 1 so the app renders
 * the self-drawn CSS/SVG winter workshop with ZERO missing-asset network requests.
 *
 * When the final visual assets are ready, place them under `public/radio/`:
 *   - public/radio/sandrone-workshop-desktop.webp      (1920x1080)
 *   - public/radio/sandrone-workshop-mobile.webp       (1080x1920)
 *   - public/radio/sandrone-workshop-desktop-loop.mp4  (1280x720, 9.625s)
 *   - public/radio/sandrone-workshop-mobile-loop.mp4   (720x1280, 8.75s)
 *
 * Then set the corresponding paths below (e.g. '/radio/sandrone-workshop-desktop.webp').
 */

export interface StageMediaVariant {
  posterUrl: string | null;
  videoUrl: string | null;
  expectedPosterSize: { width: number; height: number };
  expectedVideoSize: { width: number; height: number };
  expectedVideoDurationSec: number;
  /** CSS object-position focal anchor to preserve face & hands */
  objectPosition: string;
}

export interface StageMediaConfig {
  desktop: StageMediaVariant;
  mobile: StageMediaVariant;
}

export const STAGE_MEDIA_CONFIG: StageMediaConfig = {
  desktop: {
    posterUrl: '/radio/sandrone-workshop-desktop.webp',
    videoUrl: '/radio/sandrone-workshop-desktop-loop.mp4',
    expectedPosterSize: { width: 1920, height: 1080 },
    expectedVideoSize: { width: 1280, height: 720 },
    expectedVideoDurationSec: 10.027,
    objectPosition: '53% 44%',
  },
  mobile: {
    posterUrl: '/radio/sandrone-workshop-mobile.webp',
    videoUrl: '/radio/sandrone-workshop-mobile-loop.mp4',
    expectedPosterSize: { width: 1080, height: 1920 },
    expectedVideoSize: { width: 720, height: 1280 },
    expectedVideoDurationSec: 10.027,
    objectPosition: '50% 46%',
  },
};
