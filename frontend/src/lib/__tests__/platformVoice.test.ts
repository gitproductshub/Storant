/// <reference types="jest" />
/**
 * The voice set by the super admin for every restaurant: lines go to the platform voice first and fall back to the device's
 * own voice whenever it can't speak (offline, service down, browser blocks audio). The words themselves never change.
 */
jest.mock('@react-native-async-storage/async-storage', () => require('@react-native-async-storage/async-storage/jest/async-storage-mock'));
jest.mock('@/api/voice', () => ({ voiceApi: { config: jest.fn(), speak: jest.fn() } }));
import { voiceApi } from '@/api/voice';
import { serverVoiceVersion, useAlertVoice } from '@/store/alertVoice';
import { SERVER_RETRY_MS, createServerVoice, createSpeaker, createWebPlayer, type AudioPlayer, type VoiceEngine } from '../voice';

const flush = () => new Promise((r) => setTimeout(r, 0));
const blob = (s: string) => ({ s }) as unknown as Blob;

function fakePlayer(opts: { available?: boolean; fail?: boolean } = {}) {
  const played: Blob[] = [];
  const player: AudioPlayer = {
    available: () => opts.available ?? true,
    play: async (b) => { if (opts.fail) throw new Error('NotAllowedError'); played.push(b); },
    stop: jest.fn(),
  };
  return { player, played };
}

function deviceEngine() {
  const said: string[] = [];
  const engine: VoiceEngine = {
    kind: 'web', available: () => true, voices: () => [{ uri: 'lekha', name: 'Lekha', lang: 'hi-IN', local: true }],
    cancel: jest.fn(), onVoicesChanged: () => () => {}, speak: async (text) => { said.push(text); },
  };
  return { engine, said };
}

describe('platform voice lines', () => {
  it('fetches a line once per voice version and plays it', async () => {
    const fetchAudio = jest.fn(async (text: string) => blob(text));
    const { player, played } = fakePlayer();
    const voice = createServerVoice(fetchAudio, () => player, () => 0, () => true);
    expect(await voice.say('टेबल 5 का ऑर्डर तैयार है।', 'v1')).toBe(true);
    expect(await voice.say('टेबल 5 का ऑर्डर तैयार है।', 'v1')).toBe(true);
    expect(fetchAudio).toHaveBeenCalledTimes(1); // the kitchen repeats lines: kept on the device
    expect(played).toHaveLength(2);
    // A new voice (or speed) set live: the old audio is not used
    expect(await voice.say('टेबल 5 का ऑर्डर तैयार है।', 'v2')).toBe(true);
    expect(fetchAudio).toHaveBeenCalledTimes(2);
  });

  it('gives up for a minute after the service failed, then tries again', async () => {
    let now = 1_000;
    const fetchAudio = jest.fn(async () => { throw new Error('503'); });
    const { player } = fakePlayer();
    const voice = createServerVoice(fetchAudio, () => player, () => now, () => true);
    expect(await voice.say('नया ऑर्डर आया है।', 'v1')).toBe(false);
    expect(await voice.say('नया ऑर्डर आया है।', 'v1')).toBe(false);
    expect(fetchAudio).toHaveBeenCalledTimes(1); // no wait on a dead service for every line
    now += SERVER_RETRY_MS + 1;
    fetchAudio.mockResolvedValueOnce(blob('ok') as never);
    expect(await voice.say('नया ऑर्डर आया है।', 'v1')).toBe(true);
  });

  it('offline: plays lines it already has, leaves the rest to the device voice', async () => {
    let online = true;
    const fetchAudio = jest.fn(async (text: string) => blob(text));
    const { player } = fakePlayer();
    const voice = createServerVoice(fetchAudio, () => player, () => 0, () => online);
    await voice.say('टेबल 1 का ऑर्डर तैयार है।', 'v1');
    online = false;
    expect(await voice.say('टेबल 1 का ऑर्डर तैयार है।', 'v1')).toBe(true);
    expect(await voice.say('टेबल 2 का ऑर्डर तैयार है।', 'v1')).toBe(false);
    expect(fetchAudio).toHaveBeenCalledTimes(1);
  });

  it('no audio playback (native app) or blocked autoplay: false', async () => {
    const fetchAudio = jest.fn(async (text: string) => blob(text));
    expect(await createServerVoice(fetchAudio, () => fakePlayer({ available: false }).player, () => 0, () => true).say('x', 'v1')).toBe(false);
    expect(fetchAudio).not.toHaveBeenCalled();
    expect(await createServerVoice(fetchAudio, () => fakePlayer({ fail: true }).player, () => 0, () => true).say('x', 'v1')).toBe(false);
  });
});

