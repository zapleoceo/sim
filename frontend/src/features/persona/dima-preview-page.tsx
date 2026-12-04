import { useEffect, useState, type FormEvent } from 'react';
import { api, errorMessage } from '@/lib/api';

const PATH = '/preview/dima';
type Answers = { baseline: string; with_fact: string };

export function DimaPreviewPage() {
  const [available, setAvailable] = useState<boolean | null>(null);
  const [question, setQuestion] = useState('');
  const [fact, setFact] = useState('');
  const [approved, setApproved] = useState(false);
  const [busy, setBusy] = useState(false);
  const [answers, setAnswers] = useState<Answers | null>(null);
  const [error, setError] = useState('');

  useEffect(() => {
    const controller = new AbortController();
    void api.get<{ available: boolean }>(PATH, { signal: controller.signal })
      .then((result) => setAvailable(result.available))
      .catch(() => { if (!controller.signal.aborted) setAvailable(false); });
    return () => controller.abort();
  }, []);

  async function compare(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!available || !approved || busy || !question.trim() || !fact.trim()) return;
    setBusy(true);
    setAnswers(null);
    setError('');
    setApproved(false);
    try {
      setAnswers(await api.post<Answers>(PATH, { question, fact, approved: true }));
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="mx-auto w-full max-w-4xl space-y-5 overflow-auto px-5 py-8">
      <header className="space-y-2">
        <h1 className="text-2xl font-semibold">Дима: закрытое сравнение</h1>
        <p>Предпросмотр вымышленного персонажа. Без отправки сообщений и доступа к истории.</p>
      </header>
      {available === null && <p role="status">Проверяю доступ…</p>}
      {available === false && <p role="status">Предпросмотр недоступен для этой сессии.</p>}
      {available && (
        <form className="grid gap-4" onSubmit={(event) => { void compare(event); }}>
          <label className="grid gap-1">
            Вопрос (до 500 символов)
            <textarea className="rounded border bg-transparent p-2" required disabled={busy} maxLength={500}
              value={question} onChange={(event) => { setQuestion(event.target.value); setApproved(false); }} />
          </label>
          <label className="grid gap-1">
            Один факт, который можно передать модели (до 300 символов)
            <textarea className="rounded border bg-transparent p-2" required disabled={busy} maxLength={300}
              value={fact} onChange={(event) => { setFact(event.target.value); setApproved(false); }} />
          </label>
          <label className="flex items-start gap-2">
            <input type="checkbox" disabled={busy} checked={approved}
              onChange={(event) => setApproved(event.target.checked)} />
            Согласен передать вопрос и этот факт модели через брокер. Здесь нет личных данных.
          </label>
          <button className="justify-self-start rounded border px-4 py-2 disabled:opacity-50"
            disabled={!approved || busy || !question.trim() || !fact.trim()} type="submit">
            {busy ? 'Сравниваю…' : 'Сравнить ответы'}
          </button>
        </form>
      )}
      {error && <p role="alert">{error}</p>}
      {answers && (
        <section className="grid gap-3 sm:grid-cols-2" aria-label="Результаты сравнения">
          <article className="space-y-2 rounded border p-4">
            <h2 className="font-semibold">A. Без факта</h2>
            <p className="whitespace-pre-wrap break-words">{answers.baseline}</p>
          </article>
          <article className="space-y-2 rounded border p-4">
            <h2 className="font-semibold">B. С фактом</h2>
            <p className="whitespace-pre-wrap break-words">{answers.with_fact}</p>
          </article>
        </section>
      )}
    </div>
  );
}
