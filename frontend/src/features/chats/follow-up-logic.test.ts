import { describe, expect, it } from 'vitest';
import type { FollowUp } from '@/lib/types';
import { NO_PLAN, canCancel, followUpCell, followUpText } from './follow-up-logic';

const NOW = new Date('2026-12-05T10:00:00Z');

function follow(patch: Partial<FollowUp> = {}): FollowUp {
  return {
    write: true, due_at: '2026-12-06T08:30:00Z', topic: 'спросить, как прошло собеседование',
    why: 'обещал рассказать', decided_at: '2026-12-05T09:00:00Z', by: 'persona', contact_id: 7,
    ...patch,
  };
}

describe('followUpText', () => {
  it('says what she will write and when', () => {
    const text = followUpText(follow(), NOW);
    expect(text.tone).toBe('plan');
    expect(text.title).toBe('Напишет: спросить, как прошло собеседование');
    expect(text.when).toContain('через 22 ч 30 мин');
    expect(text.detail).toBe('обещал рассказать');
  });

  it('marks a touch whose time has come', () => {
    expect(followUpText(follow({ due_at: '2026-12-05T09:59:00Z' }), NOW).tone).toBe('due');
  });

  it('says why she does not write first', () => {
    expect(followUpText(follow({ write: false, due_at: null, topic: '', why: 'попросил не писать' }), NOW)).toEqual({
      tone: 'quiet', title: 'Первой не пишет', when: '', detail: 'попросил не писать',
    });
  });

  it('names the first review and an undecided chat', () => {
    expect(followUpText(follow({ by: 'system' }), NOW).title).toBe('Просмотрит переписку и решит, писать ли');
    expect(followUpText(null, NOW)).toBe(NO_PLAN);
    expect(followUpText(undefined, NOW)).toBe(NO_PLAN);
  });
});

describe('followUpCell', () => {
  it('shows the date with the topic in the hint', () => {
    const cell = followUpCell(follow(), NOW);
    expect(cell.muted).toBe(false);
    expect(cell.text).not.toContain('через');
    expect(cell.hint).toBe('Напишет: спросить, как прошло собеседование — обещал рассказать');
  });

  it('is quiet for «не пишет» and for no plan', () => {
    expect(followUpCell(follow({ write: false, why: 'не нужно' }), NOW)).toEqual({ text: 'не пишет', hint: 'не нужно', muted: true });
    expect(followUpCell(null, NOW).text).toBe('—');
  });
});

describe('canCancel', () => {
  it('only a planned message of hers that has not started', () => {
    expect(canCancel(follow(), NOW)).toBe(true);
    expect(canCancel(follow({ due_at: '2026-12-05T09:00:00Z' }), NOW)).toBe(false);
    expect(canCancel(follow({ contact_id: null }), NOW)).toBe(false);
    expect(canCancel(follow({ write: false }), NOW)).toBe(false);
    expect(canCancel(null, NOW)).toBe(false);
  });
});
