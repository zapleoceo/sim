import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, it } from 'vitest';
import { fakeApi } from '@/test/fake-api';
import { DimaPreviewPage } from './dima-preview-page';

it('requires approval and shows both answers without sending a channel message', async () => {
  const log = fakeApi({
    'GET /api/preview/dima': { available: true },
    'POST /api/preview/dima': { baseline: 'Не знаю.', with_fact: 'Бирюзовый.' },
  });
  render(<DimaPreviewPage />);
  const button = await screen.findByRole('button', { name: 'Сравнить ответы' });
  expect(button).toBeDisabled();
  await userEvent.type(screen.getByLabelText(/Вопрос/), 'Какого цвета куб?');
  await userEvent.type(screen.getByLabelText(/Один факт/), 'Куб бирюзовый.');
  expect(button).toBeDisabled();
  await userEvent.click(screen.getByRole('checkbox'));
  await userEvent.click(button);
  const results = await screen.findByRole('region', { name: 'Результаты сравнения' });
  expect(within(results).getByText('Не знаю.')).toBeInTheDocument();
  expect(within(results).getByText('Бирюзовый.')).toBeInTheDocument();
  expect(log.map((req) => [req.method, req.path])).toEqual([
    ['GET', '/api/preview/dima'], ['POST', '/api/preview/dima'],
  ]);
  expect(log[1]?.body).toEqual({
    question: 'Какого цвета куб?', fact: 'Куб бирюзовый.', approved: true,
  });
});

it('shows no form for a denied session', async () => {
  fakeApi({});
  render(<DimaPreviewPage />);
  expect(await screen.findByText('Предпросмотр недоступен для этой сессии.')).toBeInTheDocument();
  expect(screen.queryByRole('textbox')).toBeNull();
});

it('keeps a dated Vera fragment local until separate approval', async () => {
  const log = fakeApi({
    'GET /api/preview/dima': { available: true },
    'POST /api/preview/dima/sources': [{ event: 42, day: '2026-01-01', text: 'Куб бирюзовый.' }],
  });
  render(<DimaPreviewPage />);
  await userEvent.type(await screen.findByLabelText(/Вопрос/), 'Цвет?');
  await userEvent.click(screen.getByRole('button', { name: 'Найти в Вере' }));
  expect(await screen.findByText(/2026-01-01 · №42/)).toBeInTheDocument();
  await userEvent.click(screen.getByText('Использовать фрагмент'));
  expect(screen.getByLabelText(/Один факт/)).toHaveValue('Куб бирюзовый.');
  expect(screen.getByText('Сравнить ответы')).toBeDisabled();
  expect(log).toHaveLength(2);
});
