import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, fireEvent, act, waitFor, cleanup } from '@testing-library/react';
import { Stage } from '../src/components/Stage';
import { DemoRadioApp } from '../src/DemoRadioApp';
import { LiveRadioApp } from '../src/LiveRadioApp';
import { STAGE_MEDIA_CONFIG } from '../src/config/stageMedia';

function mockMatchMedia(matches = false) {
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    value: vi.fn().mockImplementation((query: string) => ({
      matches,
      media: query,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
}

describe('Iter 07 & 07b frontend regressions', () => {
  const originalDesktopAudioMode = STAGE_MEDIA_CONFIG.desktop.audioMode;

  beforeEach(() => {
    localStorage.clear();
    mockMatchMedia(false);
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1440 });
    Object.defineProperty(window, 'innerHeight', { writable: true, configurable: true, value: 900 });
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    cleanup();
    STAGE_MEDIA_CONFIG.desktop.audioMode = originalDesktopAudioMode;
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it('preserves ProgrammeIndex search keyword and Schedule state across 标准 -> 纯景 -> 标准', () => {
    const { container, getByRole, getByText } = render(<DemoRadioApp />);

    // Open library tab in lower desktop window and type a search keyword
    fireEvent.click(getByRole('tab', { name: /曲库/ }));
    const searchInput = container.querySelector('.library-search') as HTMLInputElement;
    expect(searchInput).not.toBeNull();
    fireEvent.change(searchInput, { target: { value: '巴赫' } });
    expect(searchInput.value).toBe('巴赫');

    // Switch to 纯景 (pure) — panels must stay mounted with inert/aria-hidden, not unmounted
    fireEvent.click(getByRole('button', { name: '纯景' }));

    // Exit 纯景 via Escape back to 标准
    fireEvent.keyDown(window, { key: 'Escape' });

    const searchInputAfter = container.querySelector('.library-search') as HTMLInputElement;
    expect(searchInputAfter.value).toBe('巴赫');

    // Also verify switching 标准 -> 专注 -> 标准 preserves the same search state
    fireEvent.click(getByText('专注'));
    fireEvent.click(getByText('标准'));
    expect((container.querySelector('.library-search') as HTMLInputElement).value).toBe('巴赫');
  });

  it('promotes mobile half drawer to modal dialog AND sets background inert on passive 375x667 -> 375x550 shrink', () => {
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 375 });
    Object.defineProperty(window, 'innerHeight', { writable: true, configurable: true, value: 667 });

    const { container, getByRole } = render(<DemoRadioApp />);

    // Open mobile drawer -> starts in half state (complementary, background NOT inert)
    fireEvent.click(getByRole('button', { name: /节目单/ }));
    const bgLayer = container.querySelector('.radio-bg-layer') as HTMLElement;
    expect(bgLayer.hasAttribute('inert')).toBe(false);

    // Passively shrink viewport height to 550 (< 580 short-screen threshold)
    act(() => {
      Object.defineProperty(window, 'innerHeight', { writable: true, configurable: true, value: 550 });
      window.dispatchEvent(new Event('resize'));
    });

    const dialog = container.querySelector('aside[role="dialog"]');
    expect(dialog).not.toBeNull();
    expect(dialog?.getAttribute('aria-modal')).toBe('true');
    expect(bgLayer.hasAttribute('inert')).toBe(true);
  });

  it('07b #3: saved roomAudio prefs after reload NEVER unmute video before an explicit user gesture', async () => {
    STAGE_MEDIA_CONFIG.desktop.audioMode = 'embedded_scene';
    localStorage.setItem(
      'sandrone_radio_live_prefs_v2',
      JSON.stringify({
        volume: 0.85,
        viewMode: 'standard',
        desktopScheduleOpen: false,
        desktopIndexOpen: false,
        roomAudio: {
          radioOnly: false,
          roomVolume: 0.45,
          foleyEnabled: true,
          fireAmbienceEnabled: false,
          keepFireWhenPaused: true,
        },
      })
    );

    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          serverNowMs: Date.now(),
          serviceDate: '2026-12-29',
          zone: 'Asia/Shanghai',
          dayStartMs: Date.now() - 60_000,
          dayEndMs: Date.now() + 86_340_000,
          revision: 'r001',
          mode: 'live',
          mediaUrl: '/media/2026-12-29/r001/day.m4a',
          durationMs: 86_400_000,
          current: null,
          next: null,
          windowCursor: 0,
          items: [],
          specials: [],
          nextCursor: null,
          toMs: 120_000,
          cues: [],
        }),
      })
    );

    const { container } = render(<LiveRadioApp />);
    await waitFor(() => {
      expect(container.querySelector('video')).not.toBeNull();
    });

    const video = container.querySelector('video') as HTMLVideoElement;
    // Before any click in THIS page session, video MUST remain muted with volume 0 even with keepFireWhenPaused=true!
    expect(video.muted).toBe(true);
    expect(video.volume).toBe(0);
  });

  it('07b #5: rotation preserves 17.4s phase (not 0) and wake play() rejection retries on next user gesture', async () => {
    const playSpy = vi
      .spyOn(HTMLMediaElement.prototype, 'play')
      .mockRejectedValueOnce(new Error('NotAllowedError'))
      .mockResolvedValue(undefined);
    vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});

    const { container, rerender } = render(
      <Stage isPortrait={false} isPureView={false} onExitPureView={() => {}} resumeTrigger={0} />
    );

    const video = container.querySelector('video') as HTMLVideoElement;
    expect(video).not.toBeNull();

    // Simulate playing at 17.4s on desktop (30s loop)
    Object.defineProperty(video, 'duration', { configurable: true, value: 30 });
    Object.defineProperty(video, 'paused', { configurable: true, value: false });
    video.currentTime = 17.4;

    // Rotate to portrait
    rerender(<Stage isPortrait={true} isPureView={false} onExitPureView={() => {}} resumeTrigger={0} />);

    // Browser loads new portrait source metadata -> Stage must seek near 17.4s, NOT 0!
    fireEvent(video, new Event('loadedmetadata'));
    expect(video.currentTime).toBeGreaterThanOrEqual(17.3);
    expect(video.currentTime).toBeLessThan(18.5);
    fireEvent(video, new Event('seeked'));

    // Simulate visibility hide -> wake where play() rejects
    Object.defineProperty(document, 'hidden', { configurable: true, value: true });
    fireEvent(document, new Event('visibilitychange'));
    Object.defineProperty(document, 'hidden', { configurable: true, value: false });
    fireEvent(document, new Event('visibilitychange'));

    await waitFor(() => {
      expect(container.querySelector('.stage-resume-btn')).not.toBeNull();
    });
    expect(playSpy).toHaveBeenCalledTimes(1);

    // Next user gesture (e.g. clicking radio play or room audio) increments resumeTrigger -> retries video.play()!
    rerender(<Stage isPortrait={true} isPureView={false} onExitPureView={() => {}} resumeTrigger={1} />);

    await waitFor(() => {
      expect(playSpy).toHaveBeenCalledTimes(2);
      expect(container.querySelector('.stage-resume-btn')).toBeNull();
    });
  });

  it('07b #4: 15-minute sleep timer uses absolute deadline and silences after 16m background fast-forward', async () => {
    vi.useFakeTimers();
    const baseNow = new Date('2026-12-29T14:00:00Z').getTime();
    vi.setSystemTime(baseNow);

    const pauseSpy = vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});
    vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined);

    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          serverNowMs: baseNow,
          serviceDate: '2026-12-29',
          zone: 'Asia/Shanghai',
          dayStartMs: baseNow - 60_000,
          dayEndMs: baseNow + 86_340_000,
          revision: 'r001',
          mode: 'live',
          mediaUrl: '/media/2026-12-29/r001/day.m4a',
          durationMs: 86_400_000,
          current: null,
          next: null,
          windowCursor: 0,
          items: [],
          specials: [],
          nextCursor: null,
          toMs: 120_000,
          cues: [],
        }),
      })
    );

    const { container, getByTitle } = render(<LiveRadioApp />);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    // Click sleep timer once -> 15 minutes
    fireEvent.click(getByTitle(/睡眠定时/));
    expect(getByTitle(/睡眠定时/).textContent).toContain('15分');

    // Fast-forward wall clock by 16 minutes in background without intermediate ticks, then fire ONE wake event
    vi.setSystemTime(baseNow + 16 * 60_000);
    Object.defineProperty(document, 'hidden', { configurable: true, value: false });
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
      await Promise.resolve();
    });

    expect(pauseSpy).toHaveBeenCalled();
    expect(getByTitle(/睡眠定时/).textContent).toBe('睡眠定时');
    const muteBtn = container.querySelector('.volume-mute-btn') as HTMLButtonElement;
    expect(muteBtn.textContent).toBe('已静音');
    expect(muteBtn.getAttribute('aria-pressed')).toBe('true');
  });
});
