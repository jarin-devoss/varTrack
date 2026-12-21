import { describe, expect, it } from 'vitest';
import { MAX_DIFF_LINES, changed, compact, diffLines } from './linediff';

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
    expect(diffLines(big.split('\n').slice(0, MAX_DIFF_LINES).join('\n'), 'x')).not.toBeNull();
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
