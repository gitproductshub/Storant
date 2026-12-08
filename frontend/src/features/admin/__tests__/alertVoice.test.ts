/// <reference types="jest" />
jest.mock('@react-native-async-storage/async-storage', () => require('@react-native-async-storage/async-storage/jest/async-storage-mock'));
import { checkVoiceFiles, sizeText, voiceNameFromFile } from '../voiceFiles';
import { localisedServerMessage } from '@/lib/serverErrors';

const file = (name: string, size: number | null = 60 * 1024 * 1024) => ({ uri: `file:///${name}`, name, size });

describe('super admin voice upload', () => {
  it('starts the name from the model file', () => {
    expect(voiceNameFromFile('hi_IN-pratham-medium.onnx')).toBe('hi_IN-pratham-medium');
    expect(voiceNameFromFile('hi_IN-pratham-medium.onnx.json')).toBe('hi_IN-pratham-medium');
  });

  it('needs the .onnx model and its .onnx.json config, within the size limit', () => {
    expect(checkVoiceFiles(null, null, 150)).toMatch(/both files/);
    expect(checkVoiceFiles(file('voice.bin'), file('voice.onnx.json', 5000), 150)).toMatch(/\.onnx/);
    expect(checkVoiceFiles(file('voice.onnx'), file('voice.txt', 5000), 150)).toMatch(/\.onnx\.json/);
    expect(checkVoiceFiles(file('voice.onnx', 200 * 1024 * 1024), file('voice.onnx.json', 5000), 150)).toMatch(/150 MB/);
    expect(checkVoiceFiles(file('voice.onnx'), file('voice.onnx.json', 5000), 150)).toBeNull();
    expect(checkVoiceFiles(file('voice.onnx', null), file('voice.onnx.json', null), 150)).toBeNull();
  });

  it('shows sizes', () => {
    expect(sizeText(63_201_000)).toBe('60.3 MB');
    expect(sizeText(4_800)).toBe('5 KB');
  });

  it('explains the server\'s voice errors', () => {
    expect(localisedServerMessage({ code: 'VOICE_LIVE_DELETE' })).toMatch(/live/);
    expect(localisedServerMessage({ code: 'VOICE_SERVICE_DOWN' })).toMatch(/tts/);
    expect(localisedServerMessage({ code: 'SOMETHING_ELSE' })).toBeNull();
  });
});
