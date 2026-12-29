import { describe, expect, it, afterEach } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { formatAsiaShanghaiClock } from '../src/LiveRadioApp';
import { DemoRadioApp } from '../src/DemoRadioApp';
import { STAGE_MEDIA_CONFIG } from '../src/config/stageMedia';

afterEach(() => {
  cleanup();
  localStorage.clear();
});

describe('Iter 06 frontend regressions: true station clock, media manifest, and demo video audio audition', () => {
  it('formats Asia/Shanghai station clock faithfully at 17:36 (never hardcoded 23:12:45)', () => {
    // 2026-12-29 17:36:15 UTC+8 === 2026-12-29 09:36:15 UTC
    const epochMs = Date.UTC(2026, 11, 29, 9, 36, 15);
    expect(formatAsiaShanghaiClock(epochMs).text).toBe('17:36:15');
  });

  it('stage media manifest keeps unverified firelight-30-v1 MP4s muted by default on / and marks includesFireAudio=true', () => {
    expect(STAGE_MEDIA_CONFIG.desktop.version).toBe('firelight-30-v1');
    expect(STAGE_MEDIA_CONFIG.mobile.version).toBe('firelight-30-v1');
    expect(STAGE_MEDIA_CONFIG.desktop.expectedVideoDurationSec).toBe(30);
    expect(STAGE_MEDIA_CONFIG.mobile.expectedVideoDurationSec).toBe(30);
    expect(STAGE_MEDIA_CONFIG.desktop.audioMode).toBe('muted');
    expect(STAGE_MEDIA_CONFIG.mobile.audioMode).toBe('muted');
    expect(STAGE_MEDIA_CONFIG.desktop.includesFireAudio).toBe(true);
    expect(STAGE_MEDIA_CONFIG.mobile.includesFireAudio).toBe(true);
  });

  it('/demo provides isolated video audio audition controls without auto-unmuting initially', () => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1440 });
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 900 });
    const { container } = render(<DemoRadioApp />);

    const video = container.querySelector('video.stage-media') as HTMLVideoElement;
    expect(video).toBeTruthy();
    expect(video.muted).toBe(true);

    // User clicks "仅原片声" in debug audition strip -> video unmutes cleanly
    fireEvent.click(screen.getByRole('button', { name: '仅原片声' }));
    expect(video.muted).toBe(false);

    // Back to "仅节目" -> video mutes again
    fireEvent.click(screen.getByRole('button', { name: '仅节目' }));
    expect(video.muted).toBe(true);
  });
});
