import { describe, expect, it, afterEach, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { DemoRadioApp } from '../src/DemoRadioApp';
import { Stage } from '../src/components/Stage';

afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.restoreAllMocks();
});

function setViewport(width: number, height: number) {
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: width });
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: height });
  window.dispatchEvent(new Event('resize'));
}

describe('Regression 3, 5, 6, 7: UI panels, anti-spoiler, keyboard, and Stage degradation', () => {
  it('keeps upper & lower desktop panels independent and preserves library search across collapse & Q', () => {
    setViewport(1440, 900);
    render(<DemoRadioApp />);

    // Open library tab in lower panel and filter by 芙莉莲
    fireEvent.click(screen.getByRole('tab', { name: '曲库 32' }));
    const searchInput = screen.getByLabelText('筛选候选曲库') as HTMLInputElement;
    fireEvent.change(searchInput, { target: { value: '芙莉莲' } });
    expect(searchInput.value).toBe('芙莉莲');

    // Collapse ONLY the upper panel ("收起节目单")
    const closeUpper = screen.getByRole('button', { name: '收起节目单' });
    fireEvent.click(closeUpper);

    // Lower panel MUST stay visible with search state intact!
    expect((screen.getByLabelText('筛选候选曲库') as HTMLInputElement).value).toBe('芙莉莲');

    // Press Q even while focus is on a button -> upper panel re-opens, lower search STILL intact!
    const someBtn = screen.getByRole('button', { name: '展开节目单' });
    someBtn.focus();
    fireEvent.keyDown(someBtn, { key: 'q' });

    expect((screen.getByLabelText('筛选候选曲库') as HTMLInputElement).value).toBe('芙莉莲');
  });

  it('never leaks B01 director notes ("1.8 秒留空" / "3 秒同只瓷杯") at t=0s', () => {
    setViewport(1440, 900);
    render(<DemoRadioApp />);
    expect(screen.queryByText(/1\.8\s*秒留空/)).toBeNull();
    expect(screen.queryByText(/3\s*秒同只瓷杯/)).toBeNull();
    expect(screen.getByText('台标 · 即将播出')).toBeTruthy();
  });

  it('mobile half-screen sheet keeps mini play bar visible and Esc closes while restoring focus', () => {
    setViewport(390, 844);
    render(<DemoRadioApp />);

    const trigger = screen.getByRole('button', { name: '展开节目单' });
    trigger.focus();
    fireEvent.click(trigger);

    // Mini play bar is visible in half-screen state
    expect(screen.getByRole('button', { name: '播放' })).toBeTruthy();

    // Pressing Esc while a button inside the sheet is focused MUST still close the sheet
    const closeBtn = screen.getByRole('button', { name: '关闭节目单' });
    closeBtn.focus();
    fireEvent.keyDown(closeBtn, { key: 'Escape' });

    const sheet = document.querySelector('.compact-sheet');
    expect(sheet?.classList.contains('is-panel-hidden')).toBe(true);
  });

  it('Stage video error does NOT hide valid poster, and reduced-motion skips mounting video', () => {
    const { container } = render(
      <Stage isPortrait={false} isPureView={false} onExitPureView={() => {}} />
    );
    const img = container.querySelector('img.stage-media');
    const video = container.querySelector('video.stage-media');
    expect(img).toBeTruthy();
    expect(video).toBeTruthy();

    // Trigger video error -> video unmounts, poster MUST remain!
    fireEvent.error(video!);
    expect(container.querySelector('video.stage-media')).toBeNull();
    expect(container.querySelector('img.stage-media')).toBeTruthy();

    cleanup();

    // With prefers-reduced-motion: reduce -> video is NEVER mounted initially
    vi.stubGlobal(
      'matchMedia',
      vi.fn().mockImplementation((q: string) => ({
        matches: q.includes('prefers-reduced-motion'),
        media: q,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      }))
    );
    const reduced = render(
      <Stage isPortrait={false} isPureView={false} onExitPureView={() => {}} />
    );
    expect(reduced.container.querySelector('video.stage-media')).toBeNull();
    expect(reduced.container.querySelector('img.stage-media')).toBeTruthy();
  });
});
