import { useMutation, useQuery } from '@tanstack/react-query';
import { useRef, useState } from 'react';
import { Field, Section } from '@/components/field';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { api, ApiError, errorMessage } from '@/lib/api';

export function CisbiRegistrationForm({ clientId }: { clientId: number }) {
  const [email, setEmail] = useState('');
  const [lang, setLang] = useState<'ru' | 'en'>('ru');
  const [consent, setConsent] = useState(false);
  const busy = useRef(false);
  const path = `/clients/${clientId}/cisbi`;
  const availability = useQuery({
    queryKey: ['cisbi-availability', clientId],
    queryFn: () => api.get<{ enabled: boolean }>(path),
  });
  const registration = useMutation({
    mutationFn: () => api.post<{ email_sent: boolean }>(path, { email: email.trim(), consent, lang }),
    retry: false,
    onSettled: () => { busy.current = false; },
  });

  if (!availability.data?.enabled) return null;
  const outcomeUnknown = registration.error instanceof ApiError
    && (registration.error.status === 502 || registration.error.status === 0);
  const locked = registration.isPending || registration.isSuccess || outcomeUnknown;

  return (
    <Section id="cisbi" title="Регистрация в CISBI">
      <form className="flex flex-col gap-3" onSubmit={(event) => {
        event.preventDefault();
        if (!busy.current && !locked && consent && email.trim()) {
          busy.current = true;
          registration.mutate();
        }
      }}>
        <p className="text-sm text-muted-foreground">
          CISBI получит только email и язык. После регистрации CISBI может отправить письмо.
        </p>
        <Field id="cisbi-email" label="Email, подтверждённый лидом">
          <Input id="cisbi-email" type="email" required maxLength={254} value={email}
            autoComplete="off" disabled={locked} onChange={(event) => setEmail(event.target.value)} />
        </Field>
        <Field id="cisbi-lang" label="Язык письма">
          <select id="cisbi-lang" className="rounded-md border bg-background p-2 text-sm"
            disabled={locked} value={lang}
            onChange={(event) => setLang(event.target.value === 'en' ? 'en' : 'ru')}>
            <option value="ru">Русский</option>
            <option value="en">English</option>
          </select>
        </Field>
        <label className="flex items-start gap-2 text-sm">
          <input className="mt-1" type="checkbox" checked={consent} disabled={locked}
            onChange={(event) => setConsent(event.target.checked)} />
          Лид согласился передать этот email в CISBI и создать аккаунт.
        </label>
        {registration.isError && <p role="alert" className="text-sm text-destructive">
          {outcomeUnknown
            ? 'Результат неизвестен. Проверьте список регистраций CISBI перед повтором.'
            : errorMessage(registration.error)}
        </p>}
        {registration.data && <p role="status" className="text-sm">
          {registration.data.email_sent ? 'Аккаунт создан, письмо отправлено CISBI.'
            : 'Аккаунт создан. Отправку письма CISBI не подтвердил.'}
        </p>}
        <Button type="submit" variant="outline" disabled={locked || !consent || !email.trim()}>
          {registration.isPending ? 'Регистрируем…' : 'Зарегистрировать в CISBI'}
        </Button>
      </form>
    </Section>
  );
}
