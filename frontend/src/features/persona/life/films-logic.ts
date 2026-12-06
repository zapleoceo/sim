import type { Film } from '@/lib/types';

/** «Брат 2» (2000, криминал) — as the persona's context shows it. */
export function filmLabel(film: Pick<Film, 'title' | 'year' | 'genres'>): string {
  const extra = [film.year ? String(film.year) : '', film.genres].filter(Boolean).join(', ');
  return `«${film.title}»${extra ? ` (${extra})` : ''}`;
}

export const FILM_SOURCES: { value: Film['source']; label: string }[] = [
  { value: 'nas', label: 'С NAS (все он смотрел)' },
  { value: 'owner', label: 'Добавлено вручную' },
  { value: 'vera', label: 'Из Веры' },
];

/** A film guessed from a list he shared: the persona does not «see» it until the owner confirms. */
export function isGuess(film: Pick<Film, 'source'>): boolean {
  return film.source === 'vera_inferred';
}

/** How many lines of the pasted list are films (non-empty lines). */
export function filmLines(text: string): number {
  return text.split('\n').filter((line) => line.trim()).length;
}
