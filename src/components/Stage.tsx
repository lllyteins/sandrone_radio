import { memo, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { STAGE_MEDIA_CONFIG } from '../config/stageMedia';

interface StageProps {
  isPortrait: boolean;
  isPureView: boolean;
  onExitPureView: () => void;
  /** Bus-2 embedded video audio: always false by default; only true after explicit user gesture */
  stageAudioEnabled?: boolean;
  /** Effective volume (0..1) after room slider + speech ducking */
  stageAudioVolume?: number;
  /** Debug-only override in /demo allowing audition of audioMode='muted' MP4 tracks */
  allowMutedAudition?: boolean;
  /** Monotonic counter incremented by parent on user gestures to retry blocked video.play() */
  resumeTrigger?: number;
  /** Explicit design-debug opt-in for legacy SVG diorama (ALWAYS false on production routes) */
  allowLegacySvg?: boolean;
}

type VideoWithRVFC = HTMLVideoElement & {
  requestVideoFrameCallback?: (cb: () => void) => number;
  cancelVideoFrameCallback?: (handle: number) => void;
};

function isLegacySvgDebugEnabled(propFlag?: boolean): boolean {
  if (propFlag === true) return true;
  if (typeof window === 'undefined') return false;
  try {
    return new URLSearchParams(window.location.search).get('debugSvg') === '1';
  } catch {
    return false;
  }
}

function computeAllowVideo(): boolean {
  if (typeof window === 'undefined') return false;
  const prefersReduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false;
  const conn = (navigator as Navigator & { connection?: { saveData?: boolean } }).connection;
  const saveData = Boolean(conn?.saveData);
  return !prefersReduced && !saveData;
}

function StageInner({
  isPortrait,
  isPureView,
  onExitPureView,
  stageAudioEnabled = false,
  stageAudioVolume = 0,
  allowMutedAudition = false,
  resumeTrigger = 0,
  allowLegacySvg = false,
}: StageProps) {
  const variant = isPortrait ? STAGE_MEDIA_CONFIG.mobile : STAGE_MEDIA_CONFIG.desktop;
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const posterImgRef = useRef<HTMLImageElement | null>(null);
  const activePosterUrlRef = useRef(variant.posterUrl);
  const activeVideoUrlRef = useRef(variant.videoUrl);
  const switchGenRef = useRef(1);
  const frameCancelRef = useRef<(() => void) | null>(null);
  const lastResumeTriggerRef = useRef(resumeTrigger);
  const pendingPhaseRef = useRef<{ phaseSec: number; capturedAtPerf: number; wasPlaying: boolean } | null>(null);
  const lastValidPosterRef = useRef<{ url: string; objectPosition: string } | null>(null);

  const [generation, setGeneration] = useState(1);
  const [posterDecoded, setPosterDecoded] = useState(false);
  const [videoReady, setVideoReady] = useState(false);
  const [posterFailed, setPosterFailed] = useState(false);
  const [videoFailed, setVideoFailed] = useState(false);
  const [videoResumeBlocked, setVideoResumeBlocked] = useState(false);
  const [allowVideo, setAllowVideo] = useState<boolean>(() => computeAllowVideo());
  const [retainedPoster, setRetainedPoster] = useState<{ url: string; objectPosition: string } | null>(null);

  const showLegacySvg = isLegacySvgDebugEnabled(allowLegacySvg);

  const cancelPendingFrameCommit = () => {
    if (frameCancelRef.current) {
      frameCancelRef.current();
      frameCancelRef.current = null;
    }
  };

  const scheduleVideoFrameCommit = (vid: HTMLVideoElement, gen: number, expectedUrl: string | null) => {
    cancelPendingFrameCommit();
    if (!expectedUrl || gen !== switchGenRef.current || activeVideoUrlRef.current !== expectedUrl) return;
    const commit = () => {
      frameCancelRef.current = null;
      if (gen !== switchGenRef.current || activeVideoUrlRef.current !== expectedUrl) return;
      if (vid !== videoRef.current) return;
      setVideoReady(true);
      setRetainedPoster(null);
    };
    const v = vid as VideoWithRVFC;
    if (typeof v.requestVideoFrameCallback === 'function') {
      const handle = v.requestVideoFrameCallback(commit);
      frameCancelRef.current = () => {
        try {
          v.cancelVideoFrameCallback?.(handle);
        } catch {
          // ignore
        }
      };
      return;
    }
    if (typeof requestAnimationFrame === 'function') {
      const rafId = requestAnimationFrame(commit);
      frameCancelRef.current = () => cancelAnimationFrame(rafId);
      return;
    }
    commit();
  };

  // Capture video phase & bump generation in layout effect cleanup BEFORE source switch
  useLayoutEffect(() => {
    activePosterUrlRef.current = variant.posterUrl;
    activeVideoUrlRef.current = variant.videoUrl;
    const curGen = switchGenRef.current;
    setGeneration(curGen);
    return () => {
      cancelPendingFrameCommit();
      const vid = videoRef.current;
      if (vid && Number.isFinite(vid.currentTime) && vid.currentTime > 0) {
        pendingPhaseRef.current = {
          phaseSec: vid.currentTime,
          capturedAtPerf: typeof performance !== 'undefined' ? performance.now() : 0,
          wasPlaying: !vid.paused,
        };
      }
      if (lastValidPosterRef.current) {
        setRetainedPoster(lastValidPosterRef.current);
      }
      switchGenRef.current += 1;
    };
  }, [variant.posterUrl, variant.videoUrl]);

  useEffect(() => {
    setPosterDecoded(false);
    setVideoReady(false);
    setPosterFailed(false);
    setVideoFailed(false);
    setVideoResumeBlocked(false);

    // Handle already-cached poster immediately via decode() or naturalWidth
    const img = posterImgRef.current;
    const gen = switchGenRef.current;
    const targetPoster = variant.posterUrl;
    if (img && targetPoster && img.complete && img.naturalWidth > 0) {
      const markDecoded = () => {
        if (gen !== switchGenRef.current || activePosterUrlRef.current !== targetPoster) return;
        lastValidPosterRef.current = { url: targetPoster, objectPosition: variant.objectPosition };
        setPosterDecoded(true);
        setRetainedPoster(null);
      };
      if (typeof img.decode === 'function') {
        img.decode().then(markDecoded, markDecoded);
      } else {
        markDecoded();
      }
    }
  }, [variant.posterUrl, variant.videoUrl, variant.objectPosition]);

  useEffect(() => {
    if (typeof window === 'undefined' || !window.matchMedia) return;
    const mq = window.matchMedia('(prefers-reduced-motion: reduce)');
    const onChange = () => setAllowVideo(computeAllowVideo());
    mq.addEventListener?.('change', onChange);
    return () => mq.removeEventListener?.('change', onChange);
  }, []);

  const canUnmuteVideo =
    stageAudioEnabled &&
    stageAudioVolume > 0 &&
    allowVideo &&
    !videoFailed &&
    (variant.audioMode !== 'muted' || allowMutedAudition);

  const applyVideoAudioState = (video: HTMLVideoElement) => {
    const clampedVol = Math.max(0, Math.min(1, stageAudioVolume * variant.gain));
    video.muted = !canUnmuteVideo;
    video.volume = canUnmuteVideo ? clampedVol : 0;
  };

  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;
    applyVideoAudioState(video);
  }, [canUnmuteVideo, stageAudioVolume, variant.gain, variant.videoUrl]);

  useEffect(() => {
    const video = videoRef.current;
    if (!video || !variant.videoUrl || !allowVideo || videoFailed) return;

    const handleVisibility = () => {
      if (document.hidden) {
        video.pause();
      } else {
        applyVideoAudioState(video);
        video.play().then(
          () => setVideoResumeBlocked(false),
          () => setVideoResumeBlocked(true)
        );
      }
    };

    document.addEventListener('visibilitychange', handleVisibility);
    return () => document.removeEventListener('visibilitychange', handleVisibility);
  }, [variant.videoUrl, allowVideo, videoFailed, canUnmuteVideo, stageAudioVolume, variant.gain]);

  // Retry blocked video.play() ONLY when resumeTrigger strictly advances on a fresh user gesture
  useEffect(() => {
    if (resumeTrigger === lastResumeTriggerRef.current) return;
    lastResumeTriggerRef.current = resumeTrigger;
    const video = videoRef.current;
    if (!video || !variant.videoUrl || !allowVideo || videoFailed) return;
    if (!videoResumeBlocked && !video.paused) return;
    applyVideoAudioState(video);
    video.play().then(
      () => setVideoResumeBlocked(false),
      () => setVideoResumeBlocked(true)
    );
  }, [resumeTrigger, variant.videoUrl, allowVideo, videoFailed, videoResumeBlocked, canUnmuteVideo, stageAudioVolume, variant.gain]);

  const hasPoster = Boolean(variant.posterUrl) && !posterFailed;
  const hasVideo = Boolean(variant.videoUrl) && allowVideo && !videoFailed;
  const visibleLayer =
    hasVideo && videoReady
      ? 'video'
      : hasPoster && posterDecoded
        ? 'poster'
        : retainedPoster
          ? 'retained'
          : 'base';

  return (
    <div
      className={`stage-root ${isPureView ? 'stage-root--pure' : ''}`}
      data-stage-orientation={isPortrait ? 'portrait' : 'landscape'}
      data-stage-gen={generation}
      data-stage-layer={visibleLayer}
      data-stage-poster-decoded={posterDecoded ? 'true' : 'false'}
      data-stage-video-ready={videoReady ? 'true' : 'false'}
      data-stage-legacy-svg={showLegacySvg ? 'true' : 'false'}
      onClick={isPureView ? onExitPureView : undefined}
      role={isPureView ? 'button' : undefined}
      tabIndex={isPureView ? 0 : undefined}
      aria-label={isPureView ? '轻触返回界面' : '至冬炉边工坊场景'}
      onKeyDown={
        isPureView
          ? (e) => {
              if (e.key === 'Enter' || e.key === ' ' || e.code === 'Space') {
                e.preventDefault();
                e.stopPropagation();
                onExitPureView();
              }
            }
          : undefined
      }
    >
      {/* Legacy SVG diorama is NEVER mounted on production routes; opt-in via ?debugSvg=1 only */}
      {showLegacySvg && (
      <svg
        className="stage-svg"
        viewBox={isPortrait ? '0 0 1080 1920' : '0 0 1920 1080'}
        preserveAspectRatio="xMidYMid slice"
        aria-hidden="true"
      >
        <defs>
          {/* Ambient room wall gradient */}
          <linearGradient id="wallGrad" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stopColor="#141824" />
            <stop offset="52%" stopColor="#1c191d" />
            <stop offset="100%" stopColor="#261b18" />
          </linearGradient>

          {/* Distant winter night sky through narrow arched window */}
          <linearGradient id="snowSky" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#16283e" />
            <stop offset="55%" stopColor="#2c4a6b" />
            <stop offset="100%" stopColor="#56789c" />
          </linearGradient>

          {/* Cold moonlit frost spill from window */}
          <radialGradient id="windowSpill" cx="27%" cy="34%" r="42%">
            <stop offset="0%" stopColor="#8bb8db" stopOpacity="0.22" />
            <stop offset="55%" stopColor="#4c7296" stopOpacity="0.08" />
            <stop offset="100%" stopColor="#0d1018" stopOpacity="0" />
          </radialGradient>

          {/* Warm hearth glow on the right */}
          <radialGradient id="hearthGlow" cx="84%" cy="62%" r="46%">
            <stop offset="0%" stopColor="#f2a255" stopOpacity="0.42" />
            <stop offset="38%" stopColor="#b85b2c" stopOpacity="0.18" />
            <stop offset="100%" stopColor="#191314" stopOpacity="0" />
          </radialGradient>

          {/* Fireplace inner ember gradient */}
          <radialGradient id="emberCore" cx="50%" cy="72%" r="55%">
            <stop offset="0%" stopColor="#ffd79b" />
            <stop offset="40%" stopColor="#e8863c" />
            <stop offset="80%" stopColor="#7a2c18" />
            <stop offset="100%" stopColor="#281210" />
          </radialGradient>

          {/* Burgundy velvet armchair gradient */}
          <linearGradient id="chairVelvet" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#652630" />
            <stop offset="55%" stopColor="#4a1a22" />
            <stop offset="100%" stopColor="#2d0f15" />
          </linearGradient>

          {/* Dark polished hardwood floor */}
          <linearGradient id="floorGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#1d1413" />
            <stop offset="45%" stopColor="#140f11" />
            <stop offset="100%" stopColor="#0b0b10" />
          </linearGradient>

          {/* Warm timber beam */}
          <linearGradient id="beamWood" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#35251e" />
            <stop offset="50%" stopColor="#251914" />
            <stop offset="100%" stopColor="#17100d" />
          </linearGradient>

          {/* Miniature shadowbox vignette */}
          <radialGradient id="dioramaVignette" cx="52%" cy="46%" r="64%">
            <stop offset="50%" stopColor="#0d1018" stopOpacity="0" />
            <stop offset="100%" stopColor="#080a0f" stopOpacity="0.78" />
          </radialGradient>
        </defs>

        {isPortrait ? (
          /* Portrait 1080x1920 independent vertical composition */
          <g>
            <rect width="1080" height="1920" fill="url(#wallGrad)" />

            {/* Ceiling beams */}
            <rect x="0" y="0" width="1080" height="72" fill="url(#beamWood)" />
            <rect x="0" y="72" width="1080" height="10" fill="#0e0a09" opacity="0.65" />

            {/* Narrow snow-blue arched window (left-back) */}
            <g transform="translate(115, 220)">
              <path
                d="M0 440 L0 120 A110 110 0 0 1 220 120 L220 440 Z"
                fill="#0f1520"
                stroke="#3a2d28"
                strokeWidth="16"
              />
              <path
                d="M14 432 L14 124 A96 96 0 0 1 206 124 L206 432 Z"
                fill="url(#snowSky)"
              />
              {/* Distant snowy pine silhouettes */}
              <path
                d="M14 432 L54 360 L82 396 L128 332 L170 388 L206 348 L206 432 Z"
                fill="#1b2d42"
                opacity="0.72"
              />
              {/* Window mullions */}
              <line x1="110" y1="28" x2="110" y2="432" stroke="#2c2321" strokeWidth="8" />
              <line x1="14" y1="186" x2="206" y2="186" stroke="#2c2321" strokeWidth="7" />
              <line x1="14" y1="308" x2="206" y2="308" stroke="#2c2321" strokeWidth="7" />
              {/* Subtle snow sill */}
              <rect x="-14" y="434" width="248" height="22" rx="4" fill="#322520" />
              <rect x="8" y="426" width="204" height="8" rx="4" fill="#a8c9e2" opacity="0.35" />
            </g>

            {/* Built-in bookshelf (center-back) */}
            <g transform="translate(410, 250)">
              <rect x="0" y="0" width="320" height="430" rx="4" fill="#181214" stroke="#31231e" strokeWidth="10" />
              <rect x="10" y="102" width="300" height="12" fill="#2c1f1a" />
              <rect x="10" y="216" width="300" height="12" fill="#2c1f1a" />
              <rect x="10" y="330" width="300" height="12" fill="#2c1f1a" />
              {/* Books */}
              <rect x="26" y="34" width="20" height="68" fill="#46282a" />
              <rect x="50" y="42" width="16" height="60" fill="#2d3b4a" />
              <rect x="70" y="28" width="22" height="74" fill="#5e432c" />
              <rect x="96" y="46" width="18" height="56" fill="#34262b" />
              <rect x="148" y="38" width="18" height="64" fill="#4f2930" />
              <rect x="170" y="32" width="22" height="70" fill="#2a3542" />
              <rect x="24" y="140" width="24" height="76" fill="#3a2c24" />
              <rect x="52" y="154" width="18" height="62" fill="#59352b" />
              <rect x="190" y="146" width="20" height="70" fill="#2f3f4c" />
              <rect x="214" y="138" width="24" height="78" fill="#4b242c" />
              {/* Small brass clockwork sphere on shelf */}
              <circle cx="268" cy="186" r="20" fill="none" stroke="#9e7a4c" strokeWidth="3" opacity="0.65" />
              <circle cx="268" cy="186" r="6" fill="#c79b60" opacity="0.55" />
            </g>

            {/* Right warm hearth */}
            <g transform="translate(795, 590)">
              <rect x="0" y="0" width="285" height="540" fill="#241b1b" />
              <rect x="-18" y="-18" width="303" height="28" rx="4" fill="#382822" />
              <path d="M36 540 L36 170 A92 92 0 0 1 220 170 L220 540 Z" fill="#120c0c" />
              <ellipse cx="128" cy="475" rx="76" ry="52" fill="url(#emberCore)" opacity="0.88" />
              {/* Firewood silhouette */}
              <rect x="74" y="484" width="108" height="16" rx="6" fill="#261410" transform="rotate(-7 128 492)" />
              <rect x="82" y="492" width="96" height="14" rx="6" fill="#1e0f0c" transform="rotate(8 128 498)" />
            </g>

            {/* Dark wooden floor */}
            <rect x="0" y="1120" width="1080" height="800" fill="url(#floorGrad)" />
            <line x1="0" y1="1120" x2="1080" y2="1120" stroke="#362620" strokeWidth="6" />
            {/* Floorboard perspective lines */}
            <line x1="220" y1="1120" x2="40" y2="1920" stroke="#0a090c" strokeWidth="3" opacity="0.55" />
            <line x1="460" y1="1120" x2="360" y2="1920" stroke="#0a090c" strokeWidth="3" opacity="0.55" />
            <line x1="700" y1="1120" x2="780" y2="1920" stroke="#0a090c" strokeWidth="3" opacity="0.55" />

            {/* Burgundy armchair — centered slightly right, empty space reserved for character */}
            <g transform="translate(320, 740)">
              {/* Backrest */}
              <path
                d="M44 40 Q220 -18 396 40 L412 365 L28 365 Z"
                fill="url(#chairVelvet)"
                stroke="#270e13"
                strokeWidth="6"
              />
              {/* Subtle golden trim piping */}
              <path
                d="M54 52 Q220 0 386 52"
                fill="none"
                stroke="#b68a52"
                strokeWidth="2.5"
                opacity="0.45"
              />
              {/* Armrests */}
              <rect x="0" y="218" width="76" height="184" rx="34" fill="#461820" stroke="#240d11" strokeWidth="5" />
              <rect x="364" y="218" width="76" height="184" rx="34" fill="#461820" stroke="#240d11" strokeWidth="5" />
              {/* Seat cushion */}
              <rect x="64" y="318" width="312" height="86" rx="22" fill="#561f28" />
              {/* Chair legs */}
              <rect x="44" y="400" width="22" height="72" rx="4" fill="#211411" />
              <rect x="374" y="400" width="22" height="72" rx="4" fill="#211411" />
            </g>

            {/* Coffee table & miniature brass radio (lower left-center) */}
            <g transform="translate(110, 1140)">
              <ellipse cx="195" cy="96" rx="188" ry="34" fill="#090708" opacity="0.55" />
              <rect x="20" y="18" width="350" height="22" rx="8" fill="#3a2820" />
              <rect x="58" y="40" width="18" height="76" fill="#241813" />
              <rect x="314" y="40" width="18" height="76" fill="#241813" />
              {/* Miniature radio receiver on table */}
              <rect x="78" y="-44" width="116" height="62" rx="10" fill="#251d1b" stroke="#8a6c44" strokeWidth="2.5" />
              <rect x="92" y="-30" width="52" height="20" rx="3" fill="#151213" stroke="#a6814e" strokeWidth="1.5" />
              <line x1="118" y1="-30" x2="118" y2="-10" stroke="#f2ae68" strokeWidth="2" />
              <circle cx="168" cy="-20" r="8" fill="#8a6c44" opacity="0.8" />
              {/* Porcelain teacup with gold rim */}
              <path d="M236 -10 L272 -10 L266 16 L242 16 Z" fill="#dcd3c6" />
              <line x1="236" y1="-9" x2="272" y2="-9" stroke="#cfa263" strokeWidth="2" />
            </g>

            {/* Lighting overlays */}
            <rect width="1080" height="1920" fill="url(#windowSpill)" />
            <rect width="1080" height="1920" fill="url(#hearthGlow)" />
            <rect width="1080" height="1920" fill="url(#dioramaVignette)" />
          </g>
        ) : (
          /* Desktop 1920x1080 landscape composition — eye anchor (53%, 44%), protected zone x43-65% y21-71% */
          <g>
            <rect width="1920" height="1080" fill="url(#wallGrad)" />

            {/* Overhead timber beams */}
            <rect x="0" y="0" width="1920" height="58" fill="url(#beamWood)" />
            <rect x="0" y="58" width="1920" height="10" fill="#0b0807" opacity="0.6" />
            <rect x="260" y="58" width="38" height="710" fill="#211713" opacity="0.85" />
            <rect x="1480" y="58" width="38" height="710" fill="#211713" opacity="0.85" />

            {/* Distant snow-blue narrow arched window (left of center) */}
            <g transform="translate(360, 148)">
              <path
                d="M0 440 L0 112 A104 104 0 0 1 208 112 L208 440 Z"
                fill="#0e141f"
                stroke="#3a2c25"
                strokeWidth="16"
              />
              <path
                d="M14 432 L14 114 A90 90 0 0 1 194 114 L194 432 Z"
                fill="url(#snowSky)"
              />
              {/* Distant winter ridge & pine silhouettes */}
              <path
                d="M14 432 L54 358 L84 392 L124 334 L164 388 L194 348 L194 432 Z"
                fill="#192c42"
                opacity="0.72"
              />
              {/* Subtle frost specks */}
              <circle cx="56" cy="148" r="2.5" fill="#d8ecff" opacity="0.45" />
              <circle cx="144" cy="126" r="2" fill="#d8ecff" opacity="0.4" />
              <circle cx="132" cy="236" r="2.5" fill="#d8ecff" opacity="0.35" />
              <circle cx="68" cy="276" r="1.8" fill="#d8ecff" opacity="0.38" />
              {/* Mullions */}
              <line x1="104" y1="24" x2="104" y2="432" stroke="#2c221e" strokeWidth="8" />
              <line x1="14" y1="184" x2="194" y2="184" stroke="#2c221e" strokeWidth="7" />
              <line x1="14" y1="306" x2="194" y2="306" stroke="#2c221e" strokeWidth="7" />
              {/* Window sill with faint paper star resting near corner */}
              <rect x="-14" y="434" width="236" height="20" rx="4" fill="#32251f" />
              <rect x="8" y="426" width="192" height="7" rx="3" fill="#a8c9e2" opacity="0.35" />
              <polygon
                points="158,150 162,160 173,160 164,166 168,176 158,170 148,176 152,166 143,160 154,160"
                fill="#e7d9bd"
                opacity="0.58"
              />
            </g>

            {/* Warm wooden bookshelf behind armchair */}
            <g transform="translate(650, 178)">
              <rect x="0" y="0" width="460" height="450" rx="4" fill="#171214" stroke="#31231d" strokeWidth="12" />
              <rect x="10" y="108" width="440" height="12" fill="#2c1f1a" />
              <rect x="10" y="224" width="440" height="12" fill="#2c1f1a" />
              <rect x="10" y="340" width="440" height="12" fill="#2c1f1a" />
              {/* Curated books & brass instruments */}
              <rect x="28" y="34" width="22" height="74" fill="#46282a" />
              <rect x="54" y="44" width="18" height="64" fill="#2c3b4a" />
              <rect x="76" y="28" width="24" height="80" fill="#5e432c" />
              <rect x="104" y="48" width="18" height="60" fill="#34262b" />
              <rect x="292" y="38" width="20" height="70" fill="#4d262e" />
              <rect x="316" y="30" width="24" height="78" fill="#2b3744" />
              <rect x="344" y="46" width="18" height="62" fill="#543c29" />
              <rect x="380" y="40" width="20" height="68" fill="#3a2a26" />
              <rect x="34" y="148" width="24" height="76" fill="#3a2b23" />
              <rect x="62" y="160" width="18" height="64" fill="#58342a" />
              <rect x="310" y="152" width="22" height="72" fill="#2f3e4b" />
              <rect x="336" y="142" width="26" height="82" fill="#4c242c" />
              {/* Small brass astrolabe ring */}
              <circle cx="404" cy="190" r="22" fill="none" stroke="#a6814e" strokeWidth="3" opacity="0.6" />
              <circle cx="404" cy="190" r="6" fill="#c79b60" opacity="0.5" />
            </g>

            {/* Right warm stone/wood hearth */}
            <g transform="translate(1310, 326)">
              <rect x="0" y="0" width="320" height="442" fill="#231a1a" />
              <rect x="-20" y="-22" width="360" height="28" rx="4" fill="#392922" />
              {/* Mantelpiece brass candlestick & small clock */}
              <rect x="32" y="-66" width="10" height="44" fill="#8b6b43" opacity="0.7" />
              <circle cx="37" cy="-70" r="4" fill="#f2ae68" opacity="0.75" />
              {/* Fireplace opening */}
              <path d="M52 442 L52 162 A108 108 0 0 1 268 162 L268 442 Z" fill="#100a0a" />
              <ellipse cx="160" cy="390" rx="92" ry="58" fill="url(#emberCore)" opacity="0.9" />
              <rect x="96" y="396" width="128" height="16" rx="7" fill="#24120e" transform="rotate(-6 160 404)" />
              <rect x="106" y="406" width="112" height="15" rx="7" fill="#1b0d0b" transform="rotate(7 160 412)" />
            </g>

            {/* Dark wooden floor */}
            <rect x="0" y="768" width="1920" height="312" fill="url(#floorGrad)" />
            <line x1="0" y1="768" x2="1920" y2="768" stroke="#362620" strokeWidth="6" />
            {/* Perspective floorboards */}
            <line x1="380" y1="768" x2="120" y2="1080" stroke="#09080c" strokeWidth="3" opacity="0.55" />
            <line x1="680" y1="768" x2="540" y2="1080" stroke="#09080c" strokeWidth="3" opacity="0.55" />
            <line x1="980" y1="768" x2="980" y2="1080" stroke="#09080c" strokeWidth="3" opacity="0.55" />
            <line x1="1280" y1="768" x2="1440" y2="1080" stroke="#09080c" strokeWidth="3" opacity="0.55" />
            <line x1="1580" y1="768" x2="1840" y2="1080" stroke="#09080c" strokeWidth="3" opacity="0.55" />

            {/* Burgundy armchair slightly right of center — empty space preserved for character */}
            <g transform="translate(830, 428)">
              <ellipse cx="195" cy="392" rx="196" ry="26" fill="#080608" opacity="0.58" />
              <path
                d="M36 36 Q195 -18 354 36 L368 310 L22 310 Z"
                fill="url(#chairVelvet)"
                stroke="#250d12"
                strokeWidth="6"
              />
              <path
                d="M46 48 Q195 -2 344 48"
                fill="none"
                stroke="#b88c54"
                strokeWidth="2.5"
                opacity="0.45"
              />
              <rect x="-4" y="186" width="68" height="156" rx="30" fill="#461820" stroke="#220c10" strokeWidth="5" />
              <rect x="326" y="186" width="68" height="156" rx="30" fill="#461820" stroke="#220c10" strokeWidth="5" />
              <rect x="54" y="274" width="282" height="76" rx="20" fill="#571f28" />
              <rect x="40" y="346" width="20" height="52" rx="4" fill="#1f1310" />
              <rect x="330" y="346" width="20" height="52" rx="4" fill="#1f1310" />
            </g>

            {/* Coffee table with antique radio & porcelain cup (left-front of armchair) */}
            <g transform="translate(590, 742)">
              <ellipse cx="150" cy="86" rx="158" ry="24" fill="#080608" opacity="0.55" />
              <rect x="12" y="14" width="276" height="18" rx="7" fill="#3a2820" />
              <rect x="44" y="32" width="15" height="60" fill="#241813" />
              <rect x="241" y="32" width="15" height="60" fill="#241813" />
              {/* Miniature antique radio on coffee table */}
              <rect x="52" y="-36" width="96" height="50" rx="8" fill="#241c1a" stroke="#8a6c44" strokeWidth="2.2" />
              <rect x="64" y="-24" width="44" height="16" rx="3" fill="#141112" stroke="#a6814e" strokeWidth="1.4" />
              <line x1="86" y1="-24" x2="86" y2="-8" stroke="#f2ae68" strokeWidth="1.8" />
              <circle cx="128" cy="-16" r="7" fill="#8a6c44" opacity="0.82" />
              {/* Delicate porcelain teacup with gold rim */}
              <path d="M188 -6 L218 -6 L213 13 L193 13 Z" fill="#dcd3c6" />
              <line x1="188" y1="-5" x2="218" y2="-5" stroke="#cfa263" strokeWidth="1.8" />
              <ellipse cx="203" cy="14" rx="22" ry="4" fill="#cfc5b7" opacity="0.7" />
            </g>

            {/* Lighting overlays */}
            <rect width="1920" height="1080" fill="url(#windowSpill)" />
            <rect width="1920" height="1080" fill="url(#hearthGlow)" />
            <rect width="1920" height="1080" fill="url(#dioramaVignette)" />
          </g>
        )}
      </svg>
      )}

      {/* Retained previous-orientation static poster while new orientation decodes (zero double audio) */}
      {retainedPoster && !posterDecoded && !videoReady && (
        <img
          className="stage-media stage-media--retained"
          src={retainedPoster.url}
          alt=""
          aria-hidden="true"
          style={{ objectPosition: retainedPoster.objectPosition }}
        />
      )}

      {/* Official high-priority Poster layer (sits below video so late poster can never cover video) */}
      {hasPoster && variant.posterUrl && (
        <img
          ref={posterImgRef}
          className={`stage-media stage-media--poster ${posterDecoded ? 'is-ready' : ''}`}
          src={variant.posterUrl}
          alt="至冬·炉边工坊"
          loading="eager"
          decoding="async"
          fetchPriority="high"
          style={{ objectPosition: variant.objectPosition }}
          onLoad={(e) => {
            const img = e.currentTarget;
            const gen = switchGenRef.current;
            const targetUrl = variant.posterUrl;
            if (!targetUrl || activePosterUrlRef.current !== targetUrl) return;
            if (img.naturalWidth <= 0) return;
            const finish = () => {
              if (gen !== switchGenRef.current || activePosterUrlRef.current !== targetUrl) return;
              lastValidPosterRef.current = { url: targetUrl, objectPosition: variant.objectPosition };
              setPosterDecoded(true);
              setRetainedPoster(null);
            };
            if (typeof img.decode === 'function') {
              img.decode().then(finish, finish);
            } else {
              finish();
            }
          }}
          onError={() => {
            if (activePosterUrlRef.current === variant.posterUrl) {
              setPosterFailed(true);
              setPosterDecoded(false);
            }
          }}
        />
      )}

      {hasVideo && variant.videoUrl && (
        <video
          ref={videoRef}
          className={`stage-media stage-media--video ${videoReady ? 'is-ready' : ''}`}
          src={variant.videoUrl}
          style={{ objectPosition: variant.objectPosition }}
          muted={!canUnmuteVideo}
          loop
          playsInline
          autoPlay
          preload="auto"
          onLoadedMetadata={(e) => {
            const vid = e.currentTarget;
            const gen = switchGenRef.current;
            if (vid !== videoRef.current || activeVideoUrlRef.current !== variant.videoUrl) return;
            applyVideoAudioState(vid);
            const pending = pendingPhaseRef.current;
            if (pending) {
              const dur =
                Number.isFinite(vid.duration) && vid.duration > 0
                  ? vid.duration
                  : variant.expectedVideoDurationSec;
              const elapsedSec = pending.wasPlaying
                ? Math.max(0, ((typeof performance !== 'undefined' ? performance.now() : 0) - pending.capturedAtPerf) / 1000)
                : 0;
              const targetPhase = dur > 0 ? (pending.phaseSec + elapsedSec) % dur : 0;
              try {
                vid.currentTime = targetPhase;
              } catch {
                pendingPhaseRef.current = null;
                if (vid.readyState >= 2) {
                  scheduleVideoFrameCommit(vid, gen, variant.videoUrl);
                }
              }
            }
          }}
          onSeeked={(e) => {
            const vid = e.currentTarget;
            const gen = switchGenRef.current;
            if (vid !== videoRef.current || activeVideoUrlRef.current !== variant.videoUrl) return;
            pendingPhaseRef.current = null;
            applyVideoAudioState(vid);
            if (vid.readyState >= 2) {
              scheduleVideoFrameCommit(vid, gen, variant.videoUrl);
            }
          }}
          onLoadedData={(e) => {
            const vid = e.currentTarget;
            const gen = switchGenRef.current;
            if (vid !== videoRef.current || activeVideoUrlRef.current !== variant.videoUrl) return;
            applyVideoAudioState(vid);
            if (!pendingPhaseRef.current && vid.readyState >= 2) {
              scheduleVideoFrameCommit(vid, gen, variant.videoUrl);
            }
          }}
          onError={(e) => {
            const vid = e.currentTarget;
            if (vid !== videoRef.current || activeVideoUrlRef.current !== variant.videoUrl) return;
            cancelPendingFrameCommit();
            pendingPhaseRef.current = null;
            setVideoFailed(true);
            setVideoReady(false);
          }}
        />
      )}

      {/* Subtle shadowbox inner frame for miniature diorama feel */}
      <div className="stage-diorama-frame" aria-hidden="true" />

      {videoResumeBlocked && !isPureView && (
        <button
          type="button"
          className="stage-resume-btn"
          onClick={() => {
            const vid = videoRef.current;
            if (!vid) return;
            applyVideoAudioState(vid);
            vid.play().then(
              () => setVideoResumeBlocked(false),
              () => setVideoResumeBlocked(true)
            );
          }}
        >
          恢复背景画面
        </button>
      )}

      {isPureView && (
        <div className="pure-view-hint" aria-live="polite">
          纯景模式 · 轻触画面或按 Esc 唤回界面
        </div>
      )}
    </div>
  );
}

export const Stage = memo(StageInner);
