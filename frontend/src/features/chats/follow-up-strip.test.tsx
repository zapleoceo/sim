import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { FollowUp } from '@/lib/types';
import { fakeApi } from '@/test/fake-api';
import { renderWithApp } from '@/test/render';
import { FollowUpStrip } from './follow-up-strip';

const PLANNED: FollowUp = {
  write: true, due_at: '2026-12-06T08:30:00Z', topic: 'спросить, как прошло собеседование', why: 'обещал рассказать',
  decided_at: '2026-12-05T09:00:00Z', by: 'persona', contact_id: 3,
};

afterEach(() => {
  vi.useRealTimers();
});

describe('FollowUpStrip', () => {
  it('shows what she will write, when and why, and cancels it', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-12-05T10:00:00Z'));
    const log = fakeApi({ 'POST /api/chats/7/contacts/3/cancel': { id: 3, status: 'cancelled' } });
    await renderWithApp(<FollowUpStrip chatId={7} follow={PLANNED} />);

    const strip = screen.getByRole('status', { name: 'Следующее касание' });
    expect(strip).toHaveAttribute('data-tone', 'plan');
    expect(within(strip).getByText('Напишет: спросить, как прошло собеседование')).toBeInTheDocument();
    expect(within(strip).getByText(/через 22 ч 30 мин/)).toBeInTheDocument();
    expect(within(strip).getByText('Почему: обещал рассказать')).toBeInTheDocument();

    await userEvent.click(within(strip).getByRole('button', { name: 'Отменить' }));
    await waitFor(() => expect(log.filter((r) => r.method === 'POST')).toHaveLength(1));
    expect(log.find((r) => r.method === 'POST')).toMatchObject({ path: '/api/chats/7/contacts/3/cancel' });
  });

  it('says why she does not write first, with nothing to cancel', async () => {
    await renderWithApp(
      <FollowUpStrip chatId={7} follow={{ ...PLANNED, write: false, due_at: null, topic: '', why: 'попросил не писать', contact_id: null }} />,
    );
    const strip = screen.getByRole('status', { name: 'Следующее касание' });
    expect(strip).toHaveAttribute('data-tone', 'quiet');
    expect(within(strip).getByText('Первой не пишет')).toBeInTheDocument();
    expect(within(strip).getByText('Почему: попросил не писать')).toBeInTheDocument();
    expect(within(strip).queryByRole('button')).not.toBeInTheDocument();
  });

  it('says when no plan exists yet', async () => {
    await renderWithApp(<FollowUpStrip chatId={7} follow={null} />);
    expect(screen.getByText('План касаний ещё не составлен')).toBeInTheDocument();
  });
});
