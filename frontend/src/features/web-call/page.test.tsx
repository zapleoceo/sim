import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { openWebCall } from './media';
import { WebCallPage } from './page';

vi.mock('./media', () => ({ openWebCall: vi.fn() }));

afterEach(() => window.history.replaceState(null, '', '/'));

it('starts only on consent, gives camera control, and ends the media session', async () => {
  window.history.replaceState(null, '', '/video-call#guest-token');
  const setCamera = vi.fn(async () => {});
  vi.mocked(openWebCall).mockResolvedValue({ setCamera, mute: vi.fn() });
  render(<WebCallPage />);
  expect(openWebCall).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'Согласен и подключаюсь' }));
  const [token, , signal, receive] = vi.mocked(openWebCall).mock.calls[0]!;
  expect(token).toBe('guest-token');
  await act(async () => receive({ type: 'ready', name: 'Марина', portrait: '' }));
  expect(window.location.hash).toBe('');
  fireEvent.click(screen.getByRole('button', { name: 'Включить камеру' }));
  await waitFor(() => expect(setCamera).toHaveBeenCalledWith(true));
  fireEvent.click(await screen.findByRole('button', { name: 'Выключить камеру' }));
  await waitFor(() => expect(setCamera).toHaveBeenCalledWith(false));
  fireEvent.click(screen.getByRole('button', { name: 'Завершить звонок' }));
  expect(signal.aborted).toBe(true);
});
