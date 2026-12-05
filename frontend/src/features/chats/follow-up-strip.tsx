import { useMutation, useQueryClient } from '@tanstack/react-query';
import { CalendarClock, CalendarX2, Loader2, X } from 'lucide-react';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import { useNow } from '@/hooks/use-now';
import { qk } from '@/lib/query';
import type { FollowUp } from '@/lib/types';
import { cn } from '@/lib/utils';
import { chatsApi, invalidateChat } from './api';
import { type FollowUpTone, canCancel, followUpText } from './follow-up-logic';

const TONE_CLASS: Record<FollowUpTone, string> = {
  plan: 'bg-primary/5',
  due: 'bg-warning/10',
  quiet: 'bg-muted/60',
  none: 'bg-muted/40 text-muted-foreground',
};

/**
 * «Следующее касание» under the conversation header (docs/follow-up.md): when and about what
 * Марина writes first if the client stays silent, or why she does not — her own decision after
 * every turn. «Отменить» cancels her planned message; «Запланировать» in the header plans one by hand.
 */
export function FollowUpStrip({ chatId, follow }: { chatId: number; follow: FollowUp | null | undefined }) {
  const queryClient = useQueryClient();
  const now = useNow();
  const text = followUpText(follow, now);
  const cancel = useMutation({
    mutationFn: () => chatsApi.cancelContact(chatId, follow?.contact_id as number),
    onSuccess: () => {
      toast.success('Её сообщение отменено');
      invalidateChat(queryClient, chatId);
      void queryClient.invalidateQueries({ queryKey: qk.contacts(chatId) });
    },
  });
  const Icon = follow && !follow.write ? CalendarX2 : CalendarClock;

  return (
    <div
      role="status"
      aria-label="Следующее касание"
      data-tone={text.tone}
      className={cn('flex flex-none items-start gap-2 border-b px-3 py-1.5 text-xs sm:px-4', TONE_CLASS[text.tone])}
    >
      <Icon aria-hidden className="mt-0.5 size-3.5 flex-none text-muted-foreground" />
      <div className="flex min-w-0 flex-1 flex-col gap-0.5">
        <p className="flex flex-wrap items-baseline gap-x-2">
          <span className="font-semibold">{text.title}</span>
          {text.when && <span className="tabular text-foreground/70">{text.when}</span>}
        </p>
        {text.detail && <p className="break-words text-foreground/70">Почему: {text.detail}</p>}
      </div>
      {canCancel(follow, now) && (
        <Button
          variant="ghost"
          size="sm"
          className="h-6 flex-none px-2 text-xs"
          disabled={cancel.isPending}
          onClick={() => cancel.mutate()}
        >
          {cancel.isPending ? <Loader2 className="animate-spin" /> : <X />}
          Отменить
        </Button>
      )}
    </div>
  );
}
