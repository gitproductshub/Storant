/// <reference types="jest" />
jest.mock('@react-native-async-storage/async-storage', () => require('@react-native-async-storage/async-storage/jest/async-storage-mock'));
import { qrLinkUnreachable } from '../common';

describe('table QR link a guest phone can open', () => {
  it('warns when the link points at this computer or the dev API port', () => {
    expect(qrLinkUnreachable('http://localhost:8081')).toBe(true);
    expect(qrLinkUnreachable('http://127.0.0.1:8081')).toBe(true);
    expect(qrLinkUnreachable('http://192.168.1.10:8000')).toBe(true);
    expect(qrLinkUnreachable('not a url')).toBe(true);
  });

  it('is fine on a network address or a live domain', () => {
    expect(qrLinkUnreachable('http://192.168.1.10:8081')).toBe(false);
    expect(qrLinkUnreachable('https://pos.unbound.in')).toBe(false);
  });
});
