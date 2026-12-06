import { describe, expect, it } from 'vitest';
import { filmLabel, filmLines, isGuess } from './films-logic';

describe('her film shelf', () => {
  it('names a film as her context does', () => {
    expect(filmLabel({ title: 'Брат 2', year: 2000, genres: 'криминал' })).toBe('«Брат 2» (2000, криминал)');
    expect(filmLabel({ title: 'Given', year: null, genres: '' })).toBe('«Given»');
  });

  it('tells a guess from a film she has seen', () => {
    expect(isGuess({ source: 'vera_inferred' })).toBe(true);
    expect(isGuess({ source: 'vera' })).toBe(false);
  });

  it('counts the films of a pasted list', () => {
    expect(filmLines('Брат (1997)\n\n  \nБрат 2 (2000) — криминал\n')).toBe(2);
  });
});
