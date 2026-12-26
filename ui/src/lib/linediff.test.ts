import { describe, expect, it } from 'vitest';
import { MAX_DIFF_CHANGES, MAX_DIFF_LINES, changed, compact, diffLines } from './linediff';

const ops = (diff: ReturnType<typeof diffLines>) => diff!.map(l => `${l.op === 'add' ? '+' : l.op === 'del' ? '-' : ' '}${l.text}`);

describe('a line diff', () => {
  it('keeps equal lines and marks the one that changed as removed then added', () => {
    const diff = diffLines('SELECT id\nFROM users\nWHERE a', 'SELECT id\nFROM users\nWHERE b');
    expect(ops(diff)).toEqual([' SELECT id', ' FROM users', '-WHERE a', '+WHERE b']);
    expect(changed(diff!)).toBe(true);
  });

  it('marks a line added in the middle and a line removed at the end', () => {
    expect(ops(diffLines('a\nb\nc', 'a\nx\nb\nc'))).toEqual([' a', '+x', ' b', ' c']);
    expect(ops(diffLines('a\nb\nc', 'a\nb'))).toEqual([' a', ' b', '-c']);
  });

  it('ignores trailing spaces and a final newline, and says nothing changed for equal texts', () => {
    const diff = diffLines('a  \nb\n', 'a\nb');
    expect(changed(diff!)).toBe(false);
    expect(diffLines('', '')).toEqual([]);
  });

  it('removes everything from an empty text and adds everything to one', () => {
    expect(ops(diffLines('a\nb', ''))).toEqual(['-a', '-b']);
    expect(ops(diffLines('', 'a'))).toEqual(['+a']);
  });

  it('is not made above the limit', () => {
    const big = Array.from({ length: MAX_DIFF_LINES + 1 }, (_, i) => `line ${i}`).join('\n');
    expect(diffLines(big, 'x')).toBeNull();
    expect(diffLines('x', big)).toBeNull();
    expect(diffLines(big.split('\n').slice(0, MAX_DIFF_LINES).join('\n'), big.split('\n').slice(0, MAX_DIFF_LINES).join('\n'))).not.toBeNull();
  });

  it('is not made when too many lines differ, and is when the count is just at the limit', () => {
    const lineList = (n: number, prefix: string) => Array.from({ length: n }, (_, i) => `${prefix}${i}`);
    const half = MAX_DIFF_CHANGES / 2;
    const before = lineList(half, 'a').join('\n');
    expect(diffLines(before, lineList(half, 'b').join('\n'))).not.toBeNull();
    expect(diffLines(`${before}\nextra`, lineList(half, 'b').join('\n'))).toBeNull();
  });
});

describe('a line diff, checked against the longest common subsequence', () => {
  const longestCommon = (a: string[], b: string[]): number => {
    const table = Array.from({ length: a.length + 1 }, () => new Array<number>(b.length + 1).fill(0));
    for (let i = a.length - 1; i >= 0; i--)
      for (let j = b.length - 1; j >= 0; j--)
        table[i][j] = a[i].trimEnd() === b[j].trimEnd() ? table[i + 1][j + 1] + 1 : Math.max(table[i + 1][j], table[i][j + 1]);
    return table[0][0];
  };

  // A fixed generator, so a failure is the same failure each time.
  const random = (seed: number) => () => {
    seed = (seed * 1664525 + 1013904223) >>> 0;
    return seed / 2 ** 32;
  };

  it('keeps as many lines as the longest common subsequence, and gives back both texts', () => {
    const next = random(7);
    for (let round = 0; round < 200; round++) {
      const a = Array.from({ length: Math.floor(next() * 30) }, () => `l${Math.floor(next() * 6)}`);
      const b = Array.from({ length: Math.floor(next() * 30) }, () => `l${Math.floor(next() * 6)}`);
      const diff = diffLines(a.join('\n'), b.join('\n'))!;
      expect(diff.filter(l => l.op === 'same').length).toBe(longestCommon(a, b));
      expect(diff.filter(l => l.op !== 'add').map(l => l.text)).toEqual(a);
      expect(diff.filter(l => l.op !== 'del').map(l => l.text)).toEqual(b);
    }
  });
});

describe('how long a line diff takes', () => {
  const numbered = (n: number) => Array.from({ length: n }, (_, i) => `line ${i} of the text`);
  const edit = (lines: string[], every: number) => lines.map((l, i) => (i % every === 0 ? `${l} (changed)` : l));
  const took = (before: string[], after: string[]) => {
    const started = performance.now();
    const diff = diffLines(before.join('\n'), after.join('\n'));
    return { diff, ms: performance.now() - started };
  };

  it('is a few milliseconds for 2,000 lines with two edits', () => {
    const before = numbered(2000);
    const after = [...before];
    after[100] = 'one';
    after[1500] = 'two';
    const { diff, ms } = took(before, after);
    expect(diff!.filter(l => l.op !== 'same')).toHaveLength(4);
    expect(ms).toBeLessThan(50);
  });

  it('is well under a second for 20,000 lines with twenty edits', () => {
    const before = numbered(20000);
    const { diff, ms } = took(before, edit(before, 1000));
    expect(diff).not.toBeNull();
    expect(diff!.filter(l => l.op === 'del')).toHaveLength(20);
    expect(ms).toBeLessThan(500);
  });

  it('is well under a second for 2,000 lines of which half changed', () => {
    const before = numbered(2000);
    const { diff, ms } = took(before, edit(before, 2));
    expect(diff).not.toBeNull();
    expect(ms).toBeLessThan(1000);
  });
});

describe('a compact diff', () => {
  const lineList = (n: number) => Array.from({ length: n }, (_, i) => `l${i}`);

  it('keeps two lines of context around a change and folds the rest', () => {
    const before = lineList(20).join('\n');
    const after = lineList(20).map(l => (l === 'l10' ? 'changed' : l)).join('\n');
    const shown = compact(diffLines(before, after)!);
    expect(shown.map(l => (l.op === 'skip' ? `skip ${l.count}` : `${l.op}:${l.text}`))).toEqual([
      'skip 8', 'same:l8', 'same:l9', 'del:l10', 'add:changed', 'same:l11', 'same:l12', 'skip 7']);
  });

  it('joins changes that are close and has nothing to show when nothing changed', () => {
    const shown = compact(diffLines('a\nb\nc\nd\ne\nf', 'a\nB\nc\nd\nE\nf')!, 1);
    expect(shown.some(l => l.op === 'skip')).toBe(false);
    expect(compact(diffLines('a\nb', 'a\nb')!)).toEqual([{ op: 'skip', count: 2 }]);
  });
});