describe('speaking queue with the platform voice', () => {
  it('uses the platform voice while one is live, the device voice otherwise or when it fails', async () => {
    const device = deviceEngine();
    const said: string[] = [];
    let ok = true;
    let version: string | null = 'v1';
    const server = { voice: { say: async (text: string) => { if (ok) said.push(text); return ok; }, stop: jest.fn() }, version: () => version };
    const speaker = createSpeaker(() => device.engine, () => null, server);

    speaker.say('नया ऑर्डर आया है। टेबल 5।');
    await flush();
    expect(said).toEqual(['नया ऑर्डर आया है। टेबल 5।']);
    expect(device.said).toEqual([]);

    ok = false; // service down: the same words, in the device's voice
    speaker.say('टेबल 5 का ऑर्डर तैयार है।');
    await flush();
    expect(device.said).toEqual(['टेबल 5 का ऑर्डर तैयार है।']);

    ok = true;
    version = null; // super admin chose "Device voice"
    speaker.say('याद दिलाना: टेबल 5 का ऑर्डर अभी तक परोसा नहीं गया।');
    await flush();
    expect(said).toHaveLength(1);
    expect(device.said).toHaveLength(2);

    speaker.clear(); // "Mute 5 min" stops the platform voice too
    expect(server.voice.stop).toHaveBeenCalled();
    expect(device.engine.cancel).toHaveBeenCalled();
  });
});

describe('web audio player', () => {
  class FakeAudio {
    static last: FakeAudio | null = null;
    onended: (() => void) | null = null;
    onerror: (() => void) | null = null;
    paused = false;
    constructor(public src: string) { FakeAudio.last = this; }
    play = jest.fn(() => Promise.resolve());
    pause = jest.fn(() => { this.paused = true; });
  }
  const urls = { createObjectURL: jest.fn(() => 'blob:1'), revokeObjectURL: jest.fn() };

  it('resolves when the audio ends and frees it', async () => {
    const player = createWebPlayer(FakeAudio as never, urls);
    const done = player.play(blob('a'));
    FakeAudio.last!.onended!();
    await expect(done).resolves.toBeUndefined();
    expect(urls.revokeObjectURL).toHaveBeenCalledWith('blob:1');
  });

  it('rejects when the browser blocks playback, and stop ends the current line', async () => {
    const player = createWebPlayer(FakeAudio as never, urls);
    const blocked = player.play(blob('a'));
    FakeAudio.last!.onerror!();
    await expect(blocked).rejects.toThrow();
    const playing = player.play(blob('b'));
    player.stop();
    await expect(playing).resolves.toBeUndefined();
    expect(FakeAudio.last!.paused).toBe(true);
  });

  it('is unavailable without an audio element', () => {
    expect(createWebPlayer(undefined, urls).available()).toBe(false);
  });
});

describe('alert voice setting on the device', () => {
  beforeEach(() => useAlertVoice.setState({ config: null, checkedAt: 0 }));

  it('reads the live voice and keeps the last one when offline', async () => {
    (voiceApi.config as jest.Mock).mockResolvedValueOnce({ engine: 'server', voice: { id: 'a', name: 'Priya', version: 'a-100', language: 'hi_IN' } });
    await useAlertVoice.getState().refresh();
    expect(serverVoiceVersion(useAlertVoice.getState().config)).toBe('a-100');
    expect(useAlertVoice.getState().checkedAt).toBeGreaterThan(0);

    (voiceApi.config as jest.Mock).mockRejectedValueOnce(new Error('offline'));
    await useAlertVoice.getState().refresh();
    expect(serverVoiceVersion(useAlertVoice.getState().config)).toBe('a-100');

    (voiceApi.config as jest.Mock).mockResolvedValueOnce({ engine: 'device', voice: null });
    await useAlertVoice.getState().refresh();
    expect(serverVoiceVersion(useAlertVoice.getState().config)).toBeNull();
  });

  it('treats a server answer without a voice as the device voice', () => {
    expect(serverVoiceVersion({ engine: 'server', voice: null })).toBeNull();
    expect(serverVoiceVersion(null)).toBeNull();
  });
});
