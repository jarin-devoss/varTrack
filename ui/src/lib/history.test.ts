import { describe, expect, it } from 'vitest';
import { howMeta, shortCommit, tookLabel } from './history';

describe('how a step of a database came to be', () => {
  it('says each history word in words a person reads', () => {
    expect(['ran', 'found', 'adopted', 'defined', 'started'].map(h => howMeta(h).label)).toEqual(
      ['Ran', 'Found done', 'Adopted', 'Made', 'Started']);
    expect(howMeta('found').description).toMatch(/already done in the database/);
    expect(howMeta('adopted').description).toMatch(/did not run/);
  });

  it('warns for a data migration that never finished and keeps an unknown word as it is', () => {
    expect(howMeta('started').tone).toBe('warning');
    expect(howMeta('rerun')).toMatchObject({ label: 'rerun', tone: 'neutral' });
    expect(howMeta('').label).toBe('Unknown');
  });

  it('says how long a step took, and nothing for one that ran nothing', () => {
    expect(tookLabel(0)).toBe('');
    expect(tookLabel(340)).toBe('340 ms');
    expect(tookLabel(1240)).toBe('1.2 s');
    expect(tookLabel(125_000)).toBe('2 min 5 s');
  });

  it('shortens a commit to 8 characters', () => {
    expect(shortCommit('4f2a9c1b77aa')).toBe('4f2a9c1b');
    expect(shortCommit('')).toBe('');
  });
});
