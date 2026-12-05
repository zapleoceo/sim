import { parseIso } from '@/lib/format';
import type { FollowUp } from '@/lib/types';
import { relativeUntil } from './persona-status-logic';

/**
 * «Следующее касание» (docs/follow-up.md): her decision after every turn — when and about what she
 * writes first, or that she does not and why. plan — a message is planned; due — its time has come
 * (the turn is running); quiet — she does not write first; none — not decided yet.
 */
export type FollowUpTone = 'plan' | 'due' | 'quiet' | 'none';

export interface FollowUpText {
  tone: FollowUpTone;
  /** One short line: «Напишет: спросить, как прошло собеседование». */
  title: string;
  /** «пт, 06.12, 10:30 · через 17 ч»; '' when she does not write. */
  when: string;
  /** Why — her own words for the team. */
  detail: string;
}

export const NO_PLAN: FollowUpText = {
  tone: 'none',
  title: 'План касаний ещё не составлен',
  when: '',
  detail: 'Марина решит после своего следующего ответа или первого просмотра чата',
};

const whenFmt = new Intl.DateTimeFormat('ru-RU', {
  weekday: 'short', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit',
});

/** «пт, 06.12, 10:30 · через 17 ч» (the viewer's clock). */
export function touchWhen(dueAt: string | null, now: Date): string {
  if (!dueAt) return '';
  const relative = relativeUntil(dueAt, now);
  return relative ? `${whenFmt.format(parseIso(dueAt))} · ${relative}` : whenFmt.format(parseIso(dueAt));
}

export function followUpText(follow: FollowUp | null | undefined, now: Date): FollowUpText {
  if (!follow) return NO_PLAN;
  if (!follow.write) return { tone: 'quiet', title: 'Первой не пишет', when: '', detail: follow.why };
  const title = follow.by === 'system' ? 'Просмотрит переписку и решит, писать ли' : `Напишет: ${follow.topic}`;
  const due = follow.due_at ? parseIso(follow.due_at).getTime() <= now.getTime() : false;
  return { tone: due ? 'due' : 'plan', title, when: touchWhen(follow.due_at, now), detail: follow.why };
}

/** The leads-table cell: the date and the topic, or «не пишет», or a dash. */
export function followUpCell(follow: FollowUp | null | undefined, now: Date): { text: string; hint: string; muted: boolean } {
  if (!follow) return { text: '—', hint: NO_PLAN.title, muted: true };
  const { title, when, detail } = followUpText(follow, now);
  if (!follow.write) return { text: 'не пишет', hint: detail, muted: true };
  return { text: when.split(' · ')[0] ?? when, hint: [title, detail].filter(Boolean).join(' — '), muted: false };
}

/** Her planned message can be cancelled while it has not started. */
export function canCancel(follow: FollowUp | null | undefined, now: Date): boolean {
  return Boolean(follow?.write && follow.contact_id && follow.due_at && parseIso(follow.due_at).getTime() > now.getTime());
}
