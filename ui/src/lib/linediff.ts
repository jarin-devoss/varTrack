/** A line diff of two texts: what was removed from the first and added in the second. Small and in-house: the texts are a
 * view or a function, a few hundred lines at most. */

export type DiffOp = 'same' | 'add' | 'del';

export interface DiffLine {
  op: DiffOp;
  text: string;
}

/** A run of unchanged lines that a compact diff leaves out. */
export interface Skipped {
  op: 'skip';
  count: number;
}

/** Above this many lines on a side the diff is not made (a table of that size is too large to compare in the browser). */
export const MAX_DIFF_LINES = 2000;

const lines = (text: string): string[] => {
  const found = text.split(/\r?\n/);
  if (found.length && found[found.length - 1] === '') found.pop();
  return found;
};

/** Trailing spaces do not make a line different. */
const same = (a: string, b: string) => a.replace(/\s+$/, '') === b.replace(/\s+$/, '');

/**
 * The lines of *before* and *after* in order, each marked as kept, removed or added (longest common subsequence). Null when
 * a side has more than MAX_DIFF_LINES lines.
 */
export function diffLines(before: string, after: string): DiffLine[] | null {
  const a = lines(before);
  const b = lines(after);
  if (a.length > MAX_DIFF_LINES || b.length > MAX_DIFF_LINES) return null;
  const width = b.length + 1;
  // lcs[i * width + j]: the length of the common part of a[i..] and b[j..].
  const lcs = new Uint16Array((a.length + 1) * width);
  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) {
      lcs[i * width + j] = same(a[i], b[j]) ? lcs[(i + 1) * width + j + 1] + 1 : Math.max(lcs[(i + 1) * width + j], lcs[i * width + j + 1]);
    }
  }
  const out: DiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    if (same(a[i], b[j])) {
      out.push({ op: 'same', text: b[j] });
      i++;
      j++;
    } else if (lcs[(i + 1) * width + j] >= lcs[i * width + j + 1]) {
      out.push({ op: 'del', text: a[i++] });
    } else {
      out.push({ op: 'add', text: b[j++] });
    }
  }
  while (i < a.length) out.push({ op: 'del', text: a[i++] });
  while (j < b.length) out.push({ op: 'add', text: b[j++] });
  return out;
}

/** Whether the two texts differ at all. */
export function changed(diff: DiffLine[]): boolean {
  return diff.some(l => l.op !== 'same');
}

/** The changed lines with *context* unchanged lines on each side; a longer run of unchanged lines becomes one `skip`. */
export function compact(diff: DiffLine[], context = 2): (DiffLine | Skipped)[] {
  const near = new Array<boolean>(diff.length).fill(false);
  diff.forEach((line, index) => {
    if (line.op === 'same') return;
    for (let k = Math.max(0, index - context); k <= Math.min(diff.length - 1, index + context); k++) near[k] = true;
  });
  const out: (DiffLine | Skipped)[] = [];
  let skipped = 0;
  diff.forEach((line, index) => {
    if (near[index]) {
      if (skipped) out.push({ op: 'skip', count: skipped });
      skipped = 0;
      out.push(line);
    } else {
      skipped++;
    }
  });
  if (skipped) out.push({ op: 'skip', count: skipped });
  return out;
}
