import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, fireEvent, act, waitFor, cleanup } from '@testing-library/react';
import { LiveRadioApp } from '../src/LiveRadioApp';
import { Stage } from '../src/components/Stage';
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

describe('Iter 08E frontend operation-sequence regressions', () => {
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

  it('08E #5a: paused 09:00 replay across 1Hz ticks NEVER gets overwritten by 12:00 live cues', async () => {
    vi.useFakeTimers();
    const dayStartMs = new Date('2026-12-29T00:00:00+08:00').getTime();
    const noonMs = dayStartMs + 12 * 3600 * 1000;
    const nineAmOffsetMs = 9 * 3600 * 1000;
    vi.setSystemTime(noonMs);

    vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined);
    vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});

    const cueRequests: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation(async (url: string) => {
        if (url.startsWith('/api/v1/cues')) {
          cueRequests.push(url);
          const u = new URL(url, 'http://localhost');
          const fromMs = Number(u.searchParams.get('fromMs') ?? 0);
          const toMs = Number(u.searchParams.get('toMs') ?? 60_000);
          return {
            ok: true,
            json: async () => ({
              serviceDate: '2026-12-29',
              revision: 'r001',
              fromMs,
              toMs,
              cues: [
                {
                  id: `c-${fromMs}`,
                  eventId: 'ev-9am',
                  startMs: nineAmOffsetMs,
                  spokenEndMs: nineAmOffsetMs + 3000,
                  hideMs: nineAmOffsetMs + 3500,
                  text: '上午九点的台词',
                },
              ],
            }),
          };
        }
        return {
          ok: true,
          json: async () => ({
            serverNowMs: noonMs,
            serviceDate: '2026-12-29',
            zone: 'Asia/Shanghai',
            dayStartMs,
            dayEndMs: dayStartMs + 86_400_000,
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
          }),
        };
      })
    );

    const { container } = render(<LiveRadioApp />);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    // Seek scrubber to 09:00 (enters replay mode while paused)
    const scrubber = container.querySelector('.receiver-scrubber') as HTMLInputElement;
    fireEvent.change(scrubber, { target: { value: String(nineAmOffsetMs) } });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    cueRequests.length = 0;

    // Advance 3 seconds of 1Hz ticks while paused in 09:00 replay
    await act(async () => {
      vi.advanceTimersByTime(3100);
      await Promise.resolve();
    });

    // Live 12:00 heartbeat MUST NOT fetch 12:00 cues and clobber 09:00!
    expect(cueRequests.every((u) => !u.includes(String(12 * 3600 * 1000 - 15000)))).toBe(true);
  });

  it('08E #5b: user mute persists across pause/resume, and rejected audio.play() does NOT trigger keepFireWhenPaused', async () => {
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

    vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined);
    vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});

    const nowMs = Date.now();
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          serverNowMs: nowMs,
          serviceDate: '2026-12-29',
          zone: 'Asia/Shanghai',
          dayStartMs: nowMs - 60_000,
          dayEndMs: nowMs + 86_340_000,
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

    const { container, getByRole } = render(<LiveRadioApp />);
    await waitFor(() => expect(container.querySelector('audio')?.getAttribute('src')).toBeTruthy());

    const audio = container.querySelector('audio') as HTMLAudioElement;
    const audioPlaySpy = vi
      .fn()
      .mockRejectedValueOnce(new Error('NotAllowedError'))
      .mockResolvedValue(undefined);
    audio.play = audioPlaySpy;

    // 1st click: audio.play() rejects -> playback NEVER started -> keepFireWhenPaused MUST NOT unmute video!
    fireEvent.click(getByRole('button', { name: /打开收音机/ }));
    await waitFor(() => expect(audioPlaySpy).toHaveBeenCalledTimes(1));
    const video = container.querySelector('video') as HTMLVideoElement;
    expect(video.muted).toBe(true);

    // Explicitly click master mute -> then click play -> user mute MUST NOT be cleared automatically!
    const muteBtn = container.querySelector('.volume-mute-btn') as HTMLButtonElement;
    fireEvent.click(muteBtn);
    expect(muteBtn.textContent).toBe('已静音');

    fireEvent.click(getByRole('button', { name: /打开收音机/ }));
    await waitFor(() => expect(audioPlaySpy).toHaveBeenCalledTimes(2));
    expect(muteBtn.textContent).toBe('已静音');
    expect(audio.muted).toBe(true);
  });

  it('08E #5e: rapid landscape -> portrait -> landscape rotation at 17.4s preserves phase within 2 frames', () => {
    vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined);
    vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});

    const { container, rerender } = render(
      <Stage isPortrait={false} isPureView={false} onExitPureView={() => {}} />
    );
    const video = container.querySelector('video') as HTMLVideoElement;
    Object.defineProperty(video, 'duration', { configurable: true, value: 30 });
    Object.defineProperty(video, 'paused', { configurable: true, value: false });
    video.currentTime = 17.4;

    // Landscape -> Portrait -> Landscape rapidly
    expect(container.querySelector('.stage-svg')).toBeNull();
    rerender(<Stage isPortrait={true} isPureView={false} onExitPureView={() => {}} />);
    expect(container.querySelector('.stage-svg')).toBeNull();
    rerender(<Stage isPortrait={false} isPureView={false} onExitPureView={() => {}} />);
    expect(container.querySelector('.stage-svg')).toBeNull();

    // Browser resets currentTime to 0 on source load, then fires loadedmetadata -> Stage restores ~17.4s!
    video.currentTime = 0;
    fireEvent(video, new Event('loadedmetadata'));
    const diff = Math.abs(video.currentTime - 17.4);
    const circularDiff = Math.min(diff, 30 - diff);
    expect(circularDiff).toBeLessThanOrEqual(2 / 24 + 0.05); // <= 2 frames at 24fps + test overhead
  });
});
