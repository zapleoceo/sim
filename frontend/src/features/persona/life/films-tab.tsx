import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Star, Trash2 } from 'lucide-react';
import { useState } from 'react';
import { toast } from 'sonner';
import { ErrorState } from '@/components/empty-state';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { NativeSelect } from '@/components/ui/native-select';
import { Skeleton } from '@/components/ui/skeleton';
import { Textarea } from '@/components/ui/textarea';
import { qk } from '@/lib/query';
import type { Film } from '@/lib/types';
import { usePersonaId } from '../persona-scope';
import { FILM_SOURCES, filmLabel, filmLines, isGuess } from './films-logic';
import { lifeApi } from './life-api';

function FilmRow({ film }: { film: Film }) {
  const personaId = usePersonaId();
  const queryClient = useQueryClient();
  const refresh = () => queryClient.invalidateQueries({ queryKey: ['personas', personaId, 'life', 'films'] });
  const star = useMutation({ mutationFn: () => lifeApi.updateFilm(personaId, film.id, { favorite: !film.favorite }), onSuccess: refresh });
  const confirm = useMutation({ mutationFn: () => lifeApi.updateFilm(personaId, film.id, { source: 'owner' }), onSuccess: refresh });
  const remove = useMutation({ mutationFn: () => lifeApi.deleteFilm(personaId, film.id), onSuccess: refresh });
  const label = filmLabel(film);
  return (
    <li className="flex items-center gap-2 py-1.5">
      <span className="min-w-0 flex-1 text-sm break-words">{label}</span>
      {film.source === 'vera' && <Badge variant="muted">из Веры</Badge>}
      {isGuess(film) && (
        <>
          <Badge variant="muted" title="Из списка, которым он делился, а не из его слов: персонаж этот фильм не «видел»">догадка</Badge>
          <Button variant="ghost" size="sm" disabled={confirm.isPending} onClick={() => confirm.mutate()} aria-label={`Смотрел: ${label}`}>
            Смотрел
          </Button>
        </>
      )}
      <Button
        variant="ghost"
        size="icon-sm"
        disabled={star.isPending}
        onClick={() => star.mutate()}
        aria-label={film.favorite ? `Убрать из любимых: ${label}` : `В любимые: ${label}`}
        aria-pressed={film.favorite}
      >
        <Star className={film.favorite ? 'fill-current' : undefined} />
      </Button>
      <Button variant="ghost-destructive" size="icon-sm" disabled={remove.isPending} onClick={() => remove.mutate()} aria-label={`Удалить: ${label}`}>
        <Trash2 />
      </Button>
    </li>
  );
}

function AddFilms() {
  const personaId = usePersonaId();
  const queryClient = useQueryClient();
  const [text, setText] = useState('');
  const [source, setSource] = useState<Film['source']>('nas');
  const add = useMutation({
    mutationFn: () => lifeApi.addFilms(personaId, text, source),
    onSuccess: async ({ added, count }) => {
      toast.success(`Добавлено ${added}, всего ${count}`);
      setText('');
      await queryClient.invalidateQueries({ queryKey: ['personas', personaId, 'life', 'films'] });
    },
  });
  const lines = filmLines(text);
  return (
    <form
      className="flex flex-col gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        if (lines) add.mutate();
      }}
    >
      <Label htmlFor="films-text">Добавить список: по фильму в строке, «Название (год) — жанр»</Label>
      <Textarea id="films-text" className="min-h-28" value={text} onChange={(e) => setText(e.target.value)} />
      <div className="flex flex-wrap items-center gap-2">
        <NativeSelect aria-label="Откуда список" value={source} onChange={(e) => setSource(e.target.value as Film['source'])}>
          {FILM_SOURCES.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </NativeSelect>
        <Button type="submit" disabled={!lines || add.isPending}>
          Добавить{lines ? ` (${lines})` : ''}
        </Button>
      </div>
    </form>
  );
}

/** «Кино»: the films she has seen — «the last one» and favourites go to her context, the rest
 * is found by a recall (docs/persona-life.md «Фильмотека»). */
export function FilmsTab() {
  const personaId = usePersonaId();
  const [q, setQ] = useState('');
  const films = useQuery({ queryKey: qk.films(personaId, q.trim()), queryFn: () => lifeApi.films(personaId, q) });
  if (films.isError) return <ErrorState onRetry={() => void films.refetch()} />;
  const data = films.data;
  return (
    <div className="flex flex-col gap-4">
      {data ? (
        <div className="flex flex-col gap-1 text-sm">
          <span>Всего фильмов: {data.count}</span>
          {data.last && <span>Последний смотрел (меняется раз в 3 дня): {filmLabel(data.last)}</span>}
          <span>Любимые: {data.favorites.length ? data.favorites.map(filmLabel).join(', ') : 'не отмечены — звёздочка в списке'}</span>
        </div>
      ) : (
        <Skeleton className="h-16 w-full" />
      )}
      <AddFilms />
      <Input aria-label="Поиск фильма" placeholder="Поиск: название, жанр, год" value={q} onChange={(e) => setQ(e.target.value)} />
      {data && (data.items.length ? (
        <ul className="flex flex-col divide-y">
          {data.items.map((film) => <FilmRow key={film.id} film={film} />)}
        </ul>
      ) : (
        <p className="text-sm text-muted-foreground">{q.trim() ? 'Ничего не нашлось.' : 'Фильмотека пуста: добавьте список.'}</p>
      ))}
    </div>
  );
}
