import { useEffect, useRef, useState } from 'react';
import { Avatar } from '@/components/avatar';
import { Button } from '@/components/ui/button';
import { openWebCall } from './media';

const ERRORS: Record<string, string> = {
  invite_unavailable: 'Ссылка истекла, уже использована или идёт другой звонок. Попросите новую ссылку.',
  chat_unavailable: 'Звонки для этого чата отключены.',
  call_failed: 'Не удалось подключить голос. Попросите оператора проверить звонки.',
  broker_error: 'Связь с голосовой моделью прервалась.',
  broker_disconnected: 'Связь с голосовой моделью прервалась.',
  disconnected: 'Соединение со звонком прервалось.',
  upload_delay: 'Соединение слишком медленное для звонка.',
  playback_delay: 'Звук отстаёт. Попробуйте подключиться из другой сети.',
};

export function WebCallPage() {
  const [token] = useState(() => window.location.hash.slice(1));
  const [stage, setStage] = useState<'idle' | 'connecting' | 'active' | 'ended'>('idle');
  const [error, setError] = useState('');
  const [persona, setPersona] = useState({ name: 'СИМ', portrait: '' });
  const [camera, setCamera] = useState(false);
  const [cameraPending, setCameraPending] = useState(false);
  const [muted, setMuted] = useState(false);
  const preview = useRef<HTMLVideoElement>(null);
  const abort = useRef<AbortController | null>(null);
  const call = useRef<Awaited<ReturnType<typeof openWebCall>> | null>(null);

  useEffect(() => {
    const stop = () => abort.current?.abort();
    window.addEventListener('pagehide', stop);
    return () => {
      window.removeEventListener('pagehide', stop);
      stop();
    };
  }, []);

  async function start() {
    if (!preview.current || abort.current) return;
    const controller = new AbortController();
    abort.current = controller;
    setStage('connecting');
    setError('');
    try {
      call.current = await openWebCall(token, preview.current, controller.signal, (event) => {
        if (event.type === 'ready') {
          setPersona({ name: event.name, portrait: event.portrait });
          setStage('active');
          window.history.replaceState(window.history.state, '', window.location.pathname);
        } else if (event.type === 'ended' || event.type === 'error') {
          abort.current?.abort();
          setStage('ended');
          setCamera(false);
          if (event.type === 'error') setError(ERRORS[event.code] ?? 'Звонок завершился из-за ошибки.');
        }
      });
    } catch {
      if (controller.signal.aborted) return;
      abort.current = null;
      setStage('idle');
      setError('Разрешите доступ к микрофону и проверьте, что браузер поддерживает звонки.');
    }
  }

  async function toggleCamera() {
    setCameraPending(true);
    setError('');
    try {
      await call.current?.setCamera(!camera);
      if (!abort.current?.signal.aborted) setCamera(!camera);
    } catch {
      setError('Браузер не дал доступ к камере.');
    } finally {
      setCameraPending(false);
    }
  }

  return (
    <main className="mx-auto flex min-h-dvh max-w-md flex-col items-center justify-center gap-6 px-6 py-10 text-center">
      <Avatar name={persona.name} url={persona.portrait} size={96} />
      <h1 className="text-xl font-semibold">Звонок · {persona.name}</h1>
      <video ref={preview} autoPlay muted playsInline hidden={!camera} className="w-full rounded-lg bg-black" />
      {stage === 'idle' && token && (
        <>
          <p>Вам отвечает ИИ. Микрофон и, если вы её включите, камера передаются OpenAI через AI Broker.</p>
          <Button onClick={() => void start()}>Согласен и подключаюсь</Button>
        </>
      )}
      {stage === 'idle' && !token && <p>Откройте приглашение из чата.</p>}
      {stage === 'connecting' && <p role="status">Подключаем голос…</p>}
      {stage === 'active' && (
        <div className="flex flex-wrap justify-center gap-2">
          <Button variant="outline" disabled={cameraPending} onClick={() => void toggleCamera()}>
            {camera ? 'Выключить камеру' : 'Включить камеру'}
          </Button>
          <Button variant="outline" onClick={() => { call.current?.mute(!muted); setMuted(!muted); }}>
            {muted ? 'Включить микрофон' : 'Выключить микрофон'}
          </Button>
        </div>
      )}
      {(stage === 'active' || stage === 'connecting') && (
        <Button variant="destructive" onClick={() => {
          abort.current?.abort();
          setCamera(false);
          setStage('ended');
        }}>Завершить звонок</Button>
      )}
      {stage === 'ended' && !error && <p role="status">Звонок завершён.</p>}
      {error && <p role="alert">{error}</p>}
    </main>
  );
}
