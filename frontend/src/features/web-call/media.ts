import captureUrl from './capture.worklet.js?url&no-inline';

const RATE = 24000;
const MAX_SEND_BACKLOG = 128 * 1024;
const MAX_PLAYBACK_SECONDS = 0.75;
const MAX_JPEG_CHARS = Math.floor(256 * 1024 * 4 / 3);

type Event =
  | { type: 'ready'; name: string; portrait: string }
  | { type: 'ended' }
  | { type: 'error'; code: string }
  | { type: 'clear' };

export function callSocketUrl(location: Pick<Location, 'protocol' | 'host'>) {
  return `${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/api/web-call`;
}

export async function openWebCall(
  token: string, preview: HTMLVideoElement, signal: AbortSignal, onEvent: (event: Event) => void,
) {
  const audio = new AudioContext({ sampleRate: RATE });
  const sources = new Set<AudioBufferSourceNode>();
  const video = new MediaStream();
  let microphone: MediaStream | undefined;
  let capture: AudioWorkletNode | undefined;
  let connection: WebSocket | undefined;
  let cameraTimer: number | undefined;
  let connectTimer: number | undefined;
  let endTimer: number | undefined;
  let nextTime = 0;
  let ready = false;
  let closed = false;
  let cameraVersion = 0;

  function clearPlayback() {
    for (const source of sources) source.stop();
    sources.clear();
    nextTime = 0;
  }

  function stop() {
    if (closed) return;
    closed = true;
    signal.removeEventListener('abort', stop);
    window.clearInterval(cameraTimer);
    window.clearTimeout(connectTimer);
    window.clearTimeout(endTimer);
    clearPlayback();
    capture?.disconnect();
    microphone?.getTracks().forEach((track) => track.stop());
    video.getTracks().forEach((track) => track.stop());
    preview.srcObject = null;
    if (connection?.readyState === WebSocket.OPEN) connection.send('{"type":"end"}');
    connection?.close();
    void audio.close();
  }

  function ensureOpen() {
    if (closed || signal.aborted) throw new DOMException('Call closed', 'AbortError');
  }

  async function setCamera(enabled: boolean) {
    const version = ++cameraVersion;
    if (!enabled) {
      for (const track of video.getTracks()) {
        track.stop();
        video.removeTrack(track);
      }
      if (ready && connection?.readyState === WebSocket.OPEN) connection.send('{"type":"video_stop"}');
      return;
    }
    if (video.getVideoTracks().length) return;
    const stream = await navigator.mediaDevices.getUserMedia({
      video: { width: { ideal: 640 }, height: { ideal: 360 }, facingMode: 'user' },
    });
    for (const track of stream.getVideoTracks()) {
      if (closed || signal.aborted || version !== cameraVersion) track.stop();
      else video.addTrack(track);
    }
  }

  function report(event: Event) {
    if (closed) return;
    onEvent(event);
    if (event.type === 'error' || event.type === 'ended') stop();
  }

  function play(data: ArrayBuffer) {
    if (data.byteLength % 2 !== 0 || data.byteLength > RATE * 2) {
      report({ type: 'error', code: 'invalid_audio' });
      return;
    }
    if (!data.byteLength) return;
    if (nextTime > audio.currentTime + MAX_PLAYBACK_SECONDS) {
      report({ type: 'error', code: 'playback_delay' });
      return;
    }
    const pcm = new DataView(data);
    const buffer = audio.createBuffer(1, data.byteLength / 2, RATE);
    const channel = buffer.getChannelData(0);
    for (let index = 0; index < buffer.length; index++) channel[index] = pcm.getInt16(index * 2, true) / 32768;
    const source = audio.createBufferSource();
    source.buffer = buffer;
    source.connect(audio.destination);
    source.onended = () => { sources.delete(source); };
    sources.add(source);
    nextTime = Math.max(audio.currentTime + 0.02, nextTime);
    source.start(nextTime);
    nextTime += buffer.duration;
  }

  signal.addEventListener('abort', stop, { once: true });
  try {
    ensureOpen();
    await audio.resume();
    await audio.audioWorklet.addModule(captureUrl);
    ensureOpen();
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
    });
    if (closed || signal.aborted) stream.getTracks().forEach((track) => track.stop());
    ensureOpen();
    microphone = stream;
    preview.srcObject = video;
    const node = new AudioWorkletNode(audio, 'sim-pcm-capture');
    capture = node;
    audio.createMediaStreamSource(stream).connect(node);
    const sink = audio.createGain();
    sink.gain.value = 0;
    node.connect(sink).connect(audio.destination);
    const socket = new WebSocket(callSocketUrl(window.location));
    connection = socket;
    socket.binaryType = 'arraybuffer';
    connectTimer = window.setTimeout(() => report({ type: 'error', code: 'call_failed' }), 30000);
    socket.onopen = () => socket.send(JSON.stringify({ type: 'start', token }));
    socket.onclose = () => {
      if (endTimer === undefined) report({ type: 'error', code: 'disconnected' });
    };
    socket.onmessage = ({ data }: MessageEvent<string | ArrayBuffer>) => {
      if (closed) return;
      if (typeof data !== 'string') { play(data); return; }
      const event = JSON.parse(data) as Event;
      if (event.type === 'ready') {
        ready = true;
        window.clearTimeout(connectTimer);
      }
      if (event.type === 'ended') {
        ready = false;
        endTimer = window.setTimeout(() => report(event),
          Math.max(0, (nextTime - audio.currentTime) * 1000));
        return;
      }
      if (event.type === 'clear') clearPlayback();
      report(event);
    };
    node.port.onmessage = ({ data }: MessageEvent<ArrayBuffer>) => {
      if (!ready || socket.readyState !== WebSocket.OPEN) return;
      if (socket.bufferedAmount > MAX_SEND_BACKLOG) report({ type: 'error', code: 'upload_delay' });
      else socket.send(data);
    };
    const canvas = document.createElement('canvas');
    canvas.width = 640;
    canvas.height = 360;
    const context = canvas.getContext('2d');
    cameraTimer = window.setInterval(() => {
      if (!ready || !context || preview.readyState < 2 || !video.getVideoTracks().length
          || socket.readyState !== WebSocket.OPEN || socket.bufferedAmount > 8 * 1024) return;
      const fit = Math.min(canvas.width / preview.videoWidth, canvas.height / preview.videoHeight);
      const width = preview.videoWidth * fit;
      const height = preview.videoHeight * fit;
      context.clearRect(0, 0, canvas.width, canvas.height);
      context.drawImage(preview, (canvas.width - width) / 2, (canvas.height - height) / 2, width, height);
      const jpeg = canvas.toDataURL('image/jpeg', 0.65).split(',')[1];
      if (jpeg && jpeg.length <= MAX_JPEG_CHARS) socket.send(JSON.stringify({ type: 'video_frame', jpeg }));
    }, 500);
    return {
      setCamera,
      mute: (muted: boolean) => stream.getAudioTracks().forEach((track) => { track.enabled = !muted; }),
    };
  } catch (error) {
    stop();
    throw error;
  }
}
